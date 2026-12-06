"""Persistent assignment history and field-level change tracking (SQLite & PostgreSQL)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from canvas_tracker.reconciler import UnifiedAssignment

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

logger = logging.getLogger(__name__)

# Substantive fields monitored for change records (intentionally excludes daily-drifting risk_score)
TRACKED_FIELDS: tuple[str, ...] = (
    "course",
    "name",
    "start_date",
    "due_date",
    "status",
    "source",
    "points_possible",
    "grade_weight_pct",
    "assignment_group_name",
    "canvas_score",
    "canvas_grade",
    "excused",
    "is_late",
    "seconds_late",
    "points_deducted",
    "submitted_at",
    "lock_at",
    "aspen_score",
    "aspen_status",
    "is_discrepancy",
)


# ==============================================================================
# Pydantic Models for Change Events & Sync Diffs
# ==============================================================================


class AssignmentChangeRecord(BaseModel):
    """Single lifecycle or field-level mutation detected during a sync run."""

    run_id: str
    student_id: str
    uid: str
    course: str
    assignment_name: str
    event_type: Literal["CREATED", "UPDATED"]
    field_name: str  # "*" for CREATED, or exact attribute name for UPDATED
    old_value: str | None = None
    new_value: str | None = None
    detected_at: str  # ISO-8601 UTC

    def to_sheet_row(self) -> list[Any]:
        return [
            self.detected_at,
            self.event_type,
            self.course,
            self.assignment_name,
            self.field_name,
            self.old_value or "",
            self.new_value or "",
            self.uid,
        ]


class SyncDiffResult(BaseModel):
    """Enriched assignments plus changes-only breakdown for a sync run."""

    run_id: str
    student_id: str
    synced_at: str
    enriched_assignments: list[UnifiedAssignment] = Field(default_factory=list)
    new_assignments: list[UnifiedAssignment] = Field(default_factory=list)
    changed_assignments: list[UnifiedAssignment] = Field(default_factory=list)
    unchanged_count: int = 0
    change_events: list[AssignmentChangeRecord] = Field(default_factory=list)

    @property
    def delta_assignments(self) -> list[UnifiedAssignment]:
        """Return only newly detected or modified assignments (for changes-only mode)."""
        return [*self.new_assignments, *self.changed_assignments]


# ==============================================================================
# Serialization Helpers
# ==============================================================================


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stringify_value(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float):
        return f"{val:g}"
    return str(val)


def _extract_tracked_fields(item: UnifiedAssignment) -> dict[str, Any]:
    return {field: getattr(item, field, None) for field in TRACKED_FIELDS}


def _normalize_postgres_dsn(database_url: str) -> str:
    """Convert SQLAlchemy-style postgresql+psycopg:// URL to standard libpq postgresql:// DSN."""
    if database_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + database_url[len("postgresql+psycopg://") :]
    if database_url.startswith("postgres+psycopg://"):
        return "postgresql://" + database_url[len("postgres+psycopg://") :]
    return database_url


# ==============================================================================
# Dual-Backend Store (SQLite default, PostgreSQL via psycopg)
# ==============================================================================


class AssignmentHistoryStore:
    """
    Tracks when every assignment is first detected (`first_seen_at`), when any tracked
    field mutates (`last_changed_at`), and persists a field-level audit log of changes.

    Supports both:
    - SQLite (default, zero-config at `<state_dir>/canvas_tracker.db`)
    - PostgreSQL (`POSTGRES_ENABLED=true` + `DATABASE_URL=postgresql://...`)
    """

    def __init__(
        self,
        sqlite_path: Path | None = None,
        postgres_url: str | None = None,
    ) -> None:
        self.postgres_url = _normalize_postgres_dsn(postgres_url) if postgres_url else None
        self.sqlite_path = sqlite_path or Path("data/canvas_tracker.db")
        self.backend: Literal["postgres", "sqlite"] = "sqlite"

        if self.postgres_url:
            if psycopg is None:
                logger.warning(
                    "POSTGRES_ENABLED is set, but 'psycopg' is not installed "
                    "(install with `uv sync --extra postgres`). Falling back to SQLite at %s.",
                    self.sqlite_path,
                )
                self.postgres_url = None
            else:
                self.backend = "postgres"

        self._ensure_schema()

    @classmethod
    def from_env(cls, state_dir: Path) -> "AssignmentHistoryStore":
        """Build store from environment variables (POSTGRES_ENABLED / DATABASE_URL) or local SQLite."""
        pg_enabled = os.getenv("POSTGRES_ENABLED", "false").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        db_url = os.getenv("DATABASE_URL", "").strip()
        sqlite_file = Path(os.getenv("HISTORY_SQLITE_PATH", str(state_dir / "canvas_tracker.db")))
        if pg_enabled and db_url:
            return cls(sqlite_path=sqlite_file, postgres_url=db_url)
        return cls(sqlite_path=sqlite_file, postgres_url=None)

    def _connect(self) -> Any:
        if self.backend == "postgres" and self.postgres_url and psycopg is not None:
            return psycopg.connect(self.postgres_url)
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self.sqlite_path))

    def _ph(self, count: int) -> str:
        token = "%s" if self.backend == "postgres" else "?"
        return ", ".join([token] * count)

    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.backend == "postgres" else query

    def _ensure_schema(self) -> None:
        id_col = (
            "BIGSERIAL PRIMARY KEY"
            if self.backend == "postgres"
            else "INTEGER PRIMARY KEY AUTOINCREMENT"
        )
        stmts = [
            """
            CREATE TABLE IF NOT EXISTS sync_runs (
                run_id TEXT PRIMARY KEY,
                student_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                total_count INTEGER NOT NULL,
                new_count INTEGER NOT NULL,
                changed_count INTEGER NOT NULL,
                unchanged_count INTEGER NOT NULL,
                change_events_count INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS assignment_snapshots (
                student_id TEXT NOT NULL,
                uid TEXT NOT NULL,
                course TEXT NOT NULL,
                name TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                last_changed_at TEXT,
                change_count INTEGER NOT NULL DEFAULT 0,
                tracked_fields_json TEXT NOT NULL,
                full_record_json TEXT NOT NULL,
                PRIMARY KEY (student_id, uid)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS assignment_changes (
                id {id_col},
                run_id TEXT NOT NULL,
                student_id TEXT NOT NULL,
                uid TEXT NOT NULL,
                course TEXT NOT NULL,
                assignment_name TEXT NOT NULL,
                event_type TEXT NOT NULL,
                field_name TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                detected_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_changes_student_time
            ON assignment_changes (student_id, detected_at DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_changes_student_uid
            ON assignment_changes (student_id, uid)
            """,
        ]

        conn = self._connect()
        try:
            cur = conn.cursor()
            for stmt in stmts:
                cur.execute(stmt)
            conn.commit()
        finally:
            conn.close()

    def record_sync(
        self,
        student_id: str,
        assignments: list[UnifiedAssignment],
        synced_at: str | None = None,
    ) -> SyncDiffResult:
        """
        Compare current assignments against stored snapshots, persist timestamps and
        field-level change records, and return enriched assignments + changes-only delta.
        """
        now_iso = synced_at or _utc_now_iso()
        run_id = f"{now_iso}_{uuid.uuid4().hex[:8]}"

        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    "SELECT uid, first_seen_at, last_changed_at, change_count, tracked_fields_json "
                    "FROM assignment_snapshots WHERE student_id = ?"
                ),
                (student_id,),
            )
            existing: dict[str, dict[str, Any]] = {}
            for row in cur.fetchall():
                uid, first_seen, last_changed, change_count, tracked_json = row
                try:
                    tracked = json.loads(tracked_json) if tracked_json else {}
                except json.JSONDecodeError:
                    tracked = {}
                existing[uid] = {
                    "first_seen_at": first_seen,
                    "last_changed_at": last_changed,
                    "change_count": int(change_count or 0),
                    "tracked": tracked,
                }

            enriched: list[UnifiedAssignment] = []
            new_assignments: list[UnifiedAssignment] = []
            changed_assignments: list[UnifiedAssignment] = []
            change_events: list[AssignmentChangeRecord] = []
            unchanged_count = 0

            for item in assignments:
                cur_tracked = _extract_tracked_fields(item)
                prev = existing.get(item.uid)
                migrated_from_uid: str | None = None

                # Preserve first_seen_at when a Canvas-only record transitions to 'both_<id>'
                if prev is None and item.uid.startswith("both_"):
                    legacy_canvas_uid = f"canvas_{item.uid[len('both_'):]}"
                    if legacy_canvas_uid in existing:
                        prev = existing[legacy_canvas_uid]
                        migrated_from_uid = legacy_canvas_uid

                if prev is None:
                    first_seen_at = now_iso
                    last_changed_at = None
                    change_count = 0

                    enriched_item = item.model_copy(
                        update={
                            "first_seen_at": first_seen_at,
                            "last_seen_at": now_iso,
                            "last_changed_at": last_changed_at,
                            "change_count": change_count,
                        }
                    )
                    enriched.append(enriched_item)
                    new_assignments.append(enriched_item)
                    change_events.append(
                        AssignmentChangeRecord(
                            run_id=run_id,
                            student_id=student_id,
                            uid=item.uid,
                            course=item.course,
                            assignment_name=item.name,
                            event_type="CREATED",
                            field_name="*",
                            old_value=None,
                            new_value=f"{item.status} (due {item.due_date})",
                            detected_at=now_iso,
                        )
                    )
                else:
                    first_seen_at = prev["first_seen_at"]
                    prev_tracked = prev["tracked"]
                    item_events: list[AssignmentChangeRecord] = []

                    for field in TRACKED_FIELDS:
                        old_str = _stringify_value(prev_tracked.get(field))
                        new_str = _stringify_value(cur_tracked.get(field))
                        if old_str != new_str:
                            item_events.append(
                                AssignmentChangeRecord(
                                    run_id=run_id,
                                    student_id=student_id,
                                    uid=item.uid,
                                    course=item.course,
                                    assignment_name=item.name,
                                    event_type="UPDATED",
                                    field_name=field,
                                    old_value=old_str,
                                    new_value=new_str,
                                    detected_at=now_iso,
                                )
                            )

                    if item_events:
                        last_changed_at = now_iso
                        change_count = prev["change_count"] + len(item_events)
                        change_events.extend(item_events)
                    else:
                        last_changed_at = prev["last_changed_at"]
                        change_count = prev["change_count"]
                        unchanged_count += 1

                    enriched_item = item.model_copy(
                        update={
                            "first_seen_at": first_seen_at,
                            "last_seen_at": now_iso,
                            "last_changed_at": last_changed_at,
                            "change_count": change_count,
                        }
                    )
                    enriched.append(enriched_item)
                    if item_events:
                        changed_assignments.append(enriched_item)

                # Upsert snapshot (and remove migrated legacy canvas_ row if promoted to both_)
                if migrated_from_uid:
                    cur.execute(
                        self._sql(
                            "DELETE FROM assignment_snapshots WHERE student_id = ? AND uid = ?"
                        ),
                        (student_id, migrated_from_uid),
                    )
                    existing.pop(migrated_from_uid, None)

                upsert_sql = self._sql(
                    f"""
                    INSERT INTO assignment_snapshots (
                        student_id, uid, course, name,
                        first_seen_at, last_seen_at, last_changed_at, change_count,
                        tracked_fields_json, full_record_json
                    ) VALUES ({self._ph(10)})
                    ON CONFLICT (student_id, uid) DO UPDATE SET
                        course = excluded.course,
                        name = excluded.name,
                        last_seen_at = excluded.last_seen_at,
                        last_changed_at = excluded.last_changed_at,
                        change_count = excluded.change_count,
                        tracked_fields_json = excluded.tracked_fields_json,
                        full_record_json = excluded.full_record_json
                    """
                )
                cur.execute(
                    upsert_sql,
                    (
                        student_id,
                        enriched_item.uid,
                        enriched_item.course,
                        enriched_item.name,
                        enriched_item.first_seen_at,
                        enriched_item.last_seen_at,
                        enriched_item.last_changed_at,
                        enriched_item.change_count,
                        json.dumps(cur_tracked, ensure_ascii=False),
                        json.dumps(enriched_item.model_dump(), ensure_ascii=False),
                    ),
                )

            # Persist field-level change audit records
            if change_events:
                insert_change_sql = self._sql(
                    f"""
                    INSERT INTO assignment_changes (
                        run_id, student_id, uid, course, assignment_name,
                        event_type, field_name, old_value, new_value, detected_at
                    ) VALUES ({self._ph(10)})
                    """
                )
                for ev in change_events:
                    cur.execute(
                        insert_change_sql,
                        (
                            ev.run_id,
                            ev.student_id,
                            ev.uid,
                            ev.course,
                            ev.assignment_name,
                            ev.event_type,
                            ev.field_name,
                            ev.old_value,
                            ev.new_value,
                            ev.detected_at,
                        ),
                    )

            # Record sync run summary
            cur.execute(
                self._sql(
                    f"""
                    INSERT INTO sync_runs (
                        run_id, student_id, started_at, total_count,
                        new_count, changed_count, unchanged_count, change_events_count
                    ) VALUES ({self._ph(8)})
                    """
                ),
                (
                    run_id,
                    student_id,
                    now_iso,
                    len(enriched),
                    len(new_assignments),
                    len(changed_assignments),
                    unchanged_count,
                    len(change_events),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        logger.info(
            "History store (%s) recorded sync for '%s': total=%d, new=%d, changed=%d, unchanged=%d, events=%d",
            self.backend,
            student_id,
            len(enriched),
            len(new_assignments),
            len(changed_assignments),
            unchanged_count,
            len(change_events),
        )

        return SyncDiffResult(
            run_id=run_id,
            student_id=student_id,
            synced_at=now_iso,
            enriched_assignments=enriched,
            new_assignments=new_assignments,
            changed_assignments=changed_assignments,
            unchanged_count=unchanged_count,
            change_events=change_events,
        )

    def get_recent_changes(
        self,
        student_id: str,
        limit: int = 200,
    ) -> list[AssignmentChangeRecord]:
        """Fetch most recent assignment change events for a student."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    "SELECT run_id, student_id, uid, course, assignment_name, "
                    "event_type, field_name, old_value, new_value, detected_at "
                    "FROM assignment_changes "
                    "WHERE student_id = ? "
                    "ORDER BY detected_at DESC, id DESC "
                    "LIMIT ?"
                ),
                (student_id, limit),
            )
            return [
                AssignmentChangeRecord(
                    run_id=r[0],
                    student_id=r[1],
                    uid=r[2],
                    course=r[3],
                    assignment_name=r[4],
                    event_type=r[5],
                    field_name=r[6],
                    old_value=r[7],
                    new_value=r[8],
                    detected_at=r[9],
                )
                for r in cur.fetchall()
            ]
        finally:
            conn.close()
