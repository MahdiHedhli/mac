"""Read-only retention inventory: row counts, byte estimates, and age metrics.

Architecture note (2026-06-27): The final retention/compliance policy has not
been decided.  This module provides ONLY the non-destructive read-only layer
required before any policy is defined:

- Row counts, byte estimates, oldest/newest age, and projected growth rate
  by record class.

No deletion, pruning, dry-run-deletion, policy configuration, or schedule
machinery is present in this module.  Any future pruning implementation must
be linked to an accepted retention-policy ADR and requires legal holds,
reference closure, archive/export hooks, exact dry-run row IDs, transaction-
safe revalidation, and PostgreSQL integration proof before it can be merged.

Record classes tracked by this service:
  - observability_events
  - action_events
  - evidence_artifacts
  - operator_notifications
  - command_audit

SQLite and Postgres differences are handled by the shared Store protocol.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from mac.models import (
    JsonDict,
    ValidationError,
    utcnow,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Supported record classes and their primary-key / timestamp columns.
RECORD_CLASS_CONFIG: Dict[str, Dict[str, str]] = {
    "observability_events": {
        "table": "observability_events",
        "pk": "id",
        "ts": "created_at",
        "size_col": "detail",  # JSON blob; used for byte estimate
    },
    "action_events": {
        "table": "action_events",
        "pk": "event_id",
        "ts": "timestamp",
        "size_col": "attributes",
    },
    "evidence_artifacts": {
        "table": "evidence_artifacts",
        "pk": "id",
        "ts": "created_at",
        "size_col": "content_base64",
    },
    "operator_notifications": {
        "table": "operator_notifications",
        "pk": "id",
        "ts": "created_at",
        "size_col": "body",
    },
    "command_audit": {
        "table": "command_audit",
        "pk": "id",
        "ts": "created_at",
        "size_col": "metadata",
    },
}


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


class RecordClassStats:
    """Row-count, byte-estimate, age, and growth-rate stats for one record class."""

    def __init__(
        self,
        record_class: str,
        *,
        row_count: int,
        estimated_bytes: int,
        oldest_ts: Optional[str],
        newest_ts: Optional[str],
        rows_last_hour: int = 0,
        rows_last_day: int = 0,
        projected_daily_rows: float = 0.0,
    ) -> None:
        self.record_class = record_class
        self.row_count = row_count
        self.estimated_bytes = estimated_bytes
        self.oldest_ts = oldest_ts
        self.newest_ts = newest_ts
        self.rows_last_hour = rows_last_hour
        self.rows_last_day = rows_last_day
        self.projected_daily_rows = projected_daily_rows

    def to_dict(self) -> JsonDict:
        return {
            "record_class": self.record_class,
            "row_count": self.row_count,
            "estimated_bytes": self.estimated_bytes,
            "estimated_mb": round(self.estimated_bytes / (1024 * 1024), 3),
            "oldest_ts": self.oldest_ts,
            "newest_ts": self.newest_ts,
            "rows_last_hour": self.rows_last_hour,
            "rows_last_day": self.rows_last_day,
            "projected_daily_rows": self.projected_daily_rows,
        }


# ---------------------------------------------------------------------------
# RetentionService — read-only inventory only
# ---------------------------------------------------------------------------


class RetentionService:
    """Read-only retention inventory service.

    Provides row counts, byte estimates, age, and growth-rate metrics for
    each tracked record class.  No deletion, policy configuration, pruning,
    dry-run, or scheduling is present or reachable from this class.

    Caller responsibilities:
        - ``store`` must implement the mac.store.Store protocol.
    """

    def __init__(self, store: Any) -> None:
        self.store = store

    # ------------------------------------------------------------------
    # Metrics and operator views
    # ------------------------------------------------------------------

    def stats(self, record_class: Optional[str] = None) -> List[JsonDict]:
        """Return row-count, byte-estimate, age, and growth stats.

        When ``record_class`` is given, returns a single-item list for that
        class.  Otherwise returns one entry per class.
        """
        if record_class is not None and record_class not in RECORD_CLASS_CONFIG:
            raise ValidationError(
                "unknown retention record_class: %s" % record_class
            )
        classes = [record_class] if record_class else sorted(RECORD_CLASS_CONFIG)
        return [self._class_stats(rc).to_dict() for rc in classes]

    def _class_stats(self, record_class: str) -> RecordClassStats:
        cfg = RECORD_CLASS_CONFIG[record_class]
        table = cfg["table"]
        ts_col = cfg["ts"]
        size_col = cfg["size_col"]

        # Total rows + byte estimate + oldest/newest
        row = self.store.query_one(
            "SELECT COUNT(*) AS cnt,"
            " SUM(LENGTH(COALESCE(%s, ''))) AS total_bytes,"
            " MIN(%s) AS oldest_ts,"
            " MAX(%s) AS newest_ts"
            " FROM %s" % (size_col, ts_col, ts_col, table)
        )
        row_count = int(row["cnt"] or 0) if row else 0
        estimated_bytes = int(row["total_bytes"] or 0) if row else 0
        oldest_ts = (row["oldest_ts"] or None) if row else None
        newest_ts = (row["newest_ts"] or None) if row else None

        # Recent growth: rows inserted in last 1 hour and last 24 hours
        now = utcnow()
        from datetime import datetime, timedelta, timezone as _tz
        try:
            dt_now = datetime.fromisoformat(now)
        except Exception:
            dt_now = datetime.now(_tz.utc)
        hour_ago = (dt_now - timedelta(hours=1)).isoformat(timespec="microseconds")
        day_ago = (dt_now - timedelta(hours=24)).isoformat(timespec="microseconds")

        row_h = self.store.query_one(
            "SELECT COUNT(*) AS cnt FROM %s WHERE %s >= ?" % (table, ts_col),
            (hour_ago,),
        )
        rows_last_hour = int(row_h["cnt"] or 0) if row_h else 0

        row_d = self.store.query_one(
            "SELECT COUNT(*) AS cnt FROM %s WHERE %s >= ?" % (table, ts_col),
            (day_ago,),
        )
        rows_last_day = int(row_d["cnt"] or 0) if row_d else 0

        # Projected daily rows: extrapolate from the hourly rate.
        projected_daily = float(rows_last_hour) * 24.0

        return RecordClassStats(
            record_class,
            row_count=row_count,
            estimated_bytes=estimated_bytes,
            oldest_ts=oldest_ts,
            newest_ts=newest_ts,
            rows_last_hour=rows_last_hour,
            rows_last_day=rows_last_day,
            projected_daily_rows=projected_daily,
        )
