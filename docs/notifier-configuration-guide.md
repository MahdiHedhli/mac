# Notifier Configuration Guide

This guide covers how to configure the MAC notification system to deliver
task-progress alerts and fleet events to operator-facing channels (Slack,
Telegram, or internal Hermes-backed dashboards). It explains platform binding
setup, event-to-channel routing rules, template customization, and a debugging
section for when delivery silently fails.

---

## 1. How the Notifier Works

MAC records every task-lifecycle milestone as an `OperatorNotification` row with
`status=pending`. A background drain loop (or an explicit API call to
`deliver_pending_notifications`) picks up pending rows and routes each one to
the configured human channels via `NotifierService`.

Key concepts:

- **Notifier channel** — a named, typed delivery target (Hermes, Slack, or
  Telegram) that optionally filters by event type. Channels are stored in the
  `notifier_channels` table.
- **Platform binding** — a registered link between a Hermes instance (the AI
  agent) and an external chat platform (Slack workspace, Telegram bot). Bindings
  tell the notifier which human-readable chat handle an agent can deliver to.
- **Operator notification** — a single ledger row that carries the event type,
  title, body, and a list of channel names (`hermes`, `slack`, `telegram`,
  `dashboard`). Each row is claimed atomically and delivered at most once per
  destination.

Delivery flow:

```
record_notification()
  -> operator_notifications (status=pending)
     -> deliver_pending_notifications()
        -> for each enabled channel whose event_types matches:
             _deliver_notification()
               -> dedup check (any existing message for this notification.id?)
               -> send_message(notifier, agent_id, status_update, payload)
               -> mark notification delivered / failed / skipped
```

---

## 2. Platform Binding Setup

### 2a. Slack App

1. Create a Slack app at https://api.slack.com/apps with the following
   OAuth scopes: `chat:write`, `channels:read`, `groups:read`.
2. Install the app to your workspace and note the Bot User OAuth Token.
3. Create or identify the target channel (e.g. `#mac-alerts`) and invite the
   bot to it.
4. Register the binding in MAC:

```python
cp.register_platform_binding(
    hermes_instance_id="<your-hermes-instance-id>",
    platform="slack",
    external_id="C0XXXXXXXXX",   # Slack channel ID (not display name)
    display_name="#mac-alerts",
)
```

5. Store the bot token as a secret and configure the Hermes Slack channel
   integration so the Hermes instance can actually POST to that channel.

### 2b. Telegram Bot

1. Create a bot via @BotFather (`/newbot`). Copy the API token.
2. Add the bot to a group or identify the chat ID for a private chat.
   Use `https://api.telegram.org/bot<token>/getUpdates` after sending a
   message to get the numeric chat ID.
3. Register the binding in MAC:

```python
cp.register_platform_binding(
    hermes_instance_id="<your-hermes-instance-id>",
    platform="telegram",
    external_id="-1001234567890",  # numeric chat ID (negative = group)
    display_name="MAC Alerts Group",
)
```

4. Configure the Hermes Telegram channel integration with the bot token so the
   Hermes instance can send messages to that chat.

### 2c. Hermes (Internal Dashboard)

No external setup is required for `hermes`-type channels. The notifier sends
an `AgentMessage` (type `status_update`) directly to the target agent's inbox.
The agent surfaces it in whatever dashboard or UI it drives.

---

## 3. Configuring Notifier Channels

Use `configure_notifier_channel` (or the Python API `NotifierService.configure_channel`)
to define how notifications are routed.

### Parameters

| Parameter      | Type              | Description |
|----------------|-------------------|-------------|
| `name`         | str               | Unique human-readable name (required). |
| `channel_type` | str               | One of `hermes`, `slack`, `telegram`. |
| `event_types`  | list[str]         | Event patterns to match (see §4). Empty = all `task.*` events. |
| `target`       | dict              | Routing hint (see below). |
| `metadata`     | dict              | Arbitrary operator notes (not used in routing). |
| `enabled`      | bool              | `True` (default) to activate the channel. |

### Target Routing Options

The `target` dict drives how the notifier resolves the final agent to deliver
to. Exactly one of the following keys should be set:

**Direct agent** — deliver to a known agent ID:
```python
target={"agent_id": "agent_hub"}
```

**Platform binding** — resolve the agent through a registered binding:
```python
target={"platform_binding_id": "pb_abc123"}
```

**Hermes instance** — deliver to all agents registered under this Hermes
instance:
```python
target={"hermes_instance_id": "hermes_xyz"}
```

**Platform broadcast** — deliver to all bindings of a given platform type:
```python
target={"platform": "slack"}
```

If `target` is empty and the notification carries `channel=hermes`, the
notifier falls back to `_auto_hermes_targets`, which first tries the actor's
Hermes instance and then broadcasts to all registered Slack/Telegram bindings.

### Examples

**Route all task events to a Slack channel:**
```python
cp.configure_notifier_channel(
    "team-slack",
    "slack",
    event_types=["task.*"],
    target={"platform_binding_id": "pb_slack_general"},
)
```

**Route task failures only to a Telegram alert group:**
```python
cp.configure_notifier_channel(
    "ops-telegram-failures",
    "telegram",
    event_types=["task.failed", "task.error"],
    target={"platform_binding_id": "pb_tg_oncall"},
)
```

**Route all events to a specific internal Hermes agent:**
```python
cp.configure_notifier_channel(
    "hermes-dashboard",
    "hermes",
    target={"agent_id": "agent_dashboard_bot"},
)
```

---

## 4. Event-to-Platform Routing Rules

### Event Type Patterns

`event_types` is a list of string patterns evaluated in order. Two pattern
forms are supported:

- **Exact match**: `"task.completed"` — matches only that event type.
- **Wildcard suffix**: `"task.*"` — matches any event whose type starts with
  `task.`.

If `event_types` is empty (the default), the channel matches every event whose
type begins with `task.`. To match non-task events you must list them
explicitly.

### Channel-to-Notification Gating

A channel delivers a notification only when **both** of these conditions hold:

1. The channel's `event_types` pattern matches the notification's `event_type`.
2. The channel's `channel_type` appears in the notification's `channels` list,
   **or** the notification includes `hermes` in its `channels` list (Hermes is
   treated as a universal default for all configured channels).

This means a Slack channel with `event_types=["task.*"]` will receive all
task notifications that include `slack` or `hermes` in their channel list.

### Common Event Types

| Event Type          | When it fires |
|---------------------|---------------|
| `task.completed`    | Task transitions to `completed`. |
| `task.failed`       | Task transitions to `failed`. |
| `task.started`      | Task claimed and work begins. |
| `task.needs_review` | Task waiting for operator review. |
| `task.error`        | Unexpected error during execution. |
| `agent.registered`  | New agent comes online. |
| `agent.offline`     | Agent heartbeat missed threshold. |

---

## 5. Template Customization

The notification `title` and `body` are set at creation time by the code that
calls `record_notification`. There is no Jinja/handlebars template engine at
the notifier layer; the message text is authored by the emitting subsystem.

### Custom notification body at emit time

```python
cp.record_notification(
    "task.completed",
    title="Task #%s completed" % task.id,
    body="Agent %s finished '%s' in %.1fs. Evidence: %s" % (
        agent_id, task.title, elapsed_seconds, evidence_url,
    ),
    channels=["slack", "telegram"],
    subject_type="task",
    subject_id=task.id,
    metadata={"actor": agent_id},
)
```

### Secret Redaction in Payloads

The notifier automatically sanitizes notification payloads before delivery via
`_message_safe_value`. Any dict key whose lowercase form matches a name in
`FORBIDDEN_MESSAGE_KEYS` (`argv`, `cmd`, `code`, `command`, `exec`,
`executable`, `powershell`, `script`, `shell`) is renamed to `<key>_text`
before the payload is sent to `send_message`. This prevents shell commands,
scripts, or credential-bearing fields from appearing verbatim in chat messages.

This sanitization is recursive — nested dicts and lists are also cleaned. If a
renamed key collides with an existing key, `_text` is appended again until the
name is unique.

---

## 6. Delivery Mechanics

### Claim-and-Drain

`deliver_pending_notifications` uses optimistic locking to prevent double
delivery in multi-worker fleets:

1. Rows with `status=pending` are selected.
2. Stale `status=delivering` rows (older than 600 s) are also re-eligible.
3. Each row is atomically claimed with an `UPDATE … WHERE status = 'pending'`
   (rowcount must equal 1 to proceed).
4. If the claim wins, delivery proceeds; if it loses (another worker claimed
   the row concurrently), the row is silently skipped.

The `DELIVERY_CLAIM_TIMEOUT_SECONDS = 600` constant controls the stale-claim
window. Increase it in environments where delivery takes longer than 10 minutes.

### Deduplication

Before calling `send_message`, the notifier queries the `messages` table for
any existing `AgentMessage` whose `payload.notification.id` matches the current
notification ID. If one exists, the IDs are returned directly and `send_message`
is NOT called again. This guards against crash-between-send-and-mark failures
resulting in duplicate chat messages.

### Retry / Backoff

There is no built-in exponential backoff inside `NotifierService`. Instead:

- A failed delivery sets `status=failed`; the row is not automatically retried.
- Stale `delivering` rows (claim timeout exceeded) are re-eligible on the next
  drain pass — this covers process crashes between claim and mark.
- To manually retry a failed notification, reset `status` to `pending` directly
  in the store, or call `deliver_pending_notifications(notification_id=<id>)`.

For high-volume or latency-sensitive setups, run `deliver_pending_notifications`
on a short cron interval (e.g. every 30 s) and ensure your Hermes instances
have low-latency channel connectivity.

---

## 7. Debugging Delivery Failures

### Step 1: Check notification status

```python
n = cp.get_notification("<notification_id>")
print(n.status)   # pending | delivering | delivered | failed | skipped
print(n.channels) # which platforms were requested
```

Or query the store:
```sql
SELECT id, event_type, status, delivered_at, channels
FROM operator_notifications
ORDER BY created_at DESC
LIMIT 20;
```

### Step 2: Check observability log for delivery errors

The notifier records every failure via `record_log("notifier.delivery_failed", ...)`.
Query the observability log:

```python
events = cp.list_observability_events(name="notifier.delivery_failed", limit=10)
for e in events:
    print(e.detail)
```

The `detail` dict includes `notification_id` and `error` (the exception
message), which usually points to the root cause (webhook URL unreachable,
auth failure, rate limit, etc.).

### Step 3: Validate webhook / bot token connectivity

**Slack:** Make sure the bot token (`xoxb-…`) is valid and has not been revoked.
Test with:
```bash
curl -s -X POST https://slack.com/api/chat.postMessage \
  -H "Authorization: Bearer $SLACK_BOT_TOKEN" \
  -d "channel=C0XXXXXXXXX&text=test" | python3 -m json.tool
```
A successful response includes `"ok": true`. Error codes like `not_in_channel`
or `invalid_auth` identify the fix needed.

**Telegram:** Verify the bot token and chat ID:
```bash
curl -s "https://api.telegram.org/bot${TG_BOT_TOKEN}/sendMessage" \
  -d "chat_id=-1001234567890&text=test"
```
Check for `"ok": true`. `"chat not found"` means the bot is not in the group;
`"Unauthorized"` means the token is invalid.

### Step 4: Check platform bindings

Ensure bindings exist and point to the correct Hermes instance:
```python
bindings = cp.identity.list_platform_bindings()
for b in bindings:
    print(b.platform, b.external_id, b.hermes_instance_id)
```

If no bindings exist for the target platform, the notifier will skip the
notification (no targets resolved → `status=skipped`).

### Step 5: Check channel configuration

```python
channels = cp.list_notifier_channels()
for ch in channels:
    print(ch.name, ch.channel_type, ch.enabled, ch.event_types, ch.target)
```

Common misconfigurations:
- `enabled=False` — channel is disabled.
- `event_types` does not match the notification's event type.
- `target` is empty and no platform bindings are registered.
- `channel_type` does not appear in the notification's `channels` list
  (and `hermes` is also absent).

### Step 6: Force re-delivery of a specific notification

```python
# Reset status to pending (use with care in production)
cp.store.execute(
    "UPDATE operator_notifications SET status = 'pending', delivered_at = NULL WHERE id = ?",
    ("<notification_id>",),
)
result = cp.deliver_pending_notifications(notification_id="<notification_id>")
print(result)
```

### Step 7: Rate Limits

Slack enforces ~1 req/s per channel (Tier 3 methods). If notifications burst,
you may see `ratelimited` errors. The notifier does not currently implement
per-platform rate-limit backoff; for high-traffic fleets, batch notifications
or add a rate-limiting wrapper around `send_message`.

Telegram enforces 30 messages/second (global) and 20 messages/minute per
group. For large fleets, funnel all group notifications through a single
binding rather than broadcasting per-agent.

---

## 8. Quick Reference

### Python API

```python
# Configure a channel
ch = cp.configure_notifier_channel(
    "my-channel",          # name
    "slack",               # channel_type: hermes | slack | telegram
    event_types=["task.*"],
    target={"platform_binding_id": "pb_123"},
    enabled=True,
)

# List channels
cp.list_notifier_channels(enabled=True, channel_type="slack")

# Get a channel by name or ID
cp.get_notifier_channel("my-channel")

# Delete a channel
cp.delete_notifier_channel("my-channel")

# Record a notification
cp.record_notification(
    "task.completed",
    title="Task done",
    body="Details here",
    channels=["slack", "hermes"],
    subject_type="task",
    subject_id="task_abc123",
)

# Drain pending notifications
result = cp.deliver_pending_notifications(limit=50)
print(result["delivered"], result["failed"], result["skipped"])

# Re-deliver a specific notification
result = cp.deliver_pending_notifications(notification_id="note_xyz")
```

### Supported Channel Types

| Type      | Destination | Requires binding? |
|-----------|-------------|-------------------|
| `hermes`  | Agent inbox | No (uses agent_id or hermes_instance_id) |
| `slack`   | Slack channel | Yes — platform_binding with platform=slack |
| `telegram`| Telegram chat | Yes — platform_binding with platform=telegram |
