"""Persistent assignment history and field-level change tracking (SQLite & PostgreSQL)."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from canvas_tracker.aspen_scraper import AspenAssignmentRecord
from canvas_tracker.gmail_listener import ExtractedEmailAssignment, ProcessedTeacherEmail
from canvas_tracker.reconciler import CanvasAssignmentRecord, UnifiedAssignment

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


_SCHEMA_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class AssignmentHistoryStore:
    """
    Tracks when every assignment is first detected (`first_seen_at`), when any tracked
    field mutates (`last_changed_at`), persists raw Canvas & Aspen pulls, and writes
    a field-level audit log of changes.

    Supports both:
    - SQLite (default, zero-config at `<state_dir>/canvas_tracker.db`)
    - PostgreSQL (`POSTGRES_ENABLED=true` + `DATABASE_URL=postgresql://...`, schema `canvas_aspen`)
    """

    def __init__(
        self,
        sqlite_path: Path | None = None,
        postgres_url: str | None = None,
        schema: str = "canvas_aspen",
    ) -> None:
        if not _SCHEMA_NAME_RE.match(schema):
            raise ValueError(f"Invalid SQL schema name: {schema!r}")
        self.schema = schema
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
        pg_schema = os.getenv("POSTGRES_SCHEMA", "canvas_aspen").strip() or "canvas_aspen"
        sqlite_file = Path(os.getenv("HISTORY_SQLITE_PATH", str(state_dir / "canvas_tracker.db")))
        if pg_enabled and db_url:
            return cls(sqlite_path=sqlite_file, postgres_url=db_url, schema=pg_schema)
        return cls(sqlite_path=sqlite_file, postgres_url=None, schema=pg_schema)

    def _connect(self) -> Any:
        if self.backend == "postgres" and self.postgres_url and psycopg is not None:
            return psycopg.connect(self.postgres_url)
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self.sqlite_path))

    def _table(self, name: str) -> str:
        return f"{self.schema}.{name}" if self.backend == "postgres" else name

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
        t_runs = self._table("sync_runs")
        t_snapshots = self._table("assignment_snapshots")
        t_changes = self._table("assignment_changes")
        t_raw_canvas = self._table("raw_canvas_records")
        t_raw_aspen = self._table("raw_aspen_records")
        t_teacher_emails = self._table("teacher_emails")

        stmts: list[str] = []
        if self.backend == "postgres":
            stmts.append(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")

        stmts.extend(
            [
                f"""
                CREATE TABLE IF NOT EXISTS {t_runs} (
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
                f"""
                CREATE TABLE IF NOT EXISTS {t_raw_canvas} (
                    id {id_col},
                    run_id TEXT NOT NULL,
                    student_id TEXT NOT NULL,
                    canvas_id TEXT NOT NULL,
                    course_id INTEGER,
                    course_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    start_date TEXT,
                    due_date TEXT,
                    status TEXT NOT NULL,
                    points_possible REAL,
                    grade_weight_pct REAL,
                    assignment_group_name TEXT,
                    canvas_score REAL,
                    canvas_grade TEXT,
                    excused INTEGER NOT NULL DEFAULT 0,
                    is_late INTEGER NOT NULL DEFAULT 0,
                    seconds_late INTEGER,
                    points_deducted REAL,
                    submitted_at TEXT,
                    lock_at TEXT,
                    link TEXT,
                    captured_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """,
                f"""
                CREATE TABLE IF NOT EXISTS {t_raw_aspen} (
                    id {id_col},
                    run_id TEXT NOT NULL,
                    student_id TEXT NOT NULL,
                    aspen_course_code TEXT NOT NULL,
                    aspen_course_name TEXT NOT NULL,
                    canonical_course_name TEXT NOT NULL,
                    canvas_course_id INTEGER,
                    title TEXT NOT NULL,
                    category TEXT,
                    assigned_date TEXT,
                    due_date TEXT,
                    score_raw TEXT,
                    score_numeric REAL,
                    score_max REAL,
                    score_pct REAL,
                    status_flag TEXT NOT NULL,
                    is_missing_or_zero INTEGER NOT NULL DEFAULT 0,
                    captured_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """,
                f"""
                CREATE TABLE IF NOT EXISTS {t_snapshots} (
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
                CREATE TABLE IF NOT EXISTS {t_changes} (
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
                f"""
                CREATE INDEX IF NOT EXISTS idx_raw_canvas_student_time
                ON {t_raw_canvas} (student_id, captured_at DESC)
                """,
                f"""
                CREATE INDEX IF NOT EXISTS idx_raw_aspen_student_time
                ON {t_raw_aspen} (student_id, captured_at DESC)
                """,
                f"""
                CREATE INDEX IF NOT EXISTS idx_changes_student_time
                ON {t_changes} (student_id, detected_at DESC)
                """,
                f"""
                CREATE TABLE IF NOT EXISTS {t_teacher_emails} (
                    student_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    sender_name TEXT,
                    sender_email TEXT NOT NULL,
                    subject TEXT,
                    received_at TEXT NOT NULL,
                    course_name TEXT,
                    summary TEXT,
                    is_academic_relevant INTEGER NOT NULL DEFAULT 0,
                    extracted_count INTEGER NOT NULL DEFAULT 0,
                    extracted_json TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    PRIMARY KEY (student_id, message_id)
                )
                """,
                f"""
                CREATE INDEX IF NOT EXISTS idx_teacher_emails_student_time
                ON {t_teacher_emails} (student_id, received_at DESC)
                """,
                f"""
                CREATE INDEX IF NOT EXISTS idx_changes_student_uid
                ON {t_changes} (student_id, uid)
                """,
            ]
        )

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
        canvas_records: list[CanvasAssignmentRecord] | None = None,
        aspen_records: list[AspenAssignmentRecord] | None = None,
    ) -> SyncDiffResult:
        """
        Compare current assignments against stored snapshots, persist raw Canvas/Aspen
        pulls, timestamps, and field-level change records, and return enriched assignments
        + changes-only delta.
        """
        now_iso = synced_at or _utc_now_iso()
        run_id = f"{now_iso}_{uuid.uuid4().hex[:8]}"

        t_runs = self._table("sync_runs")
        t_snapshots = self._table("assignment_snapshots")
        t_changes = self._table("assignment_changes")
        t_raw_canvas = self._table("raw_canvas_records")
        t_raw_aspen = self._table("raw_aspen_records")
        t_teacher_emails = self._table("teacher_emails")

        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    f"SELECT uid, first_seen_at, last_changed_at, change_count, tracked_fields_json "
                    f"FROM {t_snapshots} WHERE student_id = ?"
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
                            f"DELETE FROM {t_snapshots} WHERE student_id = ? AND uid = ?"
                        ),
                        (student_id, migrated_from_uid),
                    )
                    existing.pop(migrated_from_uid, None)

                upsert_sql = self._sql(
                    f"""
                    INSERT INTO {t_snapshots} (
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

            # Persist raw Canvas & Aspen records for this run
            if canvas_records:
                insert_raw_canvas_sql = self._sql(
                    f"""
                    INSERT INTO {t_raw_canvas} (
                        run_id, student_id, canvas_id, course_id, course_name, title,
                        start_date, due_date, status, points_possible, grade_weight_pct,
                        assignment_group_name, canvas_score, canvas_grade, excused,
                        is_late, seconds_late, points_deducted, submitted_at, lock_at,
                        link, captured_at, payload_json
                    ) VALUES ({self._ph(23)})
                    """
                )
                for c_rec in canvas_records:
                    cur.execute(
                        insert_raw_canvas_sql,
                        (
                            run_id,
                            student_id,
                            str(c_rec.canvas_id),
                            c_rec.course_id,
                            c_rec.course_name,
                            c_rec.title,
                            c_rec.start_date,
                            c_rec.due_date,
                            c_rec.status,
                            c_rec.points_possible,
                            c_rec.grade_weight_pct,
                            c_rec.assignment_group_name,
                            c_rec.canvas_score,
                            c_rec.canvas_grade,
                            1 if c_rec.excused else 0,
                            1 if c_rec.is_late else 0,
                            c_rec.seconds_late,
                            c_rec.points_deducted,
                            c_rec.submitted_at,
                            c_rec.lock_at,
                            c_rec.link,
                            now_iso,
                            json.dumps(c_rec.model_dump(), ensure_ascii=False),
                        ),
                    )

            if aspen_records:
                insert_raw_aspen_sql = self._sql(
                    f"""
                    INSERT INTO {t_raw_aspen} (
                        run_id, student_id, aspen_course_code, aspen_course_name,
                        canonical_course_name, canvas_course_id, title, category,
                        assigned_date, due_date, score_raw, score_numeric, score_max,
                        score_pct, status_flag, is_missing_or_zero, captured_at,
                        payload_json
                    ) VALUES ({self._ph(18)})
                    """
                )
                for a_rec in aspen_records:
                    cur.execute(
                        insert_raw_aspen_sql,
                        (
                            run_id,
                            student_id,
                            a_rec.aspen_course_code,
                            a_rec.aspen_course_name,
                            a_rec.canonical_course_name,
                            a_rec.canvas_course_id,
                            a_rec.title,
                            a_rec.category,
                            a_rec.assigned_date,
                            a_rec.due_date,
                            a_rec.score_raw,
                            a_rec.score_numeric,
                            a_rec.score_max,
                            a_rec.score_pct,
                            a_rec.status_flag,
                            1 if a_rec.is_missing_or_zero else 0,
                            now_iso,
                            json.dumps(a_rec.model_dump(), ensure_ascii=False),
                        ),
                    )

            # Persist field-level change audit records
            if change_events:
                insert_change_sql = self._sql(
                    f"""
                    INSERT INTO {t_changes} (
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
                    INSERT INTO {t_runs} (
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
            "History store (%s, schema=%s) recorded sync for '%s': "
            "total=%d, new=%d, changed=%d, unchanged=%d, events=%d, raw_canvas=%d, raw_aspen=%d",
            self.backend,
            self.schema if self.backend == "postgres" else "main",
            student_id,
            len(enriched),
            len(new_assignments),
            len(changed_assignments),
            unchanged_count,
            len(change_events),
            len(canvas_records or []),
            len(aspen_records or []),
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
        t_changes = self._table("assignment_changes")
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    f"SELECT run_id, student_id, uid, course, assignment_name, "
                    f"event_type, field_name, old_value, new_value, detected_at "
                    f"FROM {t_changes} "
                    f"WHERE student_id = ? "
                    f"ORDER BY detected_at DESC, id DESC "
                    f"LIMIT ?"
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

    def get_seen_email_ids(self, student_id: str) -> set[str]:
        """Return all Gmail Message-IDs already processed for a student."""
        t_emails = self._table("teacher_emails")
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                self._sql(f"SELECT message_id FROM {t_emails} WHERE student_id = ?"),
                (student_id,),
            )
            return {str(row[0]) for row in cur.fetchall()}
        finally:
            conn.close()

    def record_teacher_emails(
        self,
        student_id: str,
        emails: list[ProcessedTeacherEmail],
    ) -> int:
        """Persist processed teacher emails into canvas_aspen.teacher_emails."""
        if not emails:
            return 0
        t_emails = self._table("teacher_emails")
        upsert_sql = self._sql(
            f"""
            INSERT INTO {t_emails} (
                student_id, message_id, sender_name, sender_email, subject,
                received_at, course_name, summary, is_academic_relevant,
                extracted_count, extracted_json, captured_at
            ) VALUES ({self._ph(12)})
            ON CONFLICT (student_id, message_id) DO UPDATE SET
                course_name = excluded.course_name,
                summary = excluded.summary,
                is_academic_relevant = excluded.is_academic_relevant,
                extracted_count = excluded.extracted_count,
                extracted_json = excluded.extracted_json,
                captured_at = excluded.captured_at
            """
        )
        conn = self._connect()
        try:
            cur = conn.cursor()
            for rec in emails:
                cur.execute(
                    upsert_sql,
                    (
                        student_id,
                        rec.message_id,
                        rec.sender_name,
                        rec.sender_email,
                        rec.subject,
                        rec.received_at,
                        rec.course_name,
                        rec.summary,
                        1 if rec.is_academic_relevant else 0,
                        len(rec.extracted_items),
                        json.dumps(
                            [i.model_dump() for i in rec.extracted_items],
                            ensure_ascii=False,
                        ),
                        rec.captured_at,
                    ),
                )
            conn.commit()
            return len(emails)
        finally:
            conn.close()

    def get_recent_teacher_emails(
        self,
        student_id: str,
        limit: int = 100,
        relevant_only: bool = True,
    ) -> list[ProcessedTeacherEmail]:
        """Fetch most recent processed teacher emails for a student."""
        t_emails = self._table("teacher_emails")
        where_clause = (
            "WHERE student_id = ? AND is_academic_relevant = 1"
            if relevant_only
            else "WHERE student_id = ?"
        )
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    f"SELECT message_id, student_id, sender_name, sender_email, subject, "
                    f"received_at, course_name, summary, is_academic_relevant, "
                    f"extracted_json, captured_at "
                    f"FROM {t_emails} {where_clause} "
                    f"ORDER BY received_at DESC LIMIT ?"
                ),
                (student_id, limit),
            )
            results: list[ProcessedTeacherEmail] = []
            for r in cur.fetchall():
                try:
                    raw_items = json.loads(r[9]) if r[9] else []
                except json.JSONDecodeError:
                    raw_items = []
                results.append(
                    ProcessedTeacherEmail(
                        message_id=r[0],
                        student_id=r[1],
                        sender_name=r[2] or "",
                        sender_email=r[3],
                        subject=r[4] or "",
                        received_at=r[5],
                        course_name=r[6],
                        summary=r[7] or "",
                        is_academic_relevant=bool(r[8]),
                        extracted_items=[
                            ExtractedEmailAssignment.model_validate(i) for i in raw_items
                        ],
                        captured_at=r[10],
                    )
                )
            return results
        finally:
            conn.close()
