# deploy/fleet-scripts

Per-host fleet-script audit findings, recorded as JSON manifest fragments.

## Directory layout

```
deploy/fleet-scripts/
├── README.md                        # this file
└── manifest-fragments/
    └── <hostname>.json              # one fragment per audited host
```

Each fragment records what was found in the host's `~/.hermes` tree (scripts,
cron jobs, old feature-branch checkouts) at the time of audit.

## Manifest fragment schema

| Field | Type | Description |
|-------|------|-------------|
| `host` | string | Short hostname of the audited fleet node |
| `audit_date` | string (ISO 8601 date) | Date the live audit was performed |
| `scripts` | object | Inventory of script assets found in `~/.hermes/scripts/`; `"status"` is `"pending"` if the live audit has not yet been completed on that host |
| `cron` | object | State of `~/.hermes/cron/jobs.json`; `"status"` is `"pending"` if the live audit has not yet been completed |
| `feature_branch` | object | Any old feature-branch checkout detected in the hermes tree; `"superseded_by"` names the upstream version that replaced it |

### Example fragment

```json
{
  "host": "example-host",
  "audit_date": "2026-07-11",
  "scripts": {
    "status": "pending",
    "notes": "live audit not yet performed"
  },
  "cron": {
    "status": "pending",
    "notes": "live audit not yet performed"
  },
  "feature_branch": {
    "detected": false,
    "superseded_by": null
  }
}
```

## Purpose

These fragments feed the parent task chain that audits `~/.hermes` across fleet
nodes.  When a live audit is completed on a host, update its fragment with the
real findings and change `"status"` from `"pending"` to `"complete"`.
