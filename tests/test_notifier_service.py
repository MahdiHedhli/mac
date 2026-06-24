"""Unit tests for NotifierService.

Coverage areas
--------------
1. _message_safe_value  — secret-key redaction/renaming in notification bodies
2. configure_channel    — validation, upsert semantics, channel types
3. get/list/delete      — retrieval and filtering
4. _event_matches       — wildcard and exact event-type routing
5. _dedupe_targets      — idempotent target deduplication
6. _targets_for_channel — agent_id / platform_binding_id / hermes_instance_id resolution
7. deliver_pending      — claim, deliver, failure propagation, skip (no targets)
8. Duplicate-message guard (mac-zipf)
9. Platform binding auto-resolution for Slack and Telegram
10. Secret redaction in notification bodies delivered as messages
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from mac.messaging_service import FORBIDDEN_MESSAGE_KEYS
from mac.models import (
    Agent,
    AgentMessage,
    MessageType,
    NotFoundError,
    NotifierChannel,
    OperatorNotification,
    ValidationError,
    new_id,
    utcnow,
)
from mac.notifier_service import NotifierService, _message_safe_value


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_agent(agent_id: str = "agent_hub", hermes_instance_id: str = "hermes_1") -> Agent:
    return Agent(
        id=agent_id,
        name=agent_id,
        machine_id="machine_1",
        capabilities=[],
        hermes_instance_id=hermes_instance_id,
        status="active",
        health_status="healthy",
        current_task_id=None,
        running_digest=None,
        created_at=utcnow(),
        updated_at=utcnow(),
        last_seen_at=utcnow(),
        resources={},
    )


class _FakePlatformBinding:
    def __init__(
        self,
        binding_id: str,
        platform: str,
        hermes_instance_id: str,
        external_id: str,
        display_name: str = "#chan",
    ) -> None:
        self.id = binding_id
        self.platform = platform
        self.hermes_instance_id = hermes_instance_id
        self.external_id = external_id
        self.display_name = display_name


class _FakeStore:
    """In-memory store that satisfies the NotifierService interface."""

    def __init__(self) -> None:
        self._channels: Dict[str, dict] = {}  # id -> row dict
        self._notifications: Dict[str, dict] = {}  # id -> row dict
        self._messages: List[dict] = []  # all messages for dedup query

    # --- channel helpers ---

    def _channel_row(self, **kw: Any) -> dict:
        return {
            "id": kw["id"],
            "name": kw["name"],
            "channel_type": kw["channel_type"],
            "enabled": kw["enabled"],
            "event_types": kw["event_types"],
            "target": kw["target"],
            "metadata": kw["metadata"],
            "created_at": kw["created_at"],
            "updated_at": kw["updated_at"],
        }

    # --- Store protocol ---

    def query_one(self, sql: str, params: tuple = ()) -> Optional[dict]:
        # Supports notifier_channels lookups by id or name.
        if "notifier_channels" in sql:
            # Handles both: "WHERE name = ?" and "WHERE id = ? OR name = ?"
            q0 = params[0] if params else None
            q1 = params[1] if len(params) > 1 else None
            for row in self._channels.values():
                if row["id"] == q0 or row["name"] == q0:
                    return row
                if q1 is not None and (row["id"] == q1 or row["name"] == q1):
                    return row
            return None
        if "operator_notifications" in sql and "id = ?" in sql:
            nid = params[0]
            return self._notifications.get(nid)
        return None

    def query_all(self, sql: str, params: tuple = ()) -> List[dict]:
        if "notifier_channels" in sql:
            rows = list(self._channels.values())
            # Apply enabled filter if present.
            if "enabled = ?" in sql:
                idx = list(params).index(next(p for p in params if p in (0, 1)))
                rows = [r for r in rows if r["enabled"] == params[idx]]
            # Apply channel_type filter if present.
            if "channel_type = ?" in sql:
                for i, p in enumerate(params):
                    if isinstance(p, str) and p in {"slack", "telegram", "hermes"}:
                        rows = [r for r in rows if r["channel_type"] == p]
                        break
            return rows
        if "operator_notifications" in sql:
            if "id = ?" in sql and params:
                row = self._notifications.get(params[0])
                return [row] if row else []
            rows = []
            for row in self._notifications.values():
                status = row["status"]
                stale_before = params[0] if params else ""
                # Match the deliver_pending query pattern: pending OR delivering
                delivered_at = row.get("delivered_at")
                if status == "pending":
                    rows.append(row)
                elif status == "delivering":
                    if delivered_at is None or delivered_at < stale_before:
                        rows.append(row)
            return rows
        if "messages" in sql and "notification" in sql:
            # Dedup check: return messages whose payload.notification.id matches.
            import json as _json
            target_id = params[0] if params else None
            hits = []
            for msg in self._messages:
                try:
                    payload = _json.loads(msg.get("payload_json", "{}"))
                    if payload.get("notification", {}).get("id") == target_id:
                        hits.append({"id": msg["id"]})
                except Exception:
                    pass
            return hits
        return []

    def execute(self, sql: str, params: tuple = ()) -> Any:
        result = MagicMock()
        if "INSERT INTO notifier_channels" in sql:
            (
                cid, name, channel_type, enabled, event_types,
                target, metadata, created_at, updated_at,
            ) = params
            self._channels[cid] = self._channel_row(
                id=cid,
                name=name,
                channel_type=channel_type,
                enabled=enabled,
                event_types=event_types,
                target=target,
                metadata=metadata,
                created_at=created_at,
                updated_at=updated_at,
            )
            result.rowcount = 1
        elif "DELETE FROM notifier_channels" in sql:
            cid = params[0]
            self._channels.pop(cid, None)
            result.rowcount = 1
        elif "UPDATE operator_notifications" in sql and "status = 'delivering'" in sql:
            nid = params[1]
            row = self._notifications.get(nid)
            if row and row["status"] in ("pending", "delivering"):
                row["status"] = "delivering"
                row["delivered_at"] = params[0]
                result.rowcount = 1
            else:
                result.rowcount = 0
        elif "UPDATE operator_notifications" in sql:
            # _mark_notification
            status, delivered_at, nid = params
            row = self._notifications.get(nid)
            if row:
                row["status"] = status
                row["delivered_at"] = delivered_at
                result.rowcount = 1
            else:
                result.rowcount = 0
        return result

    def transaction(self):
        import contextlib
        @contextlib.contextmanager
        def _ctx():
            yield self
        return _ctx()

    # --- Test helper: insert a notification ---

    def add_notification(
        self,
        notification_id: str,
        event_type: str = "task.completed",
        channels: str = '["hermes"]',
        status: str = "pending",
        subject_type: str = "task",
        subject_id: str = "task_1",
        title: str = "Test",
        body: str = "body",
        metadata: str = "{}",
    ) -> None:
        import json as _json
        self._notifications[notification_id] = {
            "id": notification_id,
            "event_type": event_type,
            "subject_type": subject_type,
            "subject_id": subject_id,
            "title": title,
            "body": body,
            "channels": channels,
            "metadata": metadata,
            "status": status,
            "created_at": utcnow(),
            "delivered_at": None,
        }

    def add_message(self, message_id: str, payload_json: str) -> None:
        self._messages.append({"id": message_id, "payload_json": payload_json})


def _make_service(
    store: Optional[_FakeStore] = None,
    agents: Optional[List[Agent]] = None,
    bindings: Optional[List[_FakePlatformBinding]] = None,
    sent_messages: Optional[List] = None,
    log_calls: Optional[List] = None,
) -> NotifierService:
    store = store or _FakeStore()
    agents = agents or []
    bindings = bindings or []
    if sent_messages is None:
        sent_messages = []
    if log_calls is None:
        log_calls = []

    agent_map = {a.id: a for a in agents}

    def list_agents() -> List[Agent]:
        return list(agents)

    def get_agent(agent_id: str) -> Agent:
        if agent_id not in agent_map:
            raise NotFoundError("agent not found: %s" % agent_id)
        return agent_map[agent_id]

    def list_platform_bindings() -> List[_FakePlatformBinding]:
        return list(bindings)

    def get_platform_binding(binding_id: str) -> _FakePlatformBinding:
        for b in bindings:
            if b.id == binding_id:
                return b
        raise NotFoundError("binding not found: %s" % binding_id)

    def send_message(
        sender: str,
        recipient: Optional[str],
        message_type: str,
        payload: Dict[str, Any],
    ) -> AgentMessage:
        import json as _json
        msg_id = new_id("msg")
        sent_messages.append(
            {
                "id": msg_id,
                "sender": sender,
                "recipient": recipient,
                "message_type": message_type,
                "payload": payload,
            }
        )
        # Also record in store for dedup check.
        store.add_message(msg_id, _json.dumps(payload))
        return AgentMessage(
            id=msg_id,
            sender_agent_id=sender,
            recipient_agent_id=recipient,
            task_id=None,
            message_type=message_type,
            payload=payload,
            status="pending",
            created_at=utcnow(),
            delivered_at=None,
        )

    def record_log(event: str, **kwargs: Any) -> None:
        log_calls.append({"event": event, **kwargs})

    return NotifierService(
        store,
        list_agents=list_agents,
        get_agent=get_agent,
        list_platform_bindings=list_platform_bindings,
        get_platform_binding=get_platform_binding,
        send_message=send_message,
        record_log=record_log,
    )


# ===========================================================================
# 1. _message_safe_value — secret key renaming
# ===========================================================================


def test_message_safe_value_passes_through_plain_dict():
    data = {"status": "ok", "count": 3}
    assert _message_safe_value(data) == {"status": "ok", "count": 3}


def test_message_safe_value_renames_forbidden_key():
    for key in FORBIDDEN_MESSAGE_KEYS:
        result = _message_safe_value({key: "danger"})
        assert key not in result, "key %r was not renamed" % key
        renamed = "%s_text" % key
        assert result.get(renamed) == "danger"


def test_message_safe_value_renames_forbidden_key_case_insensitive():
    # "CMD" should rename the same as "cmd"
    result = _message_safe_value({"CMD": "whoami"})
    assert "CMD" not in result
    assert result.get("CMD_text") == "whoami"


def test_message_safe_value_avoids_collision_with_double_suffix():
    # If the renamed key is already occupied, keep suffixing until a free slot is found.
    # Dict iteration order is insertion order in Python 3.7+.
    # When 'shell_text' comes after 'shell', 'shell' renames to 'shell_text' first,
    # then 'shell_text' (not a forbidden key itself) is placed as 'shell_text'.
    # This overwrites; to test the double-suffix branch we need the reverse order.
    data = {"shell_text": "already-here", "shell": "bash"}
    result = _message_safe_value(data)
    # 'shell_text' is processed first (not forbidden → kept as-is).
    # 'shell' is forbidden → renamed to 'shell_text', but that's taken → 'shell_text_text'.
    assert "shell" not in result
    assert result["shell_text"] == "already-here"
    assert result["shell_text_text"] == "bash"


def test_message_safe_value_recurses_into_nested_dicts():
    data = {"outer": {"cmd": "ls", "safe": "yes"}}
    result = _message_safe_value(data)
    assert "cmd" not in result["outer"]
    assert result["outer"]["cmd_text"] == "ls"
    assert result["outer"]["safe"] == "yes"


def test_message_safe_value_recurses_into_lists():
    data = [{"script": "rm -rf"}, {"ok": "yes"}]
    result = _message_safe_value(data)
    assert "script" not in result[0]
    assert result[0]["script_text"] == "rm -rf"
    assert result[1] == {"ok": "yes"}


def test_message_safe_value_returns_scalars_unchanged():
    assert _message_safe_value(42) == 42
    assert _message_safe_value("hello") == "hello"
    assert _message_safe_value(None) is None
    assert _message_safe_value(3.14) == 3.14


def test_message_safe_value_handles_empty_dict():
    assert _message_safe_value({}) == {}


def test_message_safe_value_handles_empty_list():
    assert _message_safe_value([]) == []


# ===========================================================================
# 2. configure_channel — validation and upsert
# ===========================================================================


def test_configure_channel_rejects_empty_name():
    svc = _make_service()
    with pytest.raises(ValidationError, match="name is required"):
        svc.configure_channel("", "slack")


def test_configure_channel_rejects_whitespace_name():
    svc = _make_service()
    with pytest.raises(ValidationError, match="name is required"):
        svc.configure_channel("   ", "hermes")


def test_configure_channel_rejects_unsupported_type():
    svc = _make_service()
    with pytest.raises(ValidationError, match="unsupported notifier channel_type"):
        svc.configure_channel("chan", "discord")


def test_configure_channel_accepts_all_supported_types():
    for channel_type in NotifierService.SUPPORTED_CHANNEL_TYPES:
        svc = _make_service()
        ch = svc.configure_channel("test-chan", channel_type)
        assert ch.channel_type == channel_type


def test_configure_channel_stores_event_types_sorted_and_deduped():
    svc = _make_service()
    ch = svc.configure_channel(
        "chan", "slack", event_types=["task.completed", "task.failed", "task.completed"]
    )
    assert ch.event_types == sorted({"task.completed", "task.failed"})


def test_configure_channel_strips_blank_event_types():
    svc = _make_service()
    ch = svc.configure_channel("chan", "slack", event_types=["task.done", "  ", ""])
    assert "" not in ch.event_types
    assert ch.event_types == ["task.done"]


def test_configure_channel_defaults_enabled_true():
    svc = _make_service()
    ch = svc.configure_channel("chan", "hermes")
    assert ch.enabled is True


def test_configure_channel_can_disable_channel():
    svc = _make_service()
    ch = svc.configure_channel("chan", "hermes", enabled=False)
    assert ch.enabled is False


def test_configure_channel_upsert_by_name():
    svc = _make_service()
    ch1 = svc.configure_channel("chan", "slack")
    original_id = ch1.id
    ch2 = svc.configure_channel("chan", "telegram")  # same name, different type
    assert ch2.id == original_id
    assert ch2.channel_type == "telegram"


def test_configure_channel_uses_provided_channel_id_for_new_channel():
    svc = _make_service()
    custom_id = "ntfc_custom123"
    ch = svc.configure_channel("chan", "slack", channel_id=custom_id)
    assert ch.id == custom_id


def test_configure_channel_stores_target_metadata():
    svc = _make_service()
    ch = svc.configure_channel(
        "chan", "slack",
        target={"platform_binding_id": "pb_1"},
        metadata={"note": "ops channel"},
    )
    assert ch.target["platform_binding_id"] == "pb_1"
    assert ch.metadata["note"] == "ops channel"


# ===========================================================================
# 3. get_channel / list_channels / delete_channel
# ===========================================================================


def test_get_channel_raises_not_found_for_missing():
    svc = _make_service()
    with pytest.raises(NotFoundError):
        svc.get_channel("missing_id")


def test_get_channel_by_id_and_name():
    svc = _make_service()
    ch = svc.configure_channel("ops-slack", "slack")
    assert svc.get_channel(ch.id).name == "ops-slack"
    assert svc.get_channel("ops-slack").id == ch.id


def test_list_channels_returns_all_by_default():
    svc = _make_service()
    svc.configure_channel("ch-a", "slack")
    svc.configure_channel("ch-b", "telegram")
    channels = svc.list_channels()
    assert {c.name for c in channels} == {"ch-a", "ch-b"}


def test_list_channels_filter_by_enabled():
    svc = _make_service()
    svc.configure_channel("active", "slack", enabled=True)
    svc.configure_channel("inactive", "hermes", enabled=False)
    active = svc.list_channels(enabled=True)
    assert all(c.enabled for c in active)
    inactive = svc.list_channels(enabled=False)
    assert all(not c.enabled for c in inactive)


def test_delete_channel_removes_it():
    svc = _make_service()
    ch = svc.configure_channel("to-delete", "slack")
    svc.delete_channel(ch.id)
    with pytest.raises(NotFoundError):
        svc.get_channel(ch.id)


def test_delete_channel_raises_not_found_for_missing():
    svc = _make_service()
    with pytest.raises(NotFoundError):
        svc.delete_channel("ntfc_no_such")


# ===========================================================================
# 4. _event_matches — wildcard and exact routing
# ===========================================================================


def test_event_matches_empty_patterns_matches_task_prefix():
    svc = _make_service()
    assert svc._event_matches([], "task.completed") is True
    assert svc._event_matches([], "task.failed") is True


def test_event_matches_empty_patterns_rejects_non_task():
    svc = _make_service()
    assert svc._event_matches([], "agent.heartbeat") is False


def test_event_matches_exact_pattern():
    svc = _make_service()
    assert svc._event_matches(["task.completed"], "task.completed") is True
    assert svc._event_matches(["task.completed"], "task.failed") is False


def test_event_matches_wildcard_pattern():
    svc = _make_service()
    assert svc._event_matches(["task.*"], "task.completed") is True
    assert svc._event_matches(["task.*"], "task.failed") is True
    assert svc._event_matches(["task.*"], "agent.heartbeat") is False


def test_event_matches_multi_pattern():
    svc = _make_service()
    assert svc._event_matches(["task.failed", "agent.*"], "agent.heartbeat") is True
    assert svc._event_matches(["task.failed", "agent.*"], "task.failed") is True
    assert svc._event_matches(["task.failed", "agent.*"], "task.created") is False


# ===========================================================================
# 5. _dedupe_targets
# ===========================================================================


def test_dedupe_targets_removes_duplicate_agent_channel_binding():
    svc = _make_service()
    targets = [
        {"agent_id": "ag1", "channel_type": "slack", "platform_binding_id": "pb1"},
        {"agent_id": "ag1", "channel_type": "slack", "platform_binding_id": "pb1"},
    ]
    result = svc._dedupe_targets(targets)
    assert len(result) == 1


def test_dedupe_targets_keeps_different_agents():
    svc = _make_service()
    targets = [
        {"agent_id": "ag1", "channel_type": "slack", "platform_binding_id": "pb1"},
        {"agent_id": "ag2", "channel_type": "slack", "platform_binding_id": "pb1"},
    ]
    result = svc._dedupe_targets(targets)
    assert len(result) == 2


def test_dedupe_targets_empty_list():
    svc = _make_service()
    assert svc._dedupe_targets([]) == []


# ===========================================================================
# 6. deliver_pending — core delivery flows
# ===========================================================================


def test_deliver_pending_returns_schema():
    svc = _make_service()
    result = svc.deliver_pending()
    assert result["schema"] == "mac.notifier.delivery_result.v1"
    assert result["delivered"] == 0
    assert result["failed"] == 0
    assert result["skipped"] == 0


def test_deliver_pending_skips_when_no_targets_configured():
    store = _FakeStore()
    store.add_notification("notif_1", event_type="task.completed", channels='["hermes"]')
    svc = _make_service(store=store)
    result = svc.deliver_pending()
    assert result["skipped"] == 1
    assert result["delivered"] == 0
    assert store._notifications["notif_1"]["status"] == "skipped"


def test_deliver_pending_delivers_to_configured_agent_channel():
    store = _FakeStore()
    store.add_notification("notif_1", event_type="task.completed", channels='["hermes"]')

    agent = _make_agent("agent_worker_1", "hermes_a")
    sent: List[dict] = []

    svc = _make_service(store=store, agents=[agent], sent_messages=sent)
    svc.configure_channel(
        "ops", "hermes",
        event_types=["task.*"],
        target={"agent_id": "agent_worker_1"},
    )
    result = svc.deliver_pending()
    assert result["delivered"] == 1
    assert len(sent) == 1
    assert sent[0]["recipient"] == "agent_worker_1"
    assert store._notifications["notif_1"]["status"] == "delivered"


def test_deliver_pending_records_failure_and_logs_on_send_error():
    store = _FakeStore()
    store.add_notification("notif_err", event_type="task.failed", channels='["hermes"]')

    agent = _make_agent("agent_hub")
    logs: List[dict] = []

    def bad_send(sender, recipient, message_type, payload):
        raise RuntimeError("webhook timeout")

    svc = NotifierService(
        store,
        list_agents=lambda: [agent],
        get_agent=lambda aid: agent,
        list_platform_bindings=lambda: [],
        get_platform_binding=lambda bid: (_ for _ in ()).throw(NotFoundError("no binding")),
        send_message=bad_send,
        record_log=lambda event, **kw: logs.append({"event": event, **kw}),
    )
    svc.configure_channel(
        "ops-fail", "hermes",
        event_types=["task.*"],
        target={"agent_id": "agent_hub"},
    )
    result = svc.deliver_pending()
    assert result["failed"] == 1
    assert store._notifications["notif_err"]["status"] == "failed"
    assert any("delivery_failed" in log["event"] for log in logs)
    error_results = [r for r in result["results"] if r["status"] == "failed"]
    assert len(error_results) == 1
    assert "webhook timeout" in error_results[0]["error"]


def test_deliver_pending_by_notification_id():
    store = _FakeStore()
    store.add_notification("notif_a", event_type="task.completed", channels='["hermes"]')
    store.add_notification("notif_b", event_type="task.completed", channels='["hermes"]')

    svc = _make_service(store=store)
    # Only deliver notif_a explicitly (no targets, so it skips).
    result = svc.deliver_pending(notification_id="notif_a")
    assert store._notifications["notif_a"]["status"] == "skipped"
    assert store._notifications["notif_b"]["status"] == "pending"


def test_deliver_pending_drains_multiple_notifications():
    store = _FakeStore()
    for i in range(5):
        store.add_notification("notif_%d" % i, event_type="task.completed", channels='["hermes"]')

    svc = _make_service(store=store)
    result = svc.deliver_pending()
    assert result["skipped"] == 5


# ===========================================================================
# 7. Duplicate-message guard (mac-zipf)
# ===========================================================================


def test_deliver_notification_deduplicates_on_existing_message():
    """If a message for this notification.id already exists, skip send."""
    import json as _json
    store = _FakeStore()
    notification_id = "notif_zipf_1"
    store.add_notification(notification_id, event_type="task.completed", channels='["hermes"]')

    agent = _make_agent("agent_hub")
    sent: List[dict] = []
    svc = _make_service(store=store, agents=[agent], sent_messages=sent)
    svc.configure_channel(
        "ops", "hermes",
        event_types=["task.*"],
        target={"agent_id": "agent_hub"},
    )

    # Simulate a message already recorded for this notification.id.
    store.add_message(
        "msg_existing",
        _json.dumps({"notification": {"id": notification_id}}),
    )

    notif = OperatorNotification(
        id=notification_id,
        event_type="task.completed",
        subject_type="task",
        subject_id="task_1",
        title="Test",
        body="body",
        channels=["hermes"],
        metadata={},
        status="pending",
        created_at=utcnow(),
        delivered_at=None,
    )
    result = svc._deliver_notification(notif)
    # Should return the pre-existing message id without sending a new one.
    assert result == ["msg_existing"]
    assert len(sent) == 0


# ===========================================================================
# 8. Platform binding resolution
# ===========================================================================


def test_targets_for_channel_with_agent_id():
    agent = _make_agent("agent_worker_1")
    svc = _make_service(agents=[agent])
    from mac.models import json_dumps
    svc.configure_channel(
        "direct", "hermes",
        target={"agent_id": "agent_worker_1"},
    )
    channels = svc.list_channels()
    assert len(channels) == 1

    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={}, status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    targets = svc._targets_for_channel(channels[0], notif)
    assert len(targets) == 1
    assert targets[0]["agent_id"] == "agent_worker_1"


def test_targets_for_channel_with_platform_binding_id():
    agent = _make_agent("agent_hub", "hermes_hub")
    binding = _FakePlatformBinding("pb_1", "slack", "hermes_hub", "T123/C456")
    svc = _make_service(agents=[agent], bindings=[binding])
    svc.configure_channel(
        "slack-home", "slack",
        event_types=["task.*"],
        target={"platform_binding_id": "pb_1"},
    )
    channels = svc.list_channels()

    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={}, status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    targets = svc._targets_for_channel(channels[0], notif)
    assert len(targets) == 1
    assert targets[0]["agent_id"] == "agent_hub"
    assert targets[0]["platform_binding_id"] == "pb_1"


def test_targets_for_channel_with_hermes_instance_id():
    agent = _make_agent("agent_worker_2", "hermes_ops")
    svc = _make_service(agents=[agent])
    svc.configure_channel(
        "hermes-ops", "hermes",
        target={"hermes_instance_id": "hermes_ops"},
    )
    channels = svc.list_channels()
    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={}, status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    targets = svc._targets_for_channel(channels[0], notif)
    assert len(targets) == 1
    assert targets[0]["agent_id"] == "agent_worker_2"


def test_targets_for_channel_raises_not_found_for_unknown_agent():
    svc = _make_service()  # no agents
    svc.configure_channel(
        "bad-agent", "hermes",
        target={"agent_id": "agent_ghost"},
    )
    channels = svc.list_channels()
    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={}, status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    with pytest.raises(NotFoundError):
        svc._targets_for_channel(channels[0], notif)


# ===========================================================================
# 9. Secret redaction in delivered notification bodies
# ===========================================================================


def test_delivered_notification_body_redacts_forbidden_keys():
    store = _FakeStore()
    store.add_notification(
        "notif_secret",
        event_type="task.completed",
        channels='["hermes"]',
        metadata='{"cmd": "dangerous --token=abc123"}',
    )
    agent = _make_agent("agent_hub")
    sent: List[dict] = []
    svc = _make_service(store=store, agents=[agent], sent_messages=sent)
    svc.configure_channel(
        "ops", "hermes",
        event_types=["task.*"],
        target={"agent_id": "agent_hub"},
    )
    result = svc.deliver_pending()
    assert result["delivered"] == 1
    payload = sent[0]["payload"]
    # The notification dict in the payload must not contain raw 'cmd' key.
    notif_payload = payload.get("notification", {})
    assert "cmd" not in notif_payload, "forbidden key 'cmd' leaked into message payload"


# ===========================================================================
# 10. _auto_hermes_targets fallback
# ===========================================================================


def test_auto_hermes_targets_uses_actor_hermes_instance():
    agent = _make_agent("agent_worker_1", "hermes_worker")
    binding = _FakePlatformBinding("pb_slack", "slack", "hermes_worker", "T999/C111")
    svc = _make_service(agents=[agent], bindings=[binding])

    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={"actor": "agent_worker_1"},
        status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    targets = svc._auto_hermes_targets(notif)
    assert any(t["agent_id"] == "agent_worker_1" for t in targets)


def test_auto_hermes_targets_falls_back_to_all_slack_telegram_when_no_actor():
    agents = [
        _make_agent("agent_hub", "hermes_hub"),
        _make_agent("agent_worker_1", "hermes_hub"),
    ]
    bindings = [
        _FakePlatformBinding("pb_slack", "slack", "hermes_hub", "T1/C2"),
        _FakePlatformBinding("pb_tg", "telegram", "hermes_hub", "chat_999"),
    ]
    svc = _make_service(agents=agents, bindings=bindings)

    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={},
        status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    targets = svc._auto_hermes_targets(notif)
    platforms = {t.get("channel_type") for t in targets}
    assert "slack" in platforms
    assert "telegram" in platforms


def test_auto_hermes_targets_unknown_actor_falls_back_gracefully():
    svc = _make_service()  # no agents or bindings
    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={"actor": "agent_ghost"},
        status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    # Should not raise; unknown actor falls back silently.
    targets = svc._auto_hermes_targets(notif)
    assert isinstance(targets, list)


# ===========================================================================
# 11. Channel event-type filtering during configured_targets resolution
# ===========================================================================


def test_configured_targets_skips_channels_with_no_event_match():
    store = _FakeStore()
    agent = _make_agent("agent_hub")
    svc = _make_service(store=store, agents=[agent])
    # Only listen to agent.* events, but notification is task.completed.
    svc.configure_channel(
        "agent-events", "hermes",
        event_types=["agent.*"],
        target={"agent_id": "agent_hub"},
    )
    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={},
        status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    targets = svc._configured_targets(notif)
    assert targets == []


def test_configured_targets_skips_disabled_channels():
    store = _FakeStore()
    agent = _make_agent("agent_hub")
    svc = _make_service(store=store, agents=[agent])
    svc.configure_channel(
        "disabled-chan", "hermes",
        event_types=["task.*"],
        target={"agent_id": "agent_hub"},
        enabled=False,
    )
    notif = OperatorNotification(
        id="n1", event_type="task.completed",
        subject_type="task", subject_id="t1",
        title="T", body="B", channels=["hermes"],
        metadata={},
        status="pending",
        created_at=utcnow(), delivered_at=None,
    )
    targets = svc._configured_targets(notif)
    assert targets == []


def test_deliver_pending_continuous_delivery_count():
    """Multiple pending notifications all get delivered end-to-end."""
    store = _FakeStore()
    agent = _make_agent("agent_hub")
    sent: List[dict] = []
    svc = _make_service(store=store, agents=[agent], sent_messages=sent)
    svc.configure_channel(
        "ops", "hermes",
        event_types=["task.*"],
        target={"agent_id": "agent_hub"},
    )

    for i in range(3):
        store.add_notification(
            "notif_%d" % i,
            event_type="task.completed",
            channels='["hermes"]',
        )
    result = svc.deliver_pending()
    assert result["delivered"] == 3
    assert len(sent) == 3


def test_delivered_payload_contains_schema_and_status():
    store = _FakeStore()
    agent = _make_agent("agent_hub")
    sent: List[dict] = []
    svc = _make_service(store=store, agents=[agent], sent_messages=sent)
    svc.configure_channel(
        "ops", "hermes",
        event_types=["task.*"],
        target={"agent_id": "agent_hub"},
    )
    store.add_notification("notif_x", event_type="task.running", channels='["hermes"]')
    svc.deliver_pending()
    assert len(sent) == 1
    payload = sent[0]["payload"]
    assert payload["schema"] == "mac.notifier.task_progress.v1"
    assert payload["status"] == "task.running"
    assert payload["notification"]["id"] == "notif_x"
