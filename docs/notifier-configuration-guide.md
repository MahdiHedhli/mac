# Notifier Configuration Guide

The MAC notifier service routes fleet events (task lifecycle changes,
agent heartbeats, deployment outcomes) to human-facing channels.
This guide covers platform binding setup, event routing rules,
template customization, and debugging delivery failures.

---

## Overview

MAC records each notable event as an `operator_notification` row.
The `NotifierService` reads pending rows, matches them against
configured notifier channels, resolves the right agent/binding targets,
and calls `send_message` to deliver them.

### Supported platforms

| `channel_type` | Platform |
|----------------|----------|
| `hermes`       | Any Hermes-backed human channel (direct) |
| `slack`        | Slack workspace via an installed Slack app |
| `telegram`     | Telegram bot |

---

## Platform binding setup

### Slack

1. Create a Slack app at <https://api.slack.com/apps>.
2. Add the `chat:write` and `channels:read` OAuth scopes.
3. Install the app to your workspace and note the **Bot OAuth Token**.
4. In the Hermes configuration for the agent that will receive
   Slack messages, add the bot token under the Slack adapter config.
5. Register the binding in MAC:

```python
binding = cp.register_platform_binding(
    tenant_id,
    hermes_instance_id,   # id of the Hermes instance connected to Slack
    "slack",
    "T<workspace-id>/C<channel-id>",   # Slack workspace + channel IDs
    display_name="#alerts",
    scopes={"channels": ["C<channel-id>"]},
)
```

6. Configure a notifier channel that points at the binding:

```python
cp.configure_notifier_channel(
    "slack-alerts",          # human-readable name
    "slack",
    event_types=["task.*"],  # route all task events
    target={"platform_binding_id": binding.id},
)
```

### Telegram

1. Create a bot via @BotFather and note the **Bot Token**.
2. Start a conversation (or add the bot to a group) and note the **Chat ID**.
3. In the Hermes configuration for the receiving agent, add the token
   under the Telegram adapter config.
4. Register the binding:

```python
binding = cp.register_platform_binding(
    tenant_id,
    hermes_instance_id,
    "telegram",
    "<chat-id>",             # numeric Telegram chat or group ID
    display_name="ops-chat",
)
```

5. Configure the notifier channel:

```python
cp.configure_notifier_channel(
    "telegram-ops",
    "telegram",
    event_types=["task.failed", "task.completed"],
    target={"platform_binding_id": binding.id},
)
```

### Direct Hermes agent (no external platform)

If you want notifications delivered straight to a specific agent's
message queue (useful for automated pipelines or hub agents):

```python
cp.configure_notifier_channel(
    "hub-direct",
    "hermes",
    event_types=["task.*"],
    target={"agent_id": "<hub-agent-id>"},
)
```

---

## Event-to-platform routing rules

Each notifier channel has an `event_types` list that controls which
events it receives.

### Pattern syntax

| Pattern | Matches |
|---------|---------|
| `task.completed` | exactly `task.completed` |
| `task.*`         | any event whose type starts with `task.` |
| `agent.*`        | any event whose type starts with `agent.` |
| *(empty list)*   | all events whose type starts with `task.` (default) |

### Common event types

| Event type | Trigger |
|------------|---------|
| `task.created` | New task posted to the ledger |
| `task.claimed` | A worker agent claimed the task |
| `task.running` | Worker started executing |
| `task.completed` | Task finished successfully |
| `task.failed` | Task failed or was rejected |
| `task.review_requested` | Evidence submitted for review |
| `task.review_approved` | Reviewer approved evidence |
| `task.review_rejected` | Reviewer rejected evidence |
| `agent.heartbeat` | Periodic agent liveness pulse |

### Routing examples

Route only failures to a high-priority on-call channel and all task
events to a lower-priority log channel:

```python
cp.configure_notifier_channel(
    "oncall-failures",
    "slack",
    event_types=["task.failed"],
    target={"platform_binding_id": "<critical-binding-id>"},
)

cp.configure_notifier_channel(
    "task-log",
    "slack",
    event_types=["task.*"],
    target={"platform_binding_id": "<log-binding-id>"},
)
```

### Channel enable/disable

Disable a channel without deleting it (useful during maintenance):

```python
cp.configure_notifier_channel(
    "slack-alerts",
    "slack",
    enabled=False,
)
```

Re-enable it later:

```python
cp.configure_notifier_channel(
    "slack-alerts",
    "slack",
    enabled=True,
)
```

---

## Target resolution

When `deliver_pending` processes a notification it determines the
delivery target by checking the channel's `target` dict in order:

1. **`agent_id`** — deliver directly to that agent.
2. **`platform_binding_id`** — look up the binding; deliver to every
   agent whose `hermes_instance_id` matches the binding's
   `hermes_instance_id`.
3. **`hermes_instance_id`** — deliver to every agent tied to that
   Hermes instance.
4. **`platform`** — scan all bindings for that platform and deliver
   to their agents.

If none of these keys is present and the notification's `channels`
list contains `hermes`, the service falls back to
`_auto_hermes_targets`: it uses the notification's `actor` metadata
field to find the acting agent's Hermes instance, then resolves that
instance's Slack and Telegram bindings. If no actor is set it fans out
to all registered Slack and Telegram bindings.

---

## Template customization

Notification content is stored in `operator_notifications.title` and
`operator_notifications.body`. To customize what operators see, adjust
the calls to `cp.record_notification` (or the service method that
generates the event) before the notification row is written.

The delivered message payload always includes:

```json
{
  "schema": "mac.notifier.task_progress.v1",
  "status": "<event_type>",
  "notification": { ... full notification dict ... },
  "channel_type": "<slack|telegram|hermes>",
  "target": { ... binding/agent metadata ... }
}
```

### Secret redaction in notification bodies

Any dict key whose name (case-insensitive) matches a forbidden token
is automatically renamed to `<key>_text` before delivery. Current
forbidden tokens include `cmd`, `command`, `script`, `shell`, `exec`,
`executable`, `powershell`, and `argv`. This prevents accidental
leakage of shell command strings or secrets into human channels.

---

## Debugging delivery failures

### 1. Check notification status

List pending and failed notifications:

```bash
mac notification list --status pending
mac notification list --status failed
```

Or via Python:

```python
pending = cp.list_notifications(status="pending")
failed  = cp.list_notifications(status="failed")
```

### 2. Inspect the observability log

Failed deliveries are written to the observability log under the event
`notifier.delivery_failed`:

```bash
mac log tail --source notifier --level warning
```

Each log entry includes `notification_id` and the raw error string.

### 3. Retry a specific notification

```python
result = cp.deliver_pending_notifications(notification_id="<note_...>")
print(result)
```

### 4. Webhook validation

**Slack:** confirm the bot is invited to the target channel and the
OAuth token has not expired. Check the Slack Event API dashboard for
`not_in_channel` or `token_revoked` errors.

**Telegram:** confirm the bot is a member of the target group (or
that the chat ID is for a private conversation with the bot). Use
the Telegram Bot API `getUpdates` endpoint to verify recent activity.

### 5. Rate limits

Slack enforces per-channel rate limits (~1 message/second burst).
If delivery is falling behind:

- Reduce the number of event types routed to Slack (prefer `task.failed`
  over `task.*`).
- Add a second notifier channel that routes non-critical events to a
  Telegram channel or a lower-priority Slack channel.

### 6. Claim timeout and stale "delivering" rows

A notification stuck in `delivering` status for longer than
`DELIVERY_CLAIM_TIMEOUT_SECONDS` (default 600 s) is automatically
re-claimed on the next `deliver_pending` sweep. No manual intervention
is needed unless the timeout has been extended and the sweep is
infrequent.

To force an immediate re-delivery sweep:

```python
result = cp.deliver_pending_notifications(limit=100)
```

### 7. Duplicate-message guard

If a retry run encounters a notification whose `id` already appears
in a previously delivered message's payload, it returns that message's
id without sending a new one. This prevents duplicate alerts when a
worker crashes after sending but before marking the notification as
`delivered`.

---

## Managing channels via the CLI

```bash
# List all configured notifier channels
mac notifier list

# Show a single channel
mac notifier show <channel-name-or-id>

# Delete a channel
mac notifier delete <channel-name-or-id>
```

---

## Reference

| Field | Description |
|-------|-------------|
| `name` | Human-readable identifier, unique per fleet |
| `channel_type` | `hermes`, `slack`, or `telegram` |
| `event_types` | List of exact names or `prefix.*` wildcards |
| `target` | Dict with one of: `agent_id`, `platform_binding_id`, `hermes_instance_id`, `platform` |
| `metadata` | Freeform dict for operator notes |
| `enabled` | `true`/`false` — disabled channels are skipped during delivery |
