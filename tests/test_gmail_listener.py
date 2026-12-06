"""Unit tests for Gmail teacher-email listener, Gemini extraction, and DB persistence."""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

from canvas_tracker.gmail_listener import (
    ExtractedEmailAssignment,
    GmailListenerConfig,
    GmailTeacherListener,
    TeacherEmailAnalysis,
    TeacherEmailMessage,
    _sender_matches_filter,
    parse_raw_email_bytes,
)
from canvas_tracker.history_store import AssignmentHistoryStore


def test_parse_raw_email_bytes_and_sender_filter():
    msg = EmailMessage()
    msg["From"] = "Ms. Smith <jane.smith@knoxschools.org>"
    msg["To"] = "parent@gmail.com"
    msg["Subject"] = "Algebra 1 Chapter 5 Test Moved to Friday"
    msg["Message-ID"] = "<abc-123@knoxschools.org>"
    msg["Date"] = "Sun, 06 Dec 2026 15:00:00 -0500"
    msg.set_content("Hi families,\nThe Chapter 5 Test has been moved to Friday 2026-12-11.")

    parsed = parse_raw_email_bytes(msg.as_bytes(), gmail_uid="42")
    assert parsed.message_id == "<abc-123@knoxschools.org>"
    assert parsed.sender_name == "Ms. Smith"
    assert parsed.sender_email == "jane.smith@knoxschools.org"
    assert parsed.received_at == "2026-12-06T20:00:00Z"
    assert "Chapter 5 Test" in parsed.body_text

    assert _sender_matches_filter(parsed.sender_email, ["knoxschools.org"], []) is True
    assert _sender_matches_filter("promo@retail.com", ["knoxschools.org"], []) is False
    assert _sender_matches_filter("tutor@private.org", ["knoxschools.org"], ["tutor@private.org"]) is True


def test_gmail_listener_extracts_assignments_and_persists_to_history_store(tmp_path: Path):
    email_1 = TeacherEmailMessage(
        message_id="<msg-1@knoxschools.org>",
        sender_name="Ms. Smith",
        sender_email="jane.smith@knoxschools.org",
        subject="Algebra 1: Chapter 5 Test & Review Packet",
        received_at="2026-12-06T20:00:00Z",
        body_text="Chapter 5 Test is Friday Dec 11. Review packet due Thursday Dec 10.",
    )
    email_2 = TeacherEmailMessage(
        message_id="<msg-2@knoxschools.org>",
        sender_name="Principal Office",
        sender_email="office@knoxschools.org",
        subject="Bus Route Reminder & Cafeteria Menu",
        received_at="2026-12-06T19:00:00Z",
        body_text="Reminder: pizza on Friday.",
    )

    def fake_analyzer(
        msg: TeacherEmailMessage, known_courses: list[str], student_name: str
    ) -> TeacherEmailAnalysis:
        if "Algebra 1" in msg.subject:
            return TeacherEmailAnalysis(
                is_academic_relevant=True,
                course_name="ALGEBRA 1",
                summary="Chapter 5 Test on Dec 11 and Review Packet due Dec 10.",
                extracted_items=[
                    ExtractedEmailAssignment(
                        action_type="test_or_quiz",
                        course_name="ALGEBRA 1",
                        title="Chapter 5 Test",
                        due_date="2026-12-11",
                        summary="Chapter 5 Test scheduled for Friday Dec 11.",
                        urgency="HIGH",
                    ),
                    ExtractedEmailAssignment(
                        action_type="new_assignment",
                        course_name="ALGEBRA 1",
                        title="Chapter 5 Review Packet",
                        due_date="2026-12-10",
                        summary="Review packet due Thursday Dec 10.",
                        urgency="MEDIUM",
                    ),
                ],
            )
        return TeacherEmailAnalysis(
            is_academic_relevant=False,
            summary="Cafeteria & bus administrative reminder.",
            extracted_items=[],
        )

    listener = GmailTeacherListener(
        config=GmailListenerConfig(enabled=True),
        analyzer=fake_analyzer,
    )
    processed, unified_from_email = listener.process_emails_for_student(
        student_id="jim",
        student_name="Jim",
        known_courses=["ALGEBRA 1", "ENGLISH 1 CP"],
        messages_override=[email_1, email_2],
    )

    assert len(processed) == 2
    assert len(unified_from_email) == 2
    assert all(u.source == "email" for u in unified_from_email)
    assert {u.name for u in unified_from_email} == {"Chapter 5 Test", "Chapter 5 Review Packet"}
    assert len(processed[0].to_sheet_row()) == 6

    # Persist to history store and verify deduplication + retrieval
    store = AssignmentHistoryStore(sqlite_path=tmp_path / "gmail_hist.db")
    stored_count = store.record_teacher_emails("jim", processed)
    assert stored_count == 2

    seen = store.get_seen_email_ids("jim")
    assert seen == {"<msg-1@knoxschools.org>", "<msg-2@knoxschools.org>"}

    relevant_only = store.get_recent_teacher_emails("jim", relevant_only=True)
    assert len(relevant_only) == 1
    assert relevant_only[0].course_name == "ALGEBRA 1"
    assert len(relevant_only[0].extracted_items) == 2
