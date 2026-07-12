# deploy/fleet-scripts

Scripts and reference material for deploying and maintaining a mac fleet. This
directory documents the shell scripts in `deploy/` and the fleet configuration
conventions used by `deploy-mac-fleet.sh`.

## Layout

```
deploy/
├── deploy-mac-fleet.sh          # primary fleet deploy script
├── install-agent-journal-service.sh
├── install-firecrawl-gateway.sh
├── install-fleet-context-service.sh
├── install-headscale.sh
├── install-nap-tick-service.sh
├── install-observability-prune.sh
├── install-qdrant-service.sh
├── install-tailscale.sh
├── install-webdav-server.sh
├── fleet/                       # fleet configuration samples
│   ├── config.yaml              # generic schema/defaults sample (sample: true)
│   └── samples/                 # per-CSP fleet-setup samples
│       └── gke.fleet.yaml
└── fleet-scripts/
    ├── README.md                # this file
    └── rocky.json               # Rocky Linux per-node deploy manifest fragment sample
```

## deploy-mac-fleet.sh

Primary fleet deploy and provisioning script. Deploys mac to one or more agents
declared in `~/.mac/fleets.yaml` (or `MAC_DEPLOY_FLEETS_CONFIG`).

```
Usage:
  deploy/deploy-mac-fleet.sh --hub <hub-node> [--ssh-port <port>] [agent ...]
  deploy/deploy-mac-fleet.sh --new-hub <hub-node> --target user@host[:port] \
      [--fleet-name <name>] [--control-port <port>] \
      [--hub-url <url>] [--home-channel <channel>] \
      [--hub-model <model>] [--supervisor <kind>] \
      [--network-provider tailscale|headscale|none]
```

**What it deploys to each host:**

- `~/.mac/src/mac` from the local repository (vendored Hermes runtime at
  `src/mac/_hermes` — pinned and patched; no separate upstream clone)
- `~/.mac/venv` with mac + the hermes-gateway extra installed
- Preinstalled, configured Hermes messaging dependencies
- Enforced Hermes secret redaction
- A host-local mac service, with the configured hub exposed
- A mac-agent service that registers against the configured hub
- Rollback script and structured deploy manifests under `~/.mac/logs`
- One-time ACC SQLite dry-run and import reports under `~/.mac/logs`

**Deploy manifests:**

The script writes pre- and post-deploy JSON manifests to
`~/.mac/logs/deploy-manifest-<timestamp>-{pre,post}.json` and keeps a
`deploy-manifest-latest.json` symlink. These record the complete deployment
state for a node: git revision, Python interpreter, agent identity, service
status, paths, and backup locations. See `rocky.json` in this directory for a
sample fragment.

**Fleet topology:**

Real fleet topology lives **outside Git** in `~/.mac/fleets.yaml` (operator
machine) or `~/.mac/specs/<fleet>.fleet.yaml`. The checked-in
`deploy/fleet/config.yaml` and the samples under `deploy/fleet/samples/` are
generic, de-personalized schema/defaults samples only (`sample: true`). The
deploy script refuses to deploy a config marked `sample: true`.

## install-*.sh scripts

Standalone scripts called by `deploy-mac-fleet.sh` or run directly on a host.
Each script is idempotent and safe to re-run.

| Script | Purpose |
|--------|---------|
| `install-agent-journal-service.sh` | Installs a systemd timer that runs `mac journal snapshot` daily, capturing the agent's soul + memory state into `~/.mac/journal/<date>/`. |
| `install-firecrawl-gateway.sh` | Installs/starts the hub web-search gateway (a lightweight Firecrawl v2-compatible service). Worker agents point `FIRECRAWL_API_URL` at the hub. |
| `install-fleet-context-service.sh` | Installs a systemd timer (every 3 minutes) that runs `mac fleet refresh-context`, keeping each agent passively aware of what other fleet members are doing. |
| `install-headscale.sh` | Installs the Headscale self-hosted Tailscale control plane on the hub. Used only when a fleet selects `network.provider: headscale`. |
| `install-nap-tick-service.sh` | Installs a systemd timer (every 15 minutes) that runs `mac nap due` and `mac nap cycle` to trigger autonomous memory consolidation. |
| `install-observability-prune.sh` | Installs a systemd timer that prunes the `observability_events` table daily, preventing unbounded growth of `mac.db`. |
| `install-qdrant-service.sh` | Installs/starts Qdrant for the mac hub memory layer (shared level-2 memory for Hermes recall and semantic history). |
| `install-tailscale.sh` | Installs Tailscale and joins the fleet mesh network. Supports Tailscale cloud (requires `TAILSCALE_AUTH_KEY`) and Headscale control plane modes. |
| `install-webdav-server.sh` | Installs/starts the hub public artifact WebDAV server. Agents publish files into `MAC_PUBLISH_DIR` on the hub; the server exposes them via static HTTP GET/HEAD. |

## Fleet configuration conventions

- **Real fleet topology stays outside Git.** Only generic, de-personalized,
  per-CSP samples are committed. Personal agent names, hostnames, IPs, tokens,
  and model selections belong in `~/.mac/specs/<fleet>.fleet.yaml` (and the
  derived `~/.mac/fleets.yaml`), never in this repository.

- **`sample: true` guard.** Every checked-in fleet config must carry
  `sample: true`. The deploy script enforces this and refuses to deploy a
  sample config. The `doctor_checks` suite asserts `fleet.not_sample` for a
  real deploy.

- **Network providers.** Three providers are supported: `tailscale` (Tailscale
  cloud), `headscale` (self-hosted control plane), and `none` (in-cluster DNS
  via reverse tunnels, typical for Kubernetes pods).

- **Supervisor.** `systemd` for Linux hosts, `supervisord` for Kubernetes pods
  (no init system), `launchd` for macOS.

- **Post-deploy manifests.** After each deploy the script writes a structured
  JSON manifest capturing the full deployment state. `rocky.json` in this
  directory is a sample fragment showing the manifest schema for a Rocky Linux
  host.

## See also

- `deploy/fleet/samples/README.md` — per-CSP fleet sample conventions
- `deploy/fleet/config.yaml` — generic fleet config schema/defaults sample
- `deploy/k8s/README.md` — Kubernetes-native deployment guide
- `docs/fleet-registry-schema.md` — fleet registry (`~/.mac/fleets.yaml`) schema
