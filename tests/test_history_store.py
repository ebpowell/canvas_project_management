"""Unit tests for assignment lifecycle timestamps and field-level change tracking."""

from __future__ import annotations

from pathlib import Path

from canvas_tracker.history_store import AssignmentHistoryStore
from canvas_tracker.reconciler import UnifiedAssignment


def _make_item(**overrides) -> UnifiedAssignment:
    base = {
        "uid": "canvas_101",
        "course": "ALGEBRA 1",
        "name": "Chapter 5 Quiz",
        "start_date": "2026-12-01",
        "due_date": "2026-12-08",
        "status": "Upcoming",
        "source": "canvas",
        "points_possible": 50.0,
        "risk_score": 0.35,
    }
    base.update(overrides)
    return UnifiedAssignment(**base)


def test_history_store_tracks_first_seen_changes_and_deltas(tmp_path: Path):
    store = AssignmentHistoryStore(sqlite_path=tmp_path / "history.db")

    # Run 1: initial detection
    item_v1 = _make_item()
    diff1 = store.record_sync("jim", [item_v1], synced_at="2026-12-06T01:00:00Z")

    assert len(diff1.new_assignments) == 1
    assert len(diff1.changed_assignments) == 0
    assert diff1.unchanged_count == 0
    assert len(diff1.change_events) == 1
    assert diff1.change_events[0].event_type == "CREATED"
    assert diff1.enriched_assignments[0].first_seen_at == "2026-12-06T01:00:00Z"
    assert diff1.enriched_assignments[0].last_changed_at is None
    assert diff1.enriched_assignments[0].change_count == 0

    # Run 2: no substantive field changes (only daily risk_score drift) -> changes-only delta is empty
    item_v2 = _make_item(risk_score=0.55)
    diff2 = store.record_sync("jim", [item_v2], synced_at="2026-12-07T01:00:00Z")

    assert len(diff2.new_assignments) == 0
    assert len(diff2.changed_assignments) == 0
    assert diff2.unchanged_count == 1
    assert diff2.delta_assignments == []
    assert diff2.change_events == []
    assert diff2.enriched_assignments[0].first_seen_at == "2026-12-06T01:00:00Z"
    assert diff2.enriched_assignments[0].last_seen_at == "2026-12-07T01:00:00Z"
    assert diff2.enriched_assignments[0].last_changed_at is None

    # Run 3: teacher extends due date, student submits late, Aspen links & posts grade (canvas_101 -> both_101)
    item_v3 = _make_item(
        uid="both_101",
        source="both",
        due_date="2026-12-10",
        status="Graded",
        is_late=True,
        aspen_score="90% 45.0 / 50.0 (45)",
        aspen_status="Graded",
    )
    diff3 = store.record_sync("jim", [item_v3], synced_at="2026-12-11T01:00:00Z")

    assert len(diff3.new_assignments) == 0
    assert len(diff3.changed_assignments) == 1
    assert diff3.enriched_assignments[0].first_seen_at == "2026-12-06T01:00:00Z"
    assert diff3.enriched_assignments[0].last_changed_at == "2026-12-11T01:00:00Z"

    changed_fields = {ev.field_name: (ev.old_value, ev.new_value) for ev in diff3.change_events}
    assert changed_fields["due_date"] == ("2026-12-08", "2026-12-10")
    assert changed_fields["status"] == ("Upcoming", "Graded")
    assert changed_fields["source"] == ("canvas", "both")
    assert changed_fields["is_late"] == ("false", "true")
    assert changed_fields["aspen_score"] == (None, "90% 45.0 / 50.0 (45)")
    assert diff3.enriched_assignments[0].change_count == len(diff3.change_events)

    # Verify audit log query returns newest events first
    recent = store.get_recent_changes("jim", limit=50)
    assert len(recent) == 1 + len(diff3.change_events)
    assert recent[0].detected_at == "2026-12-11T01:00:00Z"
    assert recent[-1].event_type == "CREATED"
    assert len(recent[0].to_sheet_row()) == 8
