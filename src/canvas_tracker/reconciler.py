from __future__ import annotations

import difflib
import logging
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

try:
    from rapidfuzz import fuzz
except ImportError:
    class _FuzzFallback:
        @staticmethod
        def token_sort_ratio(s1: str, s2: str) -> int:
            t1 = " ".join(sorted(str(s1).lower().split()))
            t2 = " ".join(sorted(str(s2).lower().split()))
            return int(difflib.SequenceMatcher(None, t1, t2).ratio() * 100)

    fuzz = _FuzzFallback()

from canvas_tracker.aspen_scraper import AspenAssignmentRecord

logger = logging.getLogger(__name__)


# ==============================================================================
# Pydantic Models for Unified & Reconciled Assignments
# ==============================================================================


class CanvasAssignmentRecord(BaseModel):
    """Normalized assignment record produced by normalizer.py from Canvas-Scraper."""

    canvas_id: str | int
    course_id: int | None = None
    course_name: str
    title: str
    start_date: str  # YYYY-MM-DD
    due_date: str  # YYYY-MM-DD
    status: str  # "Upcoming" | "Missing" | "Late" | "Submitted" | "Graded" | "Excused"
    points_possible: float | None = None
    grade_weight_pct: float | None = None
    assignment_group_name: str | None = None
    canvas_score: float | None = None
    canvas_grade: str | None = None
    excused: bool = False
    is_late: bool = False
    seconds_late: int | None = None
    points_deducted: float | None = None
    submitted_at: str | None = None
    lock_at: str | None = None
    link: str = ""


class ReconciliationConfig(BaseModel):
    """Thresholds loaded from global_defaults.reconciliation in students.yaml."""

    fuzzy_match_threshold: int = 80
    fuzzy_gray_zone_min: int = 60
    due_date_window_days: int = 3
    low_grade_alert_threshold: float = 60.0
    default_lead_days: int = 7


class GrayZoneCandidate(BaseModel):
    """Ambiguous Canvas-vs.-Aspen pair (60-79% similarity) queued for LLM review."""

    candidate_id: str
    course: str
    canvas_title: str
    canvas_due_date: str
    aspen_title: str
    aspen_due_date: str | None
    aspen_score: str
    fuzzy_score: float


class UnifiedAssignment(BaseModel):
    """Canonical record consumed by decision hooks, Google Sheets, and Home Assistant."""

    uid: str
    course: str
    name: str
    start_date: str  # YYYY-MM-DD
    due_date: str  # YYYY-MM-DD
    status: str
    source: Literal["canvas", "both", "aspen_only", "email"]
    link: str = ""
    points_possible: float | None = None
    grade_weight_pct: float | None = None
    assignment_group_name: str | None = None
    canvas_score: float | None = None
    canvas_grade: str | None = None
    excused: bool = False
    is_late: bool = False
    seconds_late: int | None = None
    points_deducted: float | None = None
    submitted_at: str | None = None
    lock_at: str | None = None
    aspen_score: str | None = None
    aspen_status: str | None = None
    match_confidence: float | None = None
    match_method: str | None = None  # "fuzzy" | "gemini" | "llm_gray_zone"
    match_reasoning: str | None = None
    is_discrepancy: bool = False
    inquiry_draft: str | None = None

    # Lifecycle & change-tracking metadata (populated by AssignmentHistoryStore)
    first_seen_at: str | None = None
    last_seen_at: str | None = None
    last_changed_at: str | None = None
    change_count: int = 0

    # Enriched by DecisionModelHook
    risk_score: float = 0.0
    urgency_tier: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"] = "MEDIUM"
    recommended_action: str = "MONITOR"
    rationale: str = ""

    def timeliness_label(self) -> str:
        """Human-readable Canvas submission timeliness string (e.g. 'On Time', 'Late (2d)')."""
        if self.is_late:
            if self.seconds_late and self.seconds_late > 0:
                if self.seconds_late >= 86400:
                    dur = f"{round(self.seconds_late / 86400, 1):g}d"
                elif self.seconds_late >= 3600:
                    dur = f"{round(self.seconds_late / 3600, 1):g}h"
                else:
                    dur = "<1h"
                label = f"Late ({dur})"
            else:
                label = "Late"
            if self.points_deducted and self.points_deducted > 0:
                label += f" [-{self.points_deducted:g} pts]"
            return label
        if self.submitted_at:
            return "On Time"
        return ""

    def to_sheet_row(self) -> list[Any]:
        """Return 18-column row for Google Sheets Raw_Data tab."""
        weight_or_pts = (
            f"{self.grade_weight_pct}%"
            if self.grade_weight_pct is not None
            else (str(self.points_possible) if self.points_possible is not None else "")
        )
        if self.canvas_score is not None and self.points_possible is not None:
            canvas_score_str = f"{self.canvas_score:g} / {self.points_possible:g}"
        elif self.canvas_score is not None:
            canvas_score_str = f"{self.canvas_score:g}"
        else:
            canvas_score_str = ""
        return [
            self.course,
            self.name,
            self.start_date,
            self.due_date,
            self.status,
            weight_or_pts,
            self.source,
            self.risk_score,
            self.urgency_tier,
            self.link,
            self.assignment_group_name or "",
            canvas_score_str,
            self.canvas_grade or "",
            self.submitted_at or "",
            self.lock_at or "",
            self.timeliness_label(),
            self.first_seen_at or "",
            self.last_changed_at or "",
        ]

    def to_discrepancy_row(self) -> list[Any]:
        """Return 7-column row for Google Sheets Discrepancies tab."""
        return [
            self.course,
            self.name,
            self.due_date,
            self.aspen_score or "",
            self.risk_score,
            self.recommended_action,
            self.inquiry_draft or "",
        ]

    def to_dashboard_item(self) -> dict[str, Any]:
        """Return dict matching DashboardAssignmentItem schema for Home Assistant."""
        return {
            "course": self.course,
            "name": self.name,
            "start": self.start_date,
            "end": self.due_date,
            "status": self.status,
            "source": self.source,
            "link": self.link,
            "risk_score": self.risk_score,
            "urgency_tier": self.urgency_tier,
            "recommended_action": self.recommended_action,
        }


class ReconciliationResult(BaseModel):
    """Container returned by AssignmentReconciler.reconcile()."""

    unified_assignments: list[UnifiedAssignment] = Field(default_factory=list)
    gray_zone_candidates: list[GrayZoneCandidate] = Field(default_factory=list)
    unmatched_canvas_map: dict[str, CanvasAssignmentRecord] = Field(default_factory=dict)
    unmatched_aspen_map: dict[str, AspenAssignmentRecord] = Field(default_factory=dict)


# ==============================================================================
# Fuzzy Matching & Reconciliation Engine
# ==============================================================================


def _parse_ymd(date_str: str | None) -> datetime | None:
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _within_date_window(
    canvas_due: str | None, aspen_due: str | None, window_days: int
) -> bool:
    """Return True if dates are within +/- window_days or if Aspen omitted a due date."""
    c_dt = _parse_ymd(canvas_due)
    a_dt = _parse_ymd(aspen_due)
    if c_dt is None or a_dt is None:
        return True
    return abs((c_dt - a_dt).days) <= window_days


def _normalize_course_name(name: str) -> str:
    """Strip SIS/Canvas term and schedule prefixes like '2026-2027.FY 1(Mon-Tue): ALGEBRA 1'."""
    cleaned = name.strip()
    if ":" in cleaned:
        prefix, suffix = cleaned.rsplit(":", 1)
        if suffix.strip() and (
            any(ch.isdigit() for ch in prefix) or "." in prefix or "(" in prefix
        ):
            cleaned = suffix.strip()
    return " ".join(cleaned.lower().split())


def _merge_status(canvas_status: str, a_rec: AspenAssignmentRecord) -> str:
    """
    Reconcile Canvas status against Aspen's official gradebook status.
    - Aspen Missing / Zero -> "Missing"
    - Aspen Graded -> "Graded" (overrides stale Canvas Upcoming/Late/Missing)
    - Aspen Low (non-zero graded below threshold) -> "Low Grade"
    - Aspen Exempt -> "Excused"
    - Aspen Ungraded -> keep Canvas status
    """
    if a_rec.is_missing_or_zero or a_rec.status_flag in {"Missing", "Zero"}:
        return "Missing"
    if a_rec.status_flag == "Graded":
        return "Graded"
    if a_rec.status_flag == "Low":
        return "Low Grade"
    if a_rec.status_flag == "Exempt":
        return "Excused"
    return canvas_status


def _same_course(c_rec: CanvasAssignmentRecord, a_rec: AspenAssignmentRecord) -> bool:
    """Match by explicit canvas_course_id mapping first, then normalized course name."""
    if a_rec.canvas_course_id is not None and c_rec.course_id is not None:
        return a_rec.canvas_course_id == c_rec.course_id
    c_norm = _normalize_course_name(c_rec.course_name)
    a_norm = _normalize_course_name(a_rec.canonical_course_name)
    if c_norm == a_norm:
        return True
    return fuzz.token_sort_ratio(c_norm, a_norm) >= 85


class AssignmentReconciler:
    """Reconciles Canvas assignments against Follett Aspen SIS gradebook entries."""

    def __init__(self, config: ReconciliationConfig | None = None) -> None:
        self.config = config or ReconciliationConfig()

    def _build_aspen_only_item(
        self, idx: int, a_rec: AspenAssignmentRecord, today_str: str
    ) -> UnifiedAssignment:
        due = a_rec.due_date or a_rec.assigned_date or today_str
        due_dt = _parse_ymd(due) or datetime.strptime(today_str, "%Y-%m-%d")
        start = a_rec.assigned_date or (
            due_dt - timedelta(days=self.config.default_lead_days)
        ).strftime("%Y-%m-%d")

        is_discrepancy = a_rec.is_missing_or_zero
        status = (
            "Aspen Only (Missing/0)"
            if is_discrepancy
            else f"Aspen ({a_rec.status_flag})"
        )

        return UnifiedAssignment(
            uid=f"aspen_{a_rec.aspen_course_code}_{idx}",
            course=a_rec.canonical_course_name,
            name=a_rec.title,
            start_date=start,
            due_date=due,
            status=status,
            source="aspen_only",
            aspen_score=a_rec.score_raw or a_rec.status_flag,
            aspen_status=a_rec.status_flag,
            is_discrepancy=is_discrepancy,
        )

    def reconcile(
        self,
        canvas_records: list[CanvasAssignmentRecord],
        aspen_records: list[AspenAssignmentRecord],
        reference_date: str | None = None,
    ) -> ReconciliationResult:
        """Compare Canvas and Aspen records, returning unified items + gray-zone pairs."""
        today_str = reference_date or datetime.now().strftime("%Y-%m-%d")

        matched_canvas_ids: set[str] = set()
        matched_aspen_indices: set[int] = set()
        unified: list[UnifiedAssignment] = []
        gray_zone: list[GrayZoneCandidate] = []

        # Pass 1: Score every Aspen record against eligible Canvas records in the same course
        for a_idx, a_rec in enumerate(aspen_records):
            best_c_rec: CanvasAssignmentRecord | None = None
            best_score: float = -1.0

            for c_rec in canvas_records:
                c_key = str(c_rec.canvas_id)
                if c_key in matched_canvas_ids:
                    continue
                if not _same_course(c_rec, a_rec):
                    continue
                if not _within_date_window(
                    c_rec.due_date, a_rec.due_date, self.config.due_date_window_days
                ):
                    continue

                score = float(
                    fuzz.token_sort_ratio(c_rec.title.lower(), a_rec.title.lower())
                )
                if score > best_score:
                    best_score = score
                    best_c_rec = c_rec

            if best_c_rec is not None and best_score >= self.config.fuzzy_match_threshold:
                c_key = str(best_c_rec.canvas_id)
                matched_canvas_ids.add(c_key)
                matched_aspen_indices.add(a_idx)

                merged_status = _merge_status(best_c_rec.status, a_rec)

                unified.append(
                    UnifiedAssignment(
                        uid=f"both_{c_key}",
                        course=a_rec.canonical_course_name or best_c_rec.course_name,
                        name=best_c_rec.title,
                        start_date=best_c_rec.start_date,
                        due_date=best_c_rec.due_date,
                        status=merged_status,
                        source="both",
                        link=best_c_rec.link,
                        points_possible=best_c_rec.points_possible,
                        grade_weight_pct=best_c_rec.grade_weight_pct,
                        assignment_group_name=best_c_rec.assignment_group_name,
                        canvas_score=best_c_rec.canvas_score,
                        canvas_grade=best_c_rec.canvas_grade,
                        excused=best_c_rec.excused,
                        is_late=best_c_rec.is_late,
                        seconds_late=best_c_rec.seconds_late,
                        points_deducted=best_c_rec.points_deducted,
                        submitted_at=best_c_rec.submitted_at,
                        lock_at=best_c_rec.lock_at,
                        aspen_score=a_rec.score_raw or a_rec.status_flag,
                        aspen_status=a_rec.status_flag,
                        match_confidence=round(best_score, 1),
                        match_method="fuzzy",
                        is_discrepancy=False,
                    )
                )
            elif (
                best_c_rec is not None
                and best_score >= self.config.fuzzy_gray_zone_min
            ):
                gray_zone.append(
                    GrayZoneCandidate(
                        candidate_id=f"gz_{best_c_rec.canvas_id}_{a_idx}",
                        course=a_rec.canonical_course_name,
                        canvas_title=best_c_rec.title,
                        canvas_due_date=best_c_rec.due_date,
                        aspen_title=a_rec.title,
                        aspen_due_date=a_rec.due_date,
                        aspen_score=a_rec.score_raw or a_rec.status_flag,
                        fuzzy_score=round(best_score, 1),
                    )
                )

        # Pass 2: Emit remaining Canvas-only assignments
        unmatched_canvas: dict[str, CanvasAssignmentRecord] = {}
        for c_rec in canvas_records:
            c_key = str(c_rec.canvas_id)
            if c_key in matched_canvas_ids:
                continue
            unmatched_canvas[c_key] = c_rec
            unified.append(
                UnifiedAssignment(
                    uid=f"canvas_{c_key}",
                    course=c_rec.course_name,
                    name=c_rec.title,
                    start_date=c_rec.start_date,
                    due_date=c_rec.due_date,
                    status=c_rec.status,
                    source="canvas",
                    link=c_rec.link,
                    points_possible=c_rec.points_possible,
                    grade_weight_pct=c_rec.grade_weight_pct,
                    assignment_group_name=c_rec.assignment_group_name,
                    canvas_score=c_rec.canvas_score,
                    canvas_grade=c_rec.canvas_grade,
                    excused=c_rec.excused,
                    is_late=c_rec.is_late,
                    seconds_late=c_rec.seconds_late,
                    points_deducted=c_rec.points_deducted,
                    submitted_at=c_rec.submitted_at,
                    lock_at=c_rec.lock_at,
                )
            )

        # Pass 3: Emit remaining Aspen-only assignments (flagging Missing/0 anomalies)
        unmatched_aspen: dict[str, AspenAssignmentRecord] = {}
        for a_idx, a_rec in enumerate(aspen_records):
            if a_idx in matched_aspen_indices:
                continue
            unmatched_aspen[str(a_idx)] = a_rec
            unified.append(self._build_aspen_only_item(a_idx, a_rec, today_str))

        logger.info(
            "Reconciliation complete: total=%d, both=%d, canvas_only=%d, aspen_only=%d, gray_zone=%d",
            len(unified),
            len(matched_canvas_ids),
            len(unmatched_canvas),
            len(unmatched_aspen),
            len(gray_zone),
        )

        return ReconciliationResult(
            unified_assignments=unified,
            gray_zone_candidates=gray_zone,
            unmatched_canvas_map=unmatched_canvas,
            unmatched_aspen_map=unmatched_aspen,
        )

    def apply_llm_match_resolutions(
        self,
        result: ReconciliationResult,
        confirmed_candidate_ids: set[str],
    ) -> list[UnifiedAssignment]:
        """Merge gray-zone pairs confirmed by the LLM hook into 'both' records."""
        if not confirmed_candidate_ids:
            return result.unified_assignments

        updated = list(result.unified_assignments)
        for cand in result.gray_zone_candidates:
            if cand.candidate_id not in confirmed_candidate_ids:
                continue

            _, c_id, a_idx_str = cand.candidate_id.split("_", 2)
            # Remove standalone canvas_ and aspen_ entries and replace with merged 'both'
            updated = [
                u
                for u in updated
                if u.uid != f"canvas_{c_id}"
                and not u.uid.endswith(f"_{a_idx_str}")
            ]
            c_rec = result.unmatched_canvas_map.get(c_id)
            a_rec = result.unmatched_aspen_map.get(a_idx_str)
            if c_rec and a_rec:
                updated.append(
                    UnifiedAssignment(
                        uid=f"both_{c_id}",
                        course=cand.course,
                        name=c_rec.title,
                        start_date=c_rec.start_date,
                        due_date=c_rec.due_date,
                        status=_merge_status(c_rec.status, a_rec),
                        source="both",
                        link=c_rec.link,
                        points_possible=c_rec.points_possible,
                        grade_weight_pct=c_rec.grade_weight_pct,
                        assignment_group_name=c_rec.assignment_group_name,
                        canvas_score=c_rec.canvas_score,
                        canvas_grade=c_rec.canvas_grade,
                        excused=c_rec.excused,
                        is_late=c_rec.is_late,
                        seconds_late=c_rec.seconds_late,
                        points_deducted=c_rec.points_deducted,
                        submitted_at=c_rec.submitted_at,
                        lock_at=c_rec.lock_at,
                        aspen_score=a_rec.score_raw or a_rec.status_flag,
                        aspen_status=a_rec.status_flag,
                        match_confidence=cand.fuzzy_score,
                        match_method="llm_gray_zone",
                        is_discrepancy=False,
                    )
                )

        return updated

    def apply_gemini_matches(
        self,
        result: ReconciliationResult,
        matched_pairs: list[tuple[str, str, float, str]],
    ) -> ReconciliationResult:
        """
        Merge Gemini-confirmed (canvas_id, aspen_idx_str, confidence_pct, reasoning)
        pairs into 'both' records and return an updated ReconciliationResult.
        """
        if not matched_pairs:
            return result

        updated_unified = list(result.unified_assignments)
        remaining_canvas = dict(result.unmatched_canvas_map)
        remaining_aspen = dict(result.unmatched_aspen_map)
        merged_canvas_ids: set[str] = set()
        merged_aspen_ids: set[str] = set()

        for c_id, a_idx_str, confidence_pct, reasoning in matched_pairs:
            c_key = str(c_id)
            a_key = str(a_idx_str)
            if c_key in merged_canvas_ids or a_key in merged_aspen_ids:
                continue

            c_rec = remaining_canvas.get(c_key)
            a_rec = remaining_aspen.get(a_key)
            if not c_rec or not a_rec:
                continue

            merged_canvas_ids.add(c_key)
            merged_aspen_ids.add(a_key)
            remaining_canvas.pop(c_key, None)
            remaining_aspen.pop(a_key, None)

            # Remove standalone canvas_ and aspen_ entries
            updated_unified = [
                u
                for u in updated_unified
                if u.uid != f"canvas_{c_key}"
                and not (u.source == "aspen_only" and u.uid.endswith(f"_{a_key}"))
            ]

            merged_status = _merge_status(c_rec.status, a_rec)

            updated_unified.append(
                UnifiedAssignment(
                    uid=f"both_{c_key}",
                    course=a_rec.canonical_course_name or c_rec.course_name,
                    name=c_rec.title,
                    start_date=c_rec.start_date,
                    due_date=c_rec.due_date,
                    status=merged_status,
                    source="both",
                    link=c_rec.link,
                    points_possible=c_rec.points_possible,
                    grade_weight_pct=c_rec.grade_weight_pct,
                    assignment_group_name=c_rec.assignment_group_name,
                    canvas_score=c_rec.canvas_score,
                    canvas_grade=c_rec.canvas_grade,
                    excused=c_rec.excused,
                    is_late=c_rec.is_late,
                    seconds_late=c_rec.seconds_late,
                    points_deducted=c_rec.points_deducted,
                    submitted_at=c_rec.submitted_at,
                    lock_at=c_rec.lock_at,
                    aspen_score=a_rec.score_raw or a_rec.status_flag,
                    aspen_status=a_rec.status_flag,
                    match_confidence=round(confidence_pct, 1),
                    match_method="gemini",
                    match_reasoning=reasoning,
                    is_discrepancy=False,
                )
            )

        # Prune any gray-zone candidates that were already resolved by Gemini
        remaining_gray_zone = [
            cand
            for cand in result.gray_zone_candidates
            if cand.candidate_id.split("_", 2)[1] not in merged_canvas_ids
            and cand.candidate_id.split("_", 2)[2] not in merged_aspen_ids
        ]

        logger.info(
            "Gemini reconciliation merged %d additional Canvas/Aspen pairs "
            "(remaining canvas_only=%d, aspen_only=%d, gray_zone=%d)",
            len(merged_canvas_ids),
            len(remaining_canvas),
            len(remaining_aspen),
            len(remaining_gray_zone),
        )

        return ReconciliationResult(
            unified_assignments=updated_unified,
            gray_zone_candidates=remaining_gray_zone,
            unmatched_canvas_map=remaining_canvas,
            unmatched_aspen_map=remaining_aspen,
        )