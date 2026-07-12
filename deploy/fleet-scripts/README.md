# Fleet scripts

This directory documents the shell scripts in `deploy/` used to set up and
manage a mac fleet on Linux (systemd) or macOS (launchd) hosts.

Fleet topology — real agent names, host addresses, network provider secrets,
and hub coordinates — lives **outside this repository** in
`~/.mac/specs/<fleet>.fleet.yaml` and `~/.mac/fleets.yaml`.  The scripts here
are generic and work with any fleet configuration that supplies the appropriate
environment variables.

## deploy-mac-fleet.sh

The main fleet deploy orchestrator.  Reads the fleet registry
(`~/.mac/fleets.yaml`, or `MAC_DEPLOY_FLEETS_CONFIG`) and, for each targeted
agent, copies the mac source tree to the remote host, installs the Python
virtualenv, configures Hermes messaging, and installs or restarts the mac
service and agent service under the host's native supervisor (systemd or
launchd).  It also writes structured deploy manifests to `~/.mac/logs/` on
each remote host and verifies them before declaring success.

```
Usage:
  deploy/deploy-mac-fleet.sh --hub <hub-node> [--ssh-port <port>] [agent ...]
  deploy/deploy-mac-fleet.sh --new-hub <hub-node> --target user@host[:port] \
      [--fleet-name <name>] [--control-port <port>] [--hub-url <url>] \
      [--home-channel <channel>] [--hub-model <model>] \
      [--supervisor <kind>] \
      [--network-provider tailscale|headscale|none]
```

Key environment variables:

| Variable | Purpose |
|---|---|
| `MAC_DEPLOY_FLEETS_CONFIG` | Path to fleet registry YAML (default: `~/.mac/fleets.yaml`) |
| `MAC_DEPLOY_ENV_FILE` | Operator env file carrying tokens (default: `~/.mac/.env`) |
| `MAC_DEPLOY_GIT_BRANCH` | Git branch to deploy (default: `main`) |
| `MAC_DEPLOY_HUB_AGENT` | Hub agent name to select a specific fleet |
| `MAC_DEPLOY_SSH_PORT` | SSH port override |
| `MAC_DEPLOY_HUB_URL` | Override hub URL passed to agents |
| `MAC_WORKER_TOKEN` | Worker authentication token |

After a successful deploy each remote host has:

- `~/.mac/src/mac` — mac source tree (including the vendored Hermes runtime)
- `~/.mac/venv` — Python virtualenv with mac + hermes-gateway installed
- A running `mac` hub or agent service under the host's supervisor
- Rollback script and deploy manifests under `~/.mac/logs/`

## install-agent-journal-service.sh

Installs a systemd timer (`<fleet>-agent-journal.timer`) that runs
`mac journal snapshot` once a day to capture the agent's evolved personality
state (SOUL.md, USER.md, MEMORY.md, memories/, mood, and config) into
`~/.mac/journal/<date>/`.  This preserves personality across re-deploys and
host wipes.

An optional backup hook (`MAC_JOURNAL_BACKUP_HOOK` in
`/etc/mac/agent-journal.env`) can push snapshots to a cloud blob store after
each local snapshot.

## install-firecrawl-gateway.sh

Installs and starts the hub web-search gateway service
(`<fleet>-firecrawl-gateway.service`).  Hermes agents point
`FIRECRAWL_API_URL` at the hub so that only the hub carries the search stack;
worker nodes consume it remotely.  Supports both systemd (Linux) and launchd
(macOS).

## install-fleet-context-service.sh

Installs a systemd timer (`<fleet>-fleet-context.timer`) that runs
`mac fleet refresh-context` every three minutes, keeping each agent's
runtime-context markdown (the "Fleet — your teammates" block) up to date.
Without this service an operator must refresh the fleet view by hand.

## install-headscale.sh

Installs the headscale self-hosted Tailscale control plane on the hub node.
Used only when the fleet selects `network.provider: headscale`.  After
installation the hub's `mac.env` receives `HEADSCALE_URL`,
`HEADSCALE_FLEET_URL`, and `HEADSCALE_PREAUTHKEY`; workers read those values
during their own deploy.

## install-nap-tick-service.sh

Installs a systemd timer (`<fleet>-nap-tick.timer`) that fires every 15
minutes, calls `mac nap due` to find agents whose consolidation window has
opened, and then runs `mac nap cycle` for each.  This makes the nap
consolidator (mem-08) fully autonomous without operator intervention.

Semantic-embedding quality is configurable in `/etc/mac/nap-tick.env`:

```bash
MAC_MEMORY_EMBED_BACKEND=auto
MAC_MEMORY_EMBED_MODEL=<embedding-model-id>
MAC_QDRANT_URL=http://<hub-host>:<qdrant-port>
```

## install-observability-prune.sh

Installs a systemd timer (`<fleet>-observability-prune.timer`) that runs
`mac observability prune` once a day to bound the size of the
`observability_events` table in `mac.db`.  Without pruning, the table grows
unbounded on long-running deployments.

Configure retention in `/etc/mac/observability-prune.env`:

```bash
MAC_PRUNE_LOG_DAYS=7
MAC_PRUNE_KEEP_LAST=500000
```

## install-qdrant-service.sh

Installs and starts the Qdrant vector-database service on the hub
(`<fleet>-qdrant.service`).  Worker agents use the hub's Qdrant endpoint as
shared level-2 memory for Hermes recall and semantic task history.  The
service is bound to the hub's mesh IP (Tailscale or headscale) rather than
all interfaces.  Supports both systemd (Linux) and launchd (macOS).

## install-tailscale.sh

Installs Tailscale on a fleet node and joins it to the mesh network.
Supports two control-plane modes:

- **tailscale cloud** — the Tailscale SaaS (requires `TAILSCALE_AUTH_KEY`)
- **headscale** — self-hosted control plane (requires `HEADSCALE_URL` and
  `HEADSCALE_PREAUTHKEY`, written by `install-headscale.sh` on the hub)

## install-webdav-server.sh

Installs and starts the hub public-artifact WebDAV service
(`<fleet>-webdav.service`).  External traffic receives static HTTP GET/HEAD
reads only.  Agents publish artifacts by writing files to `MAC_PUBLISH_DIR`
on the hub and recording publish events through MAC/AgentBus.

## Fleet configuration conventions

Fleet topology is always **outside this repository**:

- `~/.mac/specs/<fleet>.fleet.yaml` — per-fleet spec with real agent names,
  host addresses, model, network provider, and secrets references.
- `~/.mac/fleets.yaml` — the generated fleet registry consumed by
  `deploy-mac-fleet.sh`.
- `~/.mac/.env` (mode 0600) — operator secrets (`MAC_WORKER_TOKEN`,
  `MAC_API_TOKEN`, Hermes gateway keys, …).

The scripts in this directory and in `deploy/` are intentionally free of
per-operator identity.  Generic, per-CSP fleet setup samples live in
`deploy/fleet/samples/`.  Use `scripts/setup-fleet.py --list-samples` to
discover available samples and `--init-from <csp>` to copy one to
`~/.mac/specs/`.
