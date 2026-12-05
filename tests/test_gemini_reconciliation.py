"""Unit tests for Gemini-powered Canvas <-> Aspen course-level dataset reconciliation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from canvas_tracker.aspen_scraper import AspenAssignmentRecord
from canvas_tracker.gemini_reconciler import (
    GeminiCourseMatch,
    GeminiCourseReconciliationResponse,
    GeminiDatasetReconciler,
    GeminiReconcilerConfig,
)
from canvas_tracker.reconciler import (
    AssignmentReconciler,
    CanvasAssignmentRecord,
    ReconciliationConfig,
)


def _sample_unmatched_records() -> tuple[list[CanvasAssignmentRecord], list[AspenAssignmentRecord]]:
    """Real-world Knox County examples missed by strict +/-3 day fuzzy matching."""
    canvas_records = [
        CanvasAssignmentRecord(
            canvas_id=1001,
            course_name="2026-2027.FY 4(Tue,Thurs): NIC PRIN OF ENG & TECH",
            title="Skittles Sorting Project 26-27 - Milestone 1",
            start_date="2026-09-18",
            due_date="2026-09-25",
            status="Graded",
            points_possible=25.0,
            canvas_score=25.0,
        ),
        CanvasAssignmentRecord(
            canvas_id=1002,
            course_name="2026-2027.FY 2(Wed,Fri): WELLNESS",
            title="Fitness Plan Project",
            start_date="2026-09-05",
            due_date="2026-09-12",
            status="Submitted",
            points_possible=20.0,
        ),
    ]
    aspen_records = [
        AspenAssignmentRecord(
            aspen_course_code="NIC PRIN OF ENG & TECH",
            aspen_course_name="NIC PRIN OF ENG & TECH",
            canonical_course_name="NIC PRIN OF ENG & TECH",
            title="Skittles Sorter Milestone 1",
            due_date="2026-09-30",  # 5 days after Canvas due date
            score_raw="100% 25.0 / 25.0 (25)",
            score_numeric=25.0,
            score_max=25.0,
            score_pct=100.0,
            status_flag="Graded",
        ),
        AspenAssignmentRecord(
            aspen_course_code="WELLNESS",
            aspen_course_name="WELLNESS",
            canonical_course_name="WELLNESS",
            title="Fitness Plan Project",
            due_date="2026-09-08",  # 4 days before Canvas due date
            score_raw="100% 20.0 / 20.0 (20)",
            score_numeric=20.0,
            score_max=20.0,
            score_pct=100.0,
            status_flag="Graded",
        ),
        AspenAssignmentRecord(
            aspen_course_code="NIC PRIN OF ENG & TECH",
            aspen_course_name="NIC PRIN OF ENG & TECH",
            canonical_course_name="NIC PRIN OF ENG & TECH",
            title="Smart Circuits Labs Pt 1",
            due_date="2026-10-30",
            score_raw="0% 0.0 / 10.0 (0)",
            score_numeric=0.0,
            score_max=10.0,
            score_pct=0.0,
            status_flag="Zero",
            is_missing_or_zero=True,
        ),
    ]
    return canvas_records, aspen_records


def test_gemini_reconciler_merges_semantic_and_date_drifted_matches(tmp_path: Path):
    canvas_records, aspen_records = _sample_unmatched_records()
    reconciler = AssignmentReconciler(ReconciliationConfig(due_date_window_days=3))
    base_result = reconciler.reconcile(canvas_records, aspen_records)

    # Fuzzy pass alone misses both due to >3 day date drift + title abbreviation
    assert all(u.source != "both" for u in base_result.unified_assignments)

    calls: list[str] = []

    def fake_matcher(
        course: str,
        c_items: list[dict[str, Any]],
        a_items: list[dict[str, Any]],
    ) -> GeminiCourseReconciliationResponse:
        calls.append(course)
        matches: list[GeminiCourseMatch] = []
        if "eng & tech" in course:
            matches.append(
                GeminiCourseMatch(
                    canvas_id="1001",
                    aspen_index="0",
                    confidence=0.95,
                    reasoning="Same Milestone 1 Skittles project and 25.0 pts, 5 days apart.",
                )
            )
        elif "wellness" in course:
            matches.append(
                GeminiCourseMatch(
                    canvas_id="1002",
                    aspen_index="1",
                    confidence=0.98,
                    reasoning="Identical title and 20.0 points, 4 days apart.",
                )
            )
        return GeminiCourseReconciliationResponse(matches=matches)

    cache_file = tmp_path / "gemini_cache.json"
    gemini = GeminiDatasetReconciler(
        config=GeminiReconcilerConfig(enabled=True, api_key="test-key", min_confidence=0.75),
        cache_path=cache_file,
        course_matcher=fake_matcher,
    )
    merged = gemini.reconcile_unmatched(reconciler, base_result)

    both_items = [u for u in merged.unified_assignments if u.source == "both"]
    aspen_only = [u for u in merged.unified_assignments if u.source == "aspen_only"]
    assert len(both_items) == 2
    assert len(aspen_only) == 1
    assert aspen_only[0].name == "Smart Circuits Labs Pt 1"
    assert aspen_only[0].is_discrepancy is True
    assert all(u.match_method == "gemini" for u in both_items)
    assert cache_file.exists()

    # Second run with same cache should resolve both from cache without calling Gemini
    calls.clear()
    gemini_cached = GeminiDatasetReconciler(
        config=GeminiReconcilerConfig(enabled=True, api_key="test-key", min_confidence=0.75),
        cache_path=cache_file,
        course_matcher=fake_matcher,
    )
    merged_cached = gemini_cached.reconcile_unmatched(reconciler, base_result)
    assert calls == []
    assert len([u for u in merged_cached.unified_assignments if u.source == "both"]) == 2


def test_gemini_reconciler_enforces_guardrails_and_one_to_one():
    canvas_records = [
        CanvasAssignmentRecord(
            canvas_id=10,
            course_name="ALGEBRA 1",
            title="Chapter 1 Review",
            start_date="2026-08-20",
            due_date="2026-08-25",
            status="Graded",
            points_possible=20.0,
        ),
        CanvasAssignmentRecord(
            canvas_id=11,
            course_name="ALGEBRA 1",
            title="Chapter 2 Review",
            start_date="2026-09-01",
            due_date="2026-09-05",
            status="Graded",
            points_possible=20.0,
        ),
    ]
    aspen_records = [
        AspenAssignmentRecord(
            aspen_course_code="ALGEBRA 1",
            aspen_course_name="ALGEBRA 1",
            canonical_course_name="ALGEBRA 1",
            title="Ch 1 Review",
            due_date="2026-11-20",  # > 21 days away -> should be rejected by date guardrail
            score_raw="18 / 20",
            score_numeric=18.0,
            score_max=20.0,
            status_flag="Graded",
        ),
        AspenAssignmentRecord(
            aspen_course_code="ALGEBRA 1",
            aspen_course_name="ALGEBRA 1",
            canonical_course_name="ALGEBRA 1",
            title="Ch 2 Review",
            due_date="2026-09-10",  # 5 days away -> valid
            score_raw="20 / 20",
            score_numeric=20.0,
            score_max=20.0,
            status_flag="Graded",
        ),
    ]

    reconciler = AssignmentReconciler(ReconciliationConfig(due_date_window_days=3))
    base_result = reconciler.reconcile(canvas_records, aspen_records)

    def fake_matcher(
        course: str,
        c_items: list[dict[str, Any]],
        a_items: list[dict[str, Any]],
    ) -> GeminiCourseReconciliationResponse:
        return GeminiCourseReconciliationResponse(
            matches=[
                # Violates max_date_gap_days=21
                GeminiCourseMatch(canvas_id="10", aspen_index="0", confidence=0.95, reasoning="Too far apart"),
                # Below min_confidence=0.75
                GeminiCourseMatch(canvas_id="10", aspen_index="1", confidence=0.60, reasoning="Low confidence"),
                # Valid highest-confidence match
                GeminiCourseMatch(canvas_id="11", aspen_index="1", confidence=0.92, reasoning="Valid match"),
                # Duplicate aspen_index="1" -> must be ignored by 1-to-1 enforcement
                GeminiCourseMatch(canvas_id="10", aspen_index="1", confidence=0.80, reasoning="Duplicate aspen"),
            ]
        )

    gemini = GeminiDatasetReconciler(
        config=GeminiReconcilerConfig(
            enabled=True,
            api_key="test-key",
            min_confidence=0.75,
            max_date_gap_days=21,
            use_cache=False,
        ),
        course_matcher=fake_matcher,
    )
    merged = gemini.reconcile_unmatched(reconciler, base_result)
    both_items = [u for u in merged.unified_assignments if u.source == "both"]
    assert len(both_items) == 1
    assert both_items[0].uid == "both_11"


def test_gemini_reconciler_graceful_fallback_without_api_key():
    canvas_records, aspen_records = _sample_unmatched_records()
    reconciler = AssignmentReconciler()
    base_result = reconciler.reconcile(canvas_records, aspen_records)

    gemini = GeminiDatasetReconciler(
        config=GeminiReconcilerConfig(enabled=True, api_key=""),
    )
    result = gemini.reconcile_unmatched(reconciler, base_result)
    assert len(result.unified_assignments) == len(base_result.unified_assignments)
