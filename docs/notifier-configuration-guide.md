# Notifier Configuration Guide

MAC routes task-lifecycle events to human-facing channels so operators can
see what the fleet is doing without polling a dashboard. This document
explains how to configure channels, how event-to-platform routing works,
how to customize notification templates, and how to diagnose delivery
failures.

---

## Overview

`NotifierService` is the delivery bridge inside the MAC hub. When a task
transitions (claimed, running, completed, failed, etc.) the hub writes an
`operator_notification` row. A background drain loop (or an explicit call
to `deliver_pending_notifications`) then picks up those rows and sends a
message to every agent whose Hermes instance is attached to a matching
*notifier channel*.

Notification flow:

```
task lifecycle event
        │
        ▼
operator_notifications table  (status = "pending")
        │
        ▼
NotifierService.deliver_pending()
        │
        ├─ channel filter (event_types)
        ├─ platform-binding resolution
        ├─ deduplication
        ├─ _message_safe_value() — redact forbidden keys
        │
        ▼
AgentMessage → hub agent inbox
        │
        ▼
Hermes platform adapter → Slack / Telegram / Discord webhook
```

---

## Channel types

Three channel types are supported out of the box:

| Type | Description |
|------|-------------|
| `hermes` | Any Hermes-backed agent; the hub auto-discovers targets from platform bindings |
| `slack` | Route to a specific Slack workspace/channel via a registered platform binding |
| `telegram` | Route to a Telegram chat via a registered platform binding |

---

## Registering a platform binding

Before you can route notifications to Slack or Telegram you must register a
*platform binding* — a record that ties a Hermes instance to an external
workspace or chat ID.

```bash
# Register a Slack workspace binding
mac hub platform-binding register \
    --tenant ops \
    --hermes-instance hub \
    --platform slack \
    --external-id "T0EXAMPLE/C0EXAMPLE" \
    --display-name "#fleet-alerts"

# Register a Telegram chat binding
mac hub platform-binding register \
    --tenant ops \
    --hermes-instance hub \
    --platform telegram \
    --external-id "tg_chat_id_here" \
    --display-name "fleet-alerts"
```

The binding ID returned by these commands is what you supply as
`platform_binding_id` in the notifier channel target.

---

## Configuring a notifier channel

### CLI

```bash
# Deliver all task events to a Slack channel
mac hub notifier channel configure \
    --name "slack-alerts" \
    --type slack \
    --event-types "task.*" \
    --target platform_binding_id=pbind_<id>

# Only deliver failure events to a Telegram chat
mac hub notifier channel configure \
    --name "tg-failures" \
    --type telegram \
    --event-types "task.failed,task.needs_review" \
    --target platform_binding_id=pbind_<id>

# Disable a channel (stops delivery without deleting configuration)
mac hub notifier channel configure \
    --name "slack-alerts" \
    --enabled false
```

### Python API

```python
from mac.services import ControlPlane

cp = ControlPlane(store, secret_key=secret_key)

# Route all task events to Slack
cp.configure_notifier_channel(
    "slack-alerts",
    "slack",
    event_types=["task.*"],
    target={"platform_binding_id": "pbind_<id>"},
)

# Route to a specific agent by ID
cp.configure_notifier_channel(
    "direct-worker-1",
    "hermes",
    event_types=["task.failed"],
    target={"agent_id": "agent_<id>"},
)
```

---

## Event-to-platform routing rules

### Event-type filters

Each channel has an optional `event_types` list.

- **Empty list** — matches all `task.*` events (task.claimed, task.running,
  task.completed, task.failed, task.needs_review, etc.).
- **Exact match** — `"task.failed"` delivers only on that event.
- **Wildcard suffix** — `"task.*"` delivers for any event whose name starts
  with `"task."`. Multiple patterns can be supplied; the channel matches if
  *any* pattern matches.

```text
event_types = []           → matches: task.claimed, task.running, …
event_types = ["task.*"]   → same as above
event_types = ["task.failed", "task.needs_review"]  → only those two
event_types = ["deploy.*"] → deploy.started, deploy.completed, …
```

### Auto-hermes fallback

When a notification carries the `"hermes"` channel tag and no configured
channel yields any targets, `NotifierService` falls back to
`_auto_hermes_targets`: it enumerates all registered Slack and Telegram
platform bindings and sends to every agent attached to those Hermes
instances.

This means operators always receive task progress even before explicitly
configuring channels — as long as at least one Slack or Telegram binding
exists in the hub.

### Channel-type vs notification channels

Each `operator_notification` row carries a `channels` list (e.g.
`["dashboard", "hermes"]`). A configured notifier channel is included in
target resolution when:

- `channel.channel_type` is in the notification's `channels` list, **OR**
- `"hermes"` is in the notification's `channels` list (broadest match)

---

## Secret redaction in notification bodies

Before any notification payload is sent to the message bus, every dict in
the payload tree is passed through `_message_safe_value`. This function
renames any key that appears in the `FORBIDDEN_MESSAGE_KEYS` set by
appending `_text`:

```
FORBIDDEN_MESSAGE_KEYS = {
    "argv", "cmd", "code", "command", "exec",
    "executable", "powershell", "script", "shell"
}
```

Example: a notification whose metadata contains `{"command": "run-deploy.sh"}`
is rewritten to `{"command_text": "run-deploy.sh"}` before it reaches the
Hermes agent inbox. This prevents prompt-injection attacks where a malicious
task body tries to slip shell commands through the notification channel.

The renaming is key-case-insensitive (`COMMAND` → `COMMAND_text`) and
collision-safe — if the renamed key already exists, `_text` is appended
repeatedly until a free slot is found.

---

## Template customization

Notification titles and bodies are generated by
`ControlPlane._build_notification_spec` in `services.py`. Each lifecycle
event type has a dedicated branch that sets `title`, `body`, and
`channels`. To change the copy for a specific event:

1. Find the relevant `if event_type == "task.claimed":` branch.
2. Edit `title` and `body` to match your fleet's language.
3. Adjust `channels` if you want the event routed differently (e.g. add
   `"telegram"` to make all claims also go to Telegram regardless of
   channel filter).

All changes are local to the hub — no redeploy of worker agents needed.

---

## Debugging delivery failures

### Step 1 — inspect pending notifications

```bash
mac hub notification list --status pending
mac hub notification list --status failed
```

### Step 2 — check channel configuration

```bash
mac hub notifier channel list
```

Look for:
- `enabled: false` — channel is paused.
- Empty `target` — channel has no routing info; nothing will be sent.
- `event_types` — confirm the pattern matches the failing event.

### Step 3 — validate webhook reachability

For Slack channels, the Hermes instance needs a valid `SLACK_BOT_TOKEN`
with `chat:write` permission in the target workspace.

For Telegram channels, the Hermes instance needs a `TELEGRAM_BOT_TOKEN`
and the bot must have been started in the target chat.

Test connectivity:

```bash
# Slack
curl -H "Authorization: Bearer <SLACK_BOT_TOKEN>" \
     "https://slack.com/api/auth.test"

# Telegram
curl "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getMe"
```

### Step 4 — force a single-notification retry

```bash
mac hub notification deliver --notification-id note_<id>
```

This bypasses the 600-second stale-claim window and re-runs delivery for
one notification immediately.

### Step 5 — rate limit and retry exhaustion

Notifications that fail delivery are marked `status=failed`.  The hub
does **not** automatically retry failed notifications — the drain loop
only picks up `status=pending` or `status=delivering` rows that have
exceeded the claim timeout.

To requeue a failed notification for retry:

```bash
mac hub notification reset --notification-id note_<id>
```

This sets `status=pending` so the next drain pass will attempt delivery.

### Common failure patterns

| Symptom | Likely cause |
|---------|-------------|
| `status=skipped`, 0 delivered | No enabled channel matches the event type, and auto-hermes found no platform bindings |
| `status=failed`, error contains `agent ... not found` | The target `agent_id` in the channel's `target` has been deleted |
| `status=failed`, webhook error | Slack/Telegram token is invalid, revoked, or the bot was removed from the channel |
| Notifications pile up as `delivering` | A drain pass crashed after claiming but before marking; rows expire after 600 seconds and are automatically reclaimed |
| Duplicate messages | Two drain passes ran concurrently on the same notification; the dedup check in `_deliver_notification` should prevent this — check for `json_extract(payload, '$.notification.id')` index on the `messages` table |

---

## Reference

### NotifierService constructor

| Parameter | Type | Description |
|-----------|------|-------------|
| `store` | `Store` | The hub's SQLite or Postgres store |
| `list_agents` | `() -> List[Agent]` | Returns all registered agents |
| `get_agent` | `(id) -> Agent` | Fetches one agent by ID |
| `list_platform_bindings` | `() -> List[PlatformBinding]` | Returns all bindings |
| `get_platform_binding` | `(id) -> PlatformBinding` | Fetches one binding by ID |
| `send_message` | `(sender, recipient, type, payload) -> AgentMessage` | Creates a hub message |
| `record_log` | `(event_type, **kw) -> None` | Writes an observability log entry |

### NotifierChannel fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | `str` | Auto-generated `ntfc_…` identifier |
| `name` | `str` | Human-readable unique name |
| `channel_type` | `str` | `hermes`, `slack`, or `telegram` |
| `enabled` | `bool` | If `False`, channel is ignored during delivery |
| `event_types` | `List[str]` | Patterns to match (empty = all `task.*`) |
| `target` | `dict` | Routing target: `agent_id`, `platform_binding_id`, or `hermes_instance_id` |
| `metadata` | `dict` | Arbitrary operator annotations |

### SUPPORTED_CHANNEL_TYPES

```python
NotifierService.SUPPORTED_CHANNEL_TYPES = {"hermes", "slack", "telegram"}
```

### DELIVERY_CLAIM_TIMEOUT_SECONDS

```python
NotifierService.DELIVERY_CLAIM_TIMEOUT_SECONDS = 600
```

Notifications in `status=delivering` that have not been updated in 600
seconds are reclaimed by the next drain pass, enabling crash recovery
without operator intervention.
