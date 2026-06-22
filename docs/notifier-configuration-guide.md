# NotifierService Configuration Guide

This guide covers how to configure and operate the MAC **NotifierService** —
the bridge that routes durable `operator_notifications` rows to Slack, Telegram,
and Hermes-backed human channels. It also explains event-to-platform routing
rules, template customization, and how to debug delivery failures.

---

## Table of Contents

1. [Architecture Overview](#1-architecture-overview)
2. [Platform Binding Setup](#2-platform-binding-setup)
   - [Slack App](#21-slack-app)
   - [Telegram Bot](#22-telegram-bot)
   - [Discord Webhook](#23-discord-webhook)
3. [Notifier Channels](#3-notifier-channels)
   - [Channel Types](#31-channel-types)
   - [Creating a Channel](#32-creating-a-channel)
   - [Event-to-Platform Routing Rules](#33-event-to-platform-routing-rules)
   - [Template Customization](#34-template-customization)
4. [Delivery Pipeline](#4-delivery-pipeline)
   - [How Delivery Works](#41-how-delivery-works)
   - [Claim Timeout and Retry](#42-claim-timeout-and-retry)
   - [Batching](#43-batching)
   - [Deduplication](#44-deduplication)
5. [Debugging Delivery Failures](#5-debugging-delivery-failures)
   - [Webhook Validation](#51-webhook-validation)
   - [Rate Limits](#52-rate-limits)
   - [Retry Exhaustion](#53-retry-exhaustion)
   - [Observability Log](#54-observability-log)
6. [Secret Redaction](#6-secret-redaction)
7. [API Quick Reference](#7-api-quick-reference)

---

## 1. Architecture Overview

```
Task / Workflow
     │  record_notification()
     ▼
operator_notifications table   <── durable, survives restart
     │  deliver_pending()
     ▼
NotifierService
 ├─ list enabled NotifierChannels that match the event_type
 ├─ resolve each channel → one or more (agent_id, channel_type) targets
 │    (platform_binding_id → hermes_instance_id → agent list)
 └─ send_message(sender="notifier", recipient=agent_id, type="status_update")
         │
         ▼
    Hermes agent gateway → Slack / Telegram / Discord outbound
```

Key design properties:

- **Durable**: notifications are written to the DB before any delivery attempt.
  If the process crashes mid-delivery the notification reverts to `pending`
  via the claim-timeout mechanism and is retried.
- **Exactly-once guard**: before sending, the service checks whether a
  `messages` row already carries `payload.notification.id = <id>`. If so it
  returns the existing message IDs and skips the send, preventing duplicates
  across retries.
- **Fan-out**: a single notification may be delivered to multiple agents
  (Slack workspace + Telegram group + on-call agent) in one `deliver_pending`
  call. Duplicate (agent, channel_type, binding) triples are de-duplicated
  before sending.

---

## 2. Platform Binding Setup

A **platform binding** links a Hermes instance (an operator's chat gateway) to
an external chat account (Slack workspace, Telegram bot chat, Discord webhook).
The NotifierService resolves bindings to find which agent should relay the
notification outbound.

### 2.1 Slack App

1. Create a Slack App at <https://api.slack.com/apps>.
2. Enable **Incoming Webhooks** and install the app to the target workspace.
3. Copy the **Webhook URL** (stored as a secret in MAC's secret store).
4. Register the binding:

```python
cp.identity.register_platform_binding(
    tenant_id="my-tenant",
    hermes_instance_id="instance_hermes_prod",
    platform="slack",
    external_id="WXXXXXXXXX",          # Slack workspace ID
    display_name="ops-slack-workspace",
    metadata={"webhook_url_secret": "slack_webhook_prod"},  # pointer to secret
)
```

The `webhook_url_secret` key in `metadata` is **a reference to a secret name**,
not the URL itself. Never store raw tokens in the platform binding row.

### 2.2 Telegram Bot

1. Message `@BotFather` on Telegram and create a new bot (`/newbot`).
2. Copy the **Bot Token**.
3. Start a conversation with the bot (or add it to a group) to get a Chat ID.
4. Register the binding:

```python
cp.identity.register_platform_binding(
    tenant_id="my-tenant",
    hermes_instance_id="instance_hermes_prod",
    platform="telegram",
    external_id="-1001234567890",      # Telegram chat_id (negative for groups)
    display_name="ops-telegram-group",
    metadata={"bot_token_secret": "telegram_bot_prod"},
)
```

### 2.3 Discord Webhook

Discord is not a native `channel_type` in NotifierService (supported types are
`hermes`, `slack`, `telegram`). To route to Discord, configure a Hermes instance
that has a Discord gateway, then use `channel_type=hermes` with that instance's
`hermes_instance_id` as the target:

```python
cp.configure_notifier_channel(
    "discord-alerts",
    "hermes",
    event_types=["task.failed", "task.needs_review"],
    target={"hermes_instance_id": "instance_discord_gateway"},
)
```

The Hermes gateway on that instance handles the Discord delivery.

---

## 3. Notifier Channels

A **NotifierChannel** is a persistent routing rule stored in the
`notifier_channels` table. Each channel answers the question:
*"For events of type X, send to target Y via channel type Z."*

### 3.1 Channel Types

| Type       | Description |
|------------|-------------|
| `hermes`   | Deliver via a Hermes agent (agent_id, hermes_instance_id, or platform_binding_id). The Hermes gateway translates to the bound external platform. |
| `slack`    | Explicit Slack delivery. Target must resolve to an agent whose Hermes instance has a Slack platform binding. |
| `telegram` | Explicit Telegram delivery. Same resolution logic as Slack. |

### 3.2 Creating a Channel

Use the API or the Python SDK:

```bash
# API
curl -X POST /notifier/channels \
  -H "Content-Type: application/json" \
  -d '{
    "name": "ops-slack",
    "channel_type": "slack",
    "event_types": ["task.failed", "task.needs_review"],
    "target": {"platform_binding_id": "binding_xxxxxxxx"},
    "enabled": true
  }'
```

```python
# SDK
ch = cp.configure_notifier_channel(
    "ops-slack",
    "slack",
    event_types=["task.failed", "task.needs_review"],
    target={"platform_binding_id": "binding_xxxxxxxx"},
    enabled=True,
)
```

Fields:

| Field | Required | Description |
|-------|----------|-------------|
| `name` | yes | Human-readable unique name |
| `channel_type` | yes | `hermes`, `slack`, or `telegram` |
| `event_types` | no | List of event patterns; empty means "all task.* events" |
| `target` | no | Routing hint: `agent_id`, `platform_binding_id`, or `hermes_instance_id` |
| `metadata` | no | Free-form operator notes |
| `enabled` | no | `true` (default) or `false` to pause the channel |

### 3.3 Event-to-Platform Routing Rules

Event patterns are matched with the `_event_matches` logic:

- **Exact match**: `"task.failed"` → matches only `task.failed`.
- **Wildcard suffix**: `"task.*"` → matches `task.completed`, `task.failed`,
  `task.needs_review`, `task.claimed`, etc.
- **Empty list** (default): matches any event whose type starts with `"task."`.

To route all project-level events to an additional channel:

```python
cp.configure_notifier_channel(
    "project-watch",
    "hermes",
    event_types=["project.*"],
    target={"hermes_instance_id": "instance_hermes_ops"},
)
```

### 3.4 Template Customization

Notification content is driven by the `operator_notification` row fields:

- `title` — short subject line
- `body` — full message body
- `event_type` — used for routing and can appear in the Hermes message payload
- `metadata` — arbitrary JSON; merged into the `notification` sub-object of the
  message payload

The message schema sent to each agent is:

```json
{
  "schema": "mac.notifier.task_progress.v1",
  "status": "<event_type>",
  "notification": { /* full OperatorNotification.to_dict() */ },
  "channel_type": "slack",
  "target": { /* binding info except agent_id */ }
}
```

Customize the body by calling `record_notification` with tailored `title` /
`body` strings. Templating at the Hermes gateway layer (e.g. Slack Block Kit
layout) is configured per-Hermes-instance, not in MAC.

---

## 4. Delivery Pipeline

### 4.1 How Delivery Works

`deliver_pending_notifications()` (maps to `POST /notifier/deliver`) runs the
delivery loop:

1. **Query**: fetch all `pending` notifications plus any `delivering` rows whose
   `delivered_at` is older than `DELIVERY_CLAIM_TIMEOUT_SECONDS` (10 minutes).
2. **Claim**: atomically update `status='delivering'` with the current timestamp.
   If the row was already claimed by a concurrent worker the update returns
   `rowcount=0` and this worker skips it.
3. **Resolve targets**: walk enabled channels, filter by `event_type`, resolve
   `platform_binding_id` / `hermes_instance_id` / `agent_id` to a concrete
   `(agent_id, channel_type)` list. De-duplicate.
4. **Auto-hermes fallback**: if no configured channels match and the notification
   has `channels=["hermes"]`, the service tries to find the actor's Hermes
   instance (via `metadata.actor`) and fan out to all its Slack/Telegram bindings.
5. **Send**: call `send_message` for each target. On exception the notification
   is marked `failed` and the error is written to the observability log.
6. **Mark**: on success → `delivered`; no targets → `skipped`.

### 4.2 Claim Timeout and Retry

If a worker crashes between claiming and marking, the notification stays in
`delivering` state. The next `deliver_pending` call re-claims any row where
`delivered_at < now - 600s`. This guarantees **at-least-once** delivery (the
deduplication guard in step 3 prevents actual duplicate messages).

To tune the timeout, subclass `NotifierService` and override
`DELIVERY_CLAIM_TIMEOUT_SECONDS`.

### 4.3 Batching

`deliver_pending_notifications(limit=N)` caps the batch to `N` notifications
(maximum 500, default 50). Call it on a timer (e.g. every 30 s) or after
`record_notification` for near-real-time delivery.

```bash
# Deliver up to 10 pending notifications now
curl -X POST /notifier/deliver -d '{"limit": 10}'
```

### 4.4 Deduplication

Before sending, the service runs:

```sql
SELECT id FROM messages
WHERE json_extract(payload, '$.notification.id') = ?
```

If a message already exists for this notification ID, the existing message IDs
are returned and no new `send_message` call is made. This is safe to call
repeatedly without risk of double-delivery.

---

## 5. Debugging Delivery Failures

### 5.1 Webhook Validation

If a notification ends up `failed`, check the observability log first:

```bash
# List recent notifier events
mac observability list --name notifier.delivery_failed --limit 20
```

The `detail` field includes `notification_id` and `error`. Common Slack errors:

| Error | Cause | Fix |
|-------|-------|-----|
| `channel_not_found` | Webhook URL is stale or bot was removed | Re-install the Slack app and update the platform binding |
| `not_authed` | Invalid bot token | Rotate the bot token in the secret store |
| `ratelimited` | Too many requests | Reduce delivery frequency; see rate limits below |

For Telegram:

| Error | Cause | Fix |
|-------|-------|-----|
| `Unauthorized` | Bot token revoked | Regenerate via BotFather |
| `Bad Request: chat not found` | Chat ID wrong or bot not in group | Verify chat ID; re-add bot to group |

### 5.2 Rate Limits

Slack: 1 message per second per channel (Tier 3 methods). For bursts, the
Hermes gateway handles retries with exponential backoff. MAC does not
currently implement per-platform rate-limit tracking; rely on the gateway.

Telegram: 30 messages per second globally, 20 per chat per minute. The
Hermes Telegram gateway applies backoff on `RetryAfter` responses.

### 5.3 Retry Exhaustion

MAC does not implement its own retry counter for individual notifications.
A `failed` notification stays `failed`. To re-queue:

```bash
# Reset a single notification to pending (admin operation)
sqlite3 $MAC_DB_PATH "UPDATE operator_notifications SET status='pending', delivered_at=NULL WHERE id='note_xxx'"

# Or via API (if the endpoint is wired):
curl -X POST /notifications/note_xxx/delivered -d '{"status": "pending"}'
```

For systematic retry, consider:

1. Watching `notifier.delivery_failed` observability events via a cron job.
2. Re-creating the notification with `record_notification` and a fresh ID.

### 5.4 Observability Log

All delivery outcomes write to the observability log:

| Event Name | Level | When |
|------------|-------|------|
| `notifier.delivered` | info | Successful delivery |
| `notifier.delivery_failed` | warning | Exception during send |

Query:

```python
events = cp.list_observability(limit=100)
notifier_events = [e for e in events if e.source == "notifier"]
```

---

## 6. Secret Redaction

The notification payload sent through `send_message` passes through
`_message_safe_value`, which renames any key whose lowercase name is in the
`FORBIDDEN_MESSAGE_KEYS` set:

```
argv, cmd, code, command, exec, executable, powershell, script, shell
```

If a notification's `metadata` or `body` contains one of these keys, it is
renamed to `<key>_text` (with collision avoidance) before the message is
enqueued. This prevents command-injection patterns from being accidentally
forwarded to agents that might act on `payload.script` or `payload.command`.

**Operator action**: avoid embedding executable content in notification bodies.
If you must pass a command string for display, use a key like
`command_display` or `run_info` that is not in the forbidden set.

---

## 7. API Quick Reference

| Method | Path | Description |
|--------|------|-------------|
| POST | `/notifier/channels` | Create or update a notifier channel |
| GET | `/notifier/channels` | List channels (supports `?enabled=true&channel_type=slack`) |
| GET | `/notifier/channels/{id_or_name}` | Get a single channel |
| DELETE | `/notifier/channels/{id_or_name}` | Delete a channel |
| POST | `/notifier/deliver` | Run delivery loop (`{"limit": N, "notification_id": "..."}`) |
| GET | `/notifications` | List operator notifications |
| POST | `/notifications/{id}/delivered` | Mark notification delivered/skipped/failed |

---

*Generated by MAC fleet worker — task_d883d857a6cc408587b8796871154cf0*
