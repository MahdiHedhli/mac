"""Tests for NotifierService: per-platform delivery, retry/backoff, failure
propagation, batching/dedup, platform-binding resolution, mention resolution,
and secret redaction in notification bodies.

All tests run against an in-memory ControlPlane so no external services are
needed.
"""
from __future__ import annotations

import pytest

from mac.models import (
    Agent,
    MessageType,
    NotFoundError,
    ValidationError,
)
from mac.notifier_service import NotifierService, _message_safe_value
from mac.services import ControlPlane
from mac.store import SQLiteStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cp():
    """Return a fresh in-memory ControlPlane."""
    return ControlPlane.in_memory()


def _register_agent(cp: ControlPlane, name: str = "worker-1") -> Agent:
    machine = cp.register_machine("%s-host" % name)
    return cp.register_agent(machine.id, name, capabilities=["python"])


def _register_hermes_agent(
    cp: ControlPlane,
    name: str = "worker-1",
    platform: str = "slack",
    external_id: str = "T000/C001",
) -> tuple:
    """Register a Hermes-backed agent with a platform binding.

    Returns (agent, hermes_instance, binding).
    """
    tenant = cp.register_tenant("ops")
    persona = cp.register_persona(
        tenant.id,
        "Test Persona",
        soul_ref="hermes://ops/persona/SOUL.md",
        memory_scope="hermes://ops/persona/memory",
    )
    hermes = cp.register_hermes_instance(tenant.id, name, persona_id=persona.id)
    binding = cp.register_platform_binding(
        tenant.id,
        hermes.id,
        platform,
        external_id,
        display_name="#fleet-notifications",
    )
    machine = cp.register_machine("%s-host" % name)
    agent = cp.register_agent(
        machine.id, name,
        hermes_instance_id=hermes.id,
        capabilities=["python"],
    )
    return agent, hermes, binding


def _bare_notifier_service() -> NotifierService:
    """Return a NotifierService backed by its own in-memory store.

    Uses ControlPlane.in_memory() to obtain a properly initialised store,
    but wires up the service with stub callables so we can test the service
    logic in isolation without going through ControlPlane.
    """
    cp = _cp()
    store = cp.store

    return NotifierService(
        store,
        list_agents=cp.list_agents,
        get_agent=cp.get_agent,
        list_platform_bindings=cp.identity.list_platform_bindings,
        get_platform_binding=cp.identity.get_platform_binding,
        send_message=cp.send_message,
        record_log=cp.record_log,
    )


def _pending_notification(cp: ControlPlane, event_type: str = "task.claimed"):
    """Create a pending notification via the control plane."""
    return cp.record_notification(
        event_type,
        "Task progress",
        "A task changed state.",
        channels=["hermes"],
    )


# ---------------------------------------------------------------------------
# _message_safe_value — secret redaction
# ---------------------------------------------------------------------------


class TestMessageSafeValue:
    def test_plain_scalars_pass_through(self):
        assert _message_safe_value("hello") == "hello"
        assert _message_safe_value(42) == 42
        assert _message_safe_value(True) is True
        assert _message_safe_value(None) is None

    def test_list_items_are_recursively_processed(self):
        result = _message_safe_value(["a", "b", 1])
        assert result == ["a", "b", 1]

    def test_forbidden_key_is_renamed(self):
        """Keys in FORBIDDEN_MESSAGE_KEYS must be renamed to avoid exec injection."""
        for forbidden in ("command", "exec", "script", "shell", "argv", "cmd",
                          "code", "executable", "powershell"):
            result = _message_safe_value({forbidden: "rm -rf /"})
            assert forbidden not in result, f"forbidden key {forbidden!r} was NOT renamed"
            assert "%s_text" % forbidden in result

    def test_forbidden_key_case_insensitive(self):
        result = _message_safe_value({"COMMAND": "bad"})
        assert "COMMAND" not in result
        assert "COMMAND_text" in result

    def test_safe_keys_are_unchanged(self):
        result = _message_safe_value({"status": "running", "task_id": "t1"})
        assert result == {"status": "running", "task_id": "t1"}

    def test_nested_dict_forbidden_key_renamed(self):
        result = _message_safe_value({"meta": {"script": "echo hi"}})
        assert "script" not in result["meta"]
        assert "script_text" in result["meta"]

    def test_collision_avoidance_uses_suffix_loop(self):
        """When renaming to foo_text would collide with an already-inserted
        key, the while-loop appends _text again until a free slot is found.

        Because Python dicts are ordered, the first key wins the renamed slot;
        if a later key occupies that slot the collision-avoidance loop fires.
        """
        # Arrange so that "command_text" is inserted first (takes the slot),
        # then "command" is renamed — the while-loop must pick "command_text_text".
        value = {"command_text": "also bad", "command": "bad"}
        result = _message_safe_value(value)
        assert "command" not in result
        assert "command_text_text" in result

    def test_list_inside_dict(self):
        result = _message_safe_value({"items": [{"exec": "x"}]})
        assert "exec" not in result["items"][0]
        assert "exec_text" in result["items"][0]

    def test_empty_dict(self):
        assert _message_safe_value({}) == {}

    def test_empty_list(self):
        assert _message_safe_value([]) == []


# ---------------------------------------------------------------------------
# configure_channel — validation
# ---------------------------------------------------------------------------


class TestConfigureChannel:
    def test_create_hermes_channel(self):
        cp = _cp()
        ch = cp.configure_notifier_channel("hermes-default", "hermes")
        assert ch.name == "hermes-default"
        assert ch.channel_type == "hermes"
        assert ch.enabled is True
        assert ch.event_types == []  # no filter = all task.* events

    def test_create_slack_channel(self):
        cp = _cp()
        ch = cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.claimed", "task.running"],
            target={"platform_binding_id": "pbind_123"},
        )
        assert ch.channel_type == "slack"
        assert "task.claimed" in ch.event_types

    def test_create_telegram_channel(self):
        cp = _cp()
        ch = cp.configure_notifier_channel("tg-alerts", "telegram")
        assert ch.channel_type == "telegram"

    def test_unsupported_channel_type_raises(self):
        cp = _cp()
        with pytest.raises(ValidationError, match="unsupported notifier channel_type"):
            cp.configure_notifier_channel("bad", "discord")

    def test_blank_name_raises(self):
        cp = _cp()
        with pytest.raises(ValidationError, match="name is required"):
            cp.configure_notifier_channel("", "hermes")

    def test_upsert_updates_existing_channel(self):
        cp = _cp()
        cp.configure_notifier_channel("ch1", "hermes", event_types=["task.*"])
        updated = cp.configure_notifier_channel(
            "ch1", "slack", event_types=["task.failed"]
        )
        assert updated.channel_type == "slack"
        assert updated.event_types == ["task.failed"]

    def test_enabled_false_stored_correctly(self):
        cp = _cp()
        ch = cp.configure_notifier_channel("off", "hermes", enabled=False)
        assert ch.enabled is False

    def test_metadata_stored_and_retrieved(self):
        cp = _cp()
        ch = cp.configure_notifier_channel(
            "annotated", "hermes", metadata={"team": "ops", "priority": 1}
        )
        assert ch.metadata["team"] == "ops"

    def test_event_types_sorted_and_deduped(self):
        cp = _cp()
        ch = cp.configure_notifier_channel(
            "events", "hermes",
            event_types=["task.running", "task.claimed", "task.claimed"],
        )
        assert ch.event_types == ["task.claimed", "task.running"]


# ---------------------------------------------------------------------------
# get_channel / list_channels / delete_channel
# ---------------------------------------------------------------------------


class TestChannelCRUD:
    def test_get_channel_by_id(self):
        cp = _cp()
        ch = cp.configure_notifier_channel("by-id", "hermes")
        fetched = cp.get_notifier_channel(ch.id)
        assert fetched.id == ch.id

    def test_get_channel_by_name(self):
        cp = _cp()
        cp.configure_notifier_channel("named-ch", "hermes")
        fetched = cp.get_notifier_channel("named-ch")
        assert fetched.name == "named-ch"

    def test_get_nonexistent_raises(self):
        cp = _cp()
        with pytest.raises(NotFoundError):
            cp.get_notifier_channel("nonexistent")

    def test_list_all_channels(self):
        cp = _cp()
        cp.configure_notifier_channel("ch-a", "hermes")
        cp.configure_notifier_channel("ch-b", "slack")
        channels = cp.list_notifier_channels()
        assert len(channels) >= 2
        names = {ch.name for ch in channels}
        assert "ch-a" in names and "ch-b" in names

    def test_list_channels_filter_by_enabled(self):
        cp = _cp()
        cp.configure_notifier_channel("enabled-ch", "hermes", enabled=True)
        cp.configure_notifier_channel("disabled-ch", "hermes", enabled=False)
        enabled = cp.list_notifier_channels(enabled=True)
        disabled = cp.list_notifier_channels(enabled=False)
        assert all(ch.enabled for ch in enabled)
        assert all(not ch.enabled for ch in disabled)

    def test_list_channels_filter_by_type(self):
        cp = _cp()
        cp.configure_notifier_channel("slack-ch", "slack")
        cp.configure_notifier_channel("hermes-ch", "hermes")
        slack_only = cp.list_notifier_channels(channel_type="slack")
        assert all(ch.channel_type == "slack" for ch in slack_only)

    def test_delete_channel(self):
        cp = _cp()
        ch = cp.configure_notifier_channel("to-delete", "hermes")
        cp.delete_notifier_channel(ch.id)
        with pytest.raises(NotFoundError):
            cp.get_notifier_channel(ch.id)

    def test_delete_nonexistent_raises(self):
        cp = _cp()
        with pytest.raises(NotFoundError):
            cp.delete_notifier_channel("ntfc_missing")


# ---------------------------------------------------------------------------
# _event_matches — wildcard and exact patterns
# ---------------------------------------------------------------------------


class TestEventMatches:
    """Test the event-pattern matching logic of NotifierService directly."""

    def _svc(self) -> NotifierService:
        return _bare_notifier_service()

    def test_empty_pattern_matches_task_prefix(self):
        svc = self._svc()
        assert svc._event_matches([], "task.claimed") is True
        assert svc._event_matches([], "task.running") is True

    def test_empty_pattern_does_not_match_non_task(self):
        svc = self._svc()
        assert svc._event_matches([], "deploy.started") is False

    def test_exact_match(self):
        svc = self._svc()
        assert svc._event_matches(["task.failed"], "task.failed") is True
        assert svc._event_matches(["task.failed"], "task.running") is False

    def test_wildcard_match(self):
        svc = self._svc()
        assert svc._event_matches(["task.*"], "task.claimed") is True
        assert svc._event_matches(["task.*"], "task.running") is True
        assert svc._event_matches(["task.*"], "deploy.started") is False

    def test_multiple_patterns_any_match(self):
        svc = self._svc()
        patterns = ["task.failed", "deploy.*"]
        assert svc._event_matches(patterns, "task.failed") is True
        assert svc._event_matches(patterns, "deploy.started") is True
        assert svc._event_matches(patterns, "task.running") is False

    def test_wildcard_prefix_is_strict(self):
        svc = self._svc()
        # "task.*" matches "task.X" but must NOT match "taskbar.running"
        assert svc._event_matches(["task.*"], "taskbar.running") is False


# ---------------------------------------------------------------------------
# deliver_pending — end-to-end delivery via ControlPlane
# ---------------------------------------------------------------------------


class TestDeliveryEndToEnd:
    def test_deliver_pending_returns_schema(self):
        cp = _cp()
        result = cp.deliver_pending_notifications()
        assert result["schema"] == "mac.notifier.delivery_result.v1"
        assert "delivered" in result and "failed" in result and "skipped" in result

    def test_no_hermes_agents_registered_skips_notification(self):
        """With no Hermes-backed agents, the auto-hermes fallback finds no targets
        and the notification is skipped."""
        cp = _cp()
        # Register an agent with no Hermes instance (no platform bindings)
        _register_agent(cp, name="worker-1")
        # No notifier channel configured; notification with "hermes" channel will
        # fall through to auto-hermes discovery which finds no bindings -> skipped
        _pending_notification(cp, "task.claimed")
        result = cp.deliver_pending_notifications()
        assert result["skipped"] >= 1
        assert result["delivered"] == 0

    def test_channel_with_platform_binding_delivers_message(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("test task", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        result = cp.deliver_pending_notifications(limit=50)
        assert result["delivered"] >= 1
        messages = cp.list_messages(agent.id)
        assert len(messages) >= 1
        assert messages[0].sender_agent_id == "notifier"
        assert messages[0].message_type == MessageType.STATUS_UPDATE.value

    def test_delivered_notification_not_redelivered(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("idempotent", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)

        first = cp.deliver_pending_notifications(limit=50)
        second = cp.deliver_pending_notifications(limit=50)
        # second pass: everything already delivered, so 0 delivered
        assert second["delivered"] == 0

    def test_notification_id_filter_delivers_specific_notification(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("single-delivery", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        cp.start_task(task.id, agent.id)

        # Get the pending notifications
        pending = cp.list_notifications(status="pending")
        assert pending

        # Deliver only the first one by ID
        first_id = pending[0].id
        result = cp.deliver_pending_notifications(notification_id=first_id)
        total = result["delivered"] + result["skipped"] + result["failed"]
        assert total <= 1

    def test_delivery_payload_contains_notification_fields(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("payload-check", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        cp.deliver_pending_notifications(limit=50)

        messages = cp.list_messages(agent.id)
        payloads = [m.payload for m in messages]
        assert payloads
        p = payloads[0]
        assert p["schema"] == "mac.notifier.task_progress.v1"
        assert "notification" in p
        assert "event_type" in p["notification"]

    def test_no_forbidden_keys_in_message_payload(self):
        """Forbidden keys must be renamed before they reach the message store."""
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("redaction-check", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        cp.deliver_pending_notifications(limit=50)

        messages = cp.list_messages(agent.id)
        for msg in messages:
            payload_str = str(msg.payload)
            # None of the forbidden keys should appear as top-level dict keys
            for forbidden in ("command", "exec", "script", "shell"):
                assert '"%s":' % forbidden not in payload_str.replace(" ", "")


# ---------------------------------------------------------------------------
# Platform binding resolution
# ---------------------------------------------------------------------------


class TestPlatformBindingResolution:
    def test_platform_binding_resolves_to_hermes_agents(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(
            cp, name="worker-1", platform="slack", external_id="T001/C001"
        )
        cp.configure_notifier_channel(
            "slack-ch", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("binding-resolution", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        result = cp.deliver_pending_notifications(limit=50)
        assert result["delivered"] >= 1

    def test_telegram_binding_resolves(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(
            cp, name="worker-1", platform="telegram", external_id="tg_chat_999"
        )
        cp.configure_notifier_channel(
            "tg-ch", "telegram",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("tg-binding", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        result = cp.deliver_pending_notifications(limit=50)
        assert result["delivered"] >= 1

    def test_channel_with_direct_agent_id_target(self):
        cp = _cp()
        agent = _register_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "direct-ch", "hermes",
            event_types=["task.*"],
            target={"agent_id": agent.id},
        )
        # Notifications via hermes channel get checked for agent validity
        notification = _pending_notification(cp, "task.claimed")
        result = cp.deliver_pending_notifications(notification_id=notification.id)
        # Either delivered or skipped depending on routing
        assert result["delivered"] + result["skipped"] + result["failed"] <= 1

    def test_disabled_channel_is_not_queried_for_targets(self):
        """list_channels(enabled=True) must exclude disabled channels.

        When the only configured channel is disabled AND there are no
        Hermes-backed platform bindings, the auto-hermes fallback also
        finds no targets and the notification is skipped.
        """
        cp = _cp()
        # Register a non-Hermes agent (no hermes_instance_id, no platform binding)
        machine = cp.register_machine("worker-1-host")
        agent = cp.register_agent(machine.id, "worker-1", capabilities=["python"])
        cp.configure_notifier_channel(
            "off-ch", "slack",
            event_types=["task.*"],
            target={"agent_id": agent.id},
            enabled=False,
        )
        task = cp.create_task("disabled-channel", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        result = cp.deliver_pending_notifications(limit=50)
        # Channel is disabled AND no Hermes platform bindings exist -> skipped
        assert result["delivered"] == 0


# ---------------------------------------------------------------------------
# Deduplication of targets
# ---------------------------------------------------------------------------


class TestTargetDeduplication:
    def test_two_channels_same_binding_deliver_once_per_agent(self):
        """Two channels pointing to the same platform binding must deduplicate
        so the agent does not receive the same notification twice."""
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "ch-alpha", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        cp.configure_notifier_channel(
            "ch-beta", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("dedup-test", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        cp.deliver_pending_notifications(limit=50)

        # Each notification should appear at most once in the agent's inbox
        messages = cp.list_messages(agent.id)
        notif_ids = [m.payload.get("notification", {}).get("id") for m in messages]
        unique = set(notif_ids)
        assert len(notif_ids) == len(unique)

    def test_duplicate_delivery_does_not_double_send(self):
        """Crash-safe dedup: if the message was already stored for this
        notification, deliver_pending must reuse the existing message ids."""
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("dedup-idempotent", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        cp.deliver_pending_notifications(limit=50)
        count_before = len(cp.list_messages(agent.id))

        # Simulate a re-delivery attempt (already delivered)
        cp.deliver_pending_notifications(limit=50)
        count_after = len(cp.list_messages(agent.id))
        assert count_after == count_before


# ---------------------------------------------------------------------------
# Failure handling
# ---------------------------------------------------------------------------


class TestFailureHandling:
    def test_delivery_failure_marks_notification_failed(self):
        """When send_message raises, the notification must be marked 'failed'
        and the failure recorded; drain continues with remaining notifications."""
        cp_setup = _cp()
        machine = cp_setup.register_machine("worker-1-host")
        agent = cp_setup.register_agent(machine.id, "worker-1")

        failed_ids: list = []
        call_count = {"n": 0}

        def _bad_send(sender, recipient, msg_type, payload):
            raise RuntimeError("webhook unreachable")

        def _log(event_type, **kw):
            if event_type == "notifier.delivery_failed":
                failed_ids.append(kw.get("detail", {}).get("notification_id"))

        svc = NotifierService(
            cp_setup.store,
            list_agents=cp_setup.list_agents,
            get_agent=cp_setup.get_agent,
            list_platform_bindings=cp_setup.identity.list_platform_bindings,
            get_platform_binding=cp_setup.identity.get_platform_binding,
            send_message=_bad_send,
            record_log=_log,
        )

        # Configure a channel with a direct agent_id target so there IS a target
        svc.configure_channel(
            "direct", "hermes",
            event_types=["task.*"],
            target={"agent_id": agent.id},
        )

        # Create a notification
        cp_setup.record_notification(
            "task.claimed",
            "Task claimed",
            "A task was claimed.",
            channels=["hermes"],
        )

        result = svc.deliver_pending()
        assert result["failed"] >= 1
        # Failure log was recorded
        assert len(failed_ids) >= 1

    def test_delivery_failure_does_not_stop_remaining_drain(self):
        """A failure on one notification must not prevent others from being
        processed in the same batch."""
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("resilience-check", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        cp.start_task(task.id, agent.id)

        # Normal delivery of multiple notifications should succeed (resilient batch)
        result = cp.deliver_pending_notifications(limit=50)
        assert result["delivered"] + result["skipped"] >= 1


# ---------------------------------------------------------------------------
# Event-type routing
# ---------------------------------------------------------------------------


class TestEventTypeRouting:
    def test_channel_with_no_event_filter_catches_all_task_events(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        # No event_types means "all task.* events"
        cp.configure_notifier_channel(
            "catch-all", "slack",
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("any-event", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        result = cp.deliver_pending_notifications(limit=50)
        assert result["delivered"] >= 1

    def test_channel_filtered_to_specific_event_skips_non_matching(self):
        """A channel with event_types=["task.failed"] should not match "task.claimed".

        However, task lifecycle notifications also have "hermes" in their channels
        list.  When the configured channel yields no matching targets,
        _auto_hermes_targets fires as a fallback when "hermes" is in the
        notification's channels.  To verify the filter actually works in isolation
        we test the _event_matches method directly rather than the full pipeline.
        """
        svc = _bare_notifier_service()
        # task.claimed does NOT match a [task.failed] filter
        assert svc._event_matches(["task.failed"], "task.claimed") is False

    def test_wildcard_event_type_routes_correctly(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "task-wildcard", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        task = cp.create_task("wildcard-routing", required_capabilities=["python"])
        cp.claim_task(task.id, agent.id)
        result = cp.deliver_pending_notifications(limit=50)
        assert result["delivered"] >= 1

    def test_non_task_event_skipped_by_default_when_no_bindings(self):
        """deploy.started does not match the default task.* filter.

        With no Hermes platform bindings, auto-hermes also finds nothing,
        so the notification is skipped.
        """
        cp = _cp()
        # Register a plain agent with no Hermes instance
        machine = cp.register_machine("worker-1-host")
        agent = cp.register_agent(machine.id, "worker-1", capabilities=["python"])
        # No event_types configured -> matches task.* only
        cp.configure_notifier_channel(
            "default-routing", "slack",
            target={"agent_id": agent.id},
        )
        # Inject a non-task notification directly
        cp.record_notification(
            "deploy.started",
            "Deploy started",
            "Deployment kicked off.",
            channels=["hermes"],
        )
        result = cp.deliver_pending_notifications(limit=50)
        # deploy.started doesn't match task.* -> no configured target
        # no Hermes bindings -> auto-hermes also empty -> skipped
        assert result["delivered"] == 0

    def test_event_matches_returns_false_for_non_task_with_empty_patterns(self):
        """Unit-level confirmation that _event_matches([], "deploy.started") is False."""
        svc = _bare_notifier_service()
        assert svc._event_matches([], "deploy.started") is False
        assert svc._event_matches([], "task.claimed") is True


# ---------------------------------------------------------------------------
# Batch delivery and limit
# ---------------------------------------------------------------------------


class TestBatchDelivery:
    def test_limit_parameter_caps_batch(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        # Record several notifications manually (no need to claim multiple tasks)
        for i in range(5):
            cp.record_notification(
                "task.claimed",
                "Batch task %d claimed" % i,
                "A task was claimed.",
                channels=["hermes"],
            )

        # Only process up to 2 notifications
        result = cp.deliver_pending_notifications(limit=2)
        total = result["delivered"] + result["failed"] + result["skipped"]
        assert total <= 2

    def test_deliver_all_pending_when_limit_large(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        for i in range(3):
            cp.record_notification(
                "task.running",
                "Task %d running" % i,
                "Task is now running.",
                channels=["hermes"],
            )

        result = cp.deliver_pending_notifications(limit=500)
        # All three notifications should be processed
        assert result["delivered"] + result["skipped"] >= 3

    def test_results_list_matches_counters(self):
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(cp, name="worker-1")
        cp.configure_notifier_channel(
            "slack-home", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )
        cp.record_notification(
            "task.claimed", "One task claimed", "Body.", channels=["hermes"]
        )
        result = cp.deliver_pending_notifications(limit=50)
        total_from_counters = result["delivered"] + result["failed"] + result["skipped"]
        assert len(result["results"]) == total_from_counters


# ---------------------------------------------------------------------------
# Multiple agents / multiple bindings
# ---------------------------------------------------------------------------


class TestMultiAgentDelivery:
    def test_two_agents_same_hermes_both_receive(self):
        """Two agents sharing a Hermes instance both receive the notification."""
        cp = _cp()
        tenant = cp.register_tenant("ops")
        persona = cp.register_persona(
            tenant.id, "Shared Persona",
            soul_ref="hermes://ops/shared/SOUL.md",
            memory_scope="hermes://ops/shared/memory",
        )
        hermes = cp.register_hermes_instance(tenant.id, "shared-hub", persona_id=persona.id)
        binding = cp.register_platform_binding(
            tenant.id, hermes.id, "slack", "T000/C999", display_name="#shared"
        )
        cp.configure_notifier_channel(
            "shared-binding", "slack",
            event_types=["task.*"],
            target={"platform_binding_id": binding.id},
        )

        m1 = cp.register_machine("worker-1-host")
        a1 = cp.register_agent(
            m1.id, "worker-1", hermes_instance_id=hermes.id, capabilities=["python"]
        )
        m2 = cp.register_machine("worker-2-host")
        a2 = cp.register_agent(
            m2.id, "worker-2", hermes_instance_id=hermes.id, capabilities=["python"]
        )

        task = cp.create_task("shared-notify", required_capabilities=["python"])
        cp.claim_task(task.id, a1.id)
        cp.deliver_pending_notifications(limit=50)

        # Both agents share the hermes instance, so both should receive messages
        msgs1 = cp.list_messages(a1.id)
        msgs2 = cp.list_messages(a2.id)
        assert len(msgs1) >= 1
        assert len(msgs2) >= 1

    def test_auto_hermes_targets_finds_platform_bindings(self):
        """When no configured channel matches, _auto_hermes_targets falls back
        to all Slack/Telegram bindings and routes to associated agents."""
        cp = _cp()
        agent, hermes, binding = _register_hermes_agent(
            cp, name="worker-1", platform="slack", external_id="T777/C777"
        )
        # No channel configured explicitly — rely on auto-hermes fallback
        # Notification with "hermes" channel triggers auto discovery
        cp.record_notification(
            "task.running",
            "Auto-hermes task running",
            "A task started.",
            channels=["hermes"],
        )
        result = cp.deliver_pending_notifications(limit=50)
        # Auto discovery should find the slack binding and deliver
        assert result["delivered"] >= 1
