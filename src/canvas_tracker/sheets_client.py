"""Google Sheets client using gspread for idempotent tabular sync of assignments and discrepancies."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Union
import gspread

from canvas_tracker.aspen_scraper import AspenAssignmentRecord
from canvas_tracker.config import StudentConfig, StudentEntryConfig
from canvas_tracker.gmail_listener import ProcessedTeacherEmail
from canvas_tracker.history_store import AssignmentChangeRecord
from canvas_tracker.normalizer import NormalizedAssignment
from canvas_tracker.reconciler import UnifiedAssignment

logger = logging.getLogger(__name__)

LEGACY_HEADERS = ["Course", "Assignment", "Start Date", "Due Date", "Status", "Weight/Pts", "Link"]


class GoogleSheetsSync:
    """Manages connection and idempotent tab synchronization for Google Sheets."""

    def __init__(self, service_account_path: Path, spreadsheet_name_or_id: str):
        self.service_account_path = Path(service_account_path)
        self.spreadsheet_name_or_id = spreadsheet_name_or_id
        self._client: Optional[gspread.Client] = None
        self._sheet: Optional[gspread.Spreadsheet] = None

    def connect(self) -> bool:
        """Authenticate with Google Sheets API."""
        if not self.service_account_path.exists():
            logger.warning(
                "Google Service Account key not found at %s. Google Sheets sync will be skipped.",
                self.service_account_path,
            )
            return False

        try:
            self._client = gspread.service_account(filename=str(self.service_account_path))
            try:
                self._sheet = self._client.open_by_key(self.spreadsheet_name_or_id)
            except Exception as key_err:
                try:
                    self._sheet = self._client.open(self.spreadsheet_name_or_id)
                except Exception as name_err:
                    logger.error(
                        "Failed to connect to Google Sheets (%s): open_by_key=%s(%s); open=%s(%s)",
                        self.spreadsheet_name_or_id,
                        type(key_err).__name__,
                        key_err,
                        type(name_err).__name__,
                        name_err,
                    )
                    return False
            return True
        except Exception as e:
            logger.error(
                "Failed to connect to Google Sheets (%s): %s(%s)",
                self.spreadsheet_name_or_id,
                type(e).__name__,
                e,
            )
            return False

    def _get_or_create_tab(self, title: str, rows: int = 200, cols: int = 10) -> Optional[gspread.Worksheet]:
        if not self._sheet:
            return None
        try:
            return self._sheet.worksheet(title)
        except gspread.WorksheetNotFound:
            return self._sheet.add_worksheet(title=title, rows=rows, cols=cols)

    def sync_student_tab(self, tab_name: str, assignments: List[NormalizedAssignment]) -> bool:
        """Legacy v1 sync method for NormalizedAssignment."""
        if not self._client and not self.connect():
            return False

        try:
            ws = self._get_or_create_tab(tab_name, rows=len(assignments) + 10, cols=len(LEGACY_HEADERS) + 2)
            if not ws:
                return False

            rows = [LEGACY_HEADERS]
            for a in sorted(assignments, key=lambda x: (x.due_date, x.course)):
                rows.append(a.to_sheet_row())

            ws.clear()
            ws.update(range_name="A1", values=rows, value_input_option="USER_ENTERED")
            logger.info("Successfully updated tab '%s' with %d assignments.", tab_name, len(assignments))
            return True
        except Exception as e:
            logger.error("Error writing to tab '%s': %s", tab_name, e)
            return False

    def sync_unified_assignments(
        self,
        student: StudentEntryConfig | StudentConfig,
        assignments: List[UnifiedAssignment],
    ) -> bool:
        """
        Synchronize unified assignments into both Raw_Data_<Student> and
        Discrepancies_<Student> worksheets.
        """
        if not self._client and not self.connect():
            return False

        entry = student.to_student_entry() if isinstance(student, StudentConfig) else student

        raw_tab = entry.outputs.google_sheets.raw_data_tab
        disc_tab = entry.outputs.google_sheets.discrepancies_tab

        raw_headers = [
            "Course",
            "Assignment",
            "Start Date",
            "Due Date",
            "Status",
            "Weight / Pts",
            "Source",
            "Risk Score",
            "Urgency Tier",
            "Link",
            "Category",
            "Canvas Score",
            "Canvas Grade",
            "Submitted At",
            "Lock Date",
            "Timeliness",
            "First Seen",
            "Last Changed",
        ]
        disc_headers = [
            "Course",
            "Assignment",
            "Aspen Due Date",
            "Aspen Score",
            "Risk Score",
            "Recommended Action",
            "LLM Teacher Inquiry Draft",
        ]

        try:
            # 1. Update Raw_Data tab
            raw_ws = self._get_or_create_tab(
                raw_tab,
                rows=max(200, len(assignments) + 10),
                cols=len(raw_headers),
            )
            if raw_ws:
                if raw_ws.col_count < len(raw_headers):
                    raw_ws.resize(cols=len(raw_headers))
                sorted_items = sorted(assignments, key=lambda a: (a.due_date, -a.risk_score))
                raw_rows = [raw_headers]
                for a in sorted_items:
                    raw_rows.append(a.to_sheet_row())
                raw_ws.clear()
                raw_ws.update(range_name="A1", values=raw_rows, value_input_option="USER_ENTERED")

            # 2. Update Discrepancies tab
            disc_ws = self._get_or_create_tab(disc_tab, rows=100, cols=7)
            if disc_ws:
                discrepancies = [a for a in assignments if a.is_discrepancy]
                disc_rows = [disc_headers]
                for d in discrepancies:
                    disc_rows.append(d.to_discrepancy_row())
                disc_ws.clear()
                disc_ws.update(range_name="A1", values=disc_rows, value_input_option="USER_ENTERED")

            # 3. Update Gantt_<Student> tab (Missing & Upcoming remaining work only)
            gantt_tab = f"Gantt_{entry.display_name}"
            gantt_headers = [
                "Course",
                "Assignment",
                "Start Date",
                "Due Date",
                "Duration (Days)",
                "Status",
                "Source",
                "Urgency Tier",
                "Link",
            ]
            remaining = [
                a
                for a in assignments
                if a.is_discrepancy or a.status == "Upcoming" or "Missing" in str(a.status or "")
            ]
            remaining.sort(key=lambda a: (a.course.lower(), a.due_date, -a.risk_score))
            gantt_rows: list[list[object]] = [gantt_headers]
            for a in remaining:
                try:
                    s_dt = datetime.strptime(a.start_date[:10], "%Y-%m-%d")
                    e_dt = datetime.strptime(a.due_date[:10], "%Y-%m-%d")
                    dur_days = max(1, (e_dt - s_dt).days)
                except ValueError:
                    dur_days = 1
                gantt_rows.append(
                    [
                        a.course,
                        a.name,
                        a.start_date,
                        a.due_date,
                        dur_days,
                        a.status,
                        a.source,
                        a.urgency_tier,
                        a.link,
                    ]
                )
            gantt_ws = self._get_or_create_tab(
                gantt_tab,
                rows=max(100, len(gantt_rows) + 10),
                cols=len(gantt_headers),
            )
            if gantt_ws:
                if gantt_ws.row_count < len(gantt_rows) or gantt_ws.col_count < len(gantt_headers):
                    gantt_ws.resize(
                        rows=max(gantt_ws.row_count, len(gantt_rows) + 10),
                        cols=max(gantt_ws.col_count, len(gantt_headers)),
                    )
                gantt_ws.clear()
                gantt_ws.update(range_name="A1", values=gantt_rows, value_input_option="USER_ENTERED")

            logger.info(
                "Synced %d total rows, %d remaining Gantt rows, and %d discrepancies to Google Sheets for '%s'",
                len(assignments),
                len(remaining),
                len([a for a in assignments if a.is_discrepancy]),
                entry.id,
            )
            return True
        except Exception as exc:
            logger.error("Google Sheets sync failed for '%s': %s", entry.id, exc)
            return False

    def sync_aspen_tab(
        self,
        student: StudentEntryConfig | StudentConfig,
        aspen_records: List[AspenAssignmentRecord],
    ) -> bool:
        """Write raw scraped Aspen records to a dedicated Aspen_Data_<Student> tab."""
        if not self._client and not self.connect():
            return False

        entry = student.to_student_entry() if isinstance(student, StudentConfig) else student
        aspen_tab = f"Aspen_Data_{entry.display_name}"

        aspen_headers = [
            "Aspen Course Code",
            "Aspen Course Name",
            "Canonical Course",
            "Canvas Course ID",
            "Assignment",
            "Category",
            "Assigned Date",
            "Due Date",
            "Score (Raw)",
            "Score %",
            "Status Flag",
            "Missing/Zero",
        ]

        try:
            aspen_rows: list[list[object]] = [aspen_headers]
            sorted_records = sorted(
                aspen_records,
                key=lambda r: (r.aspen_course_name, r.due_date or "", r.title),
            )
            for r in sorted_records:
                aspen_rows.append(
                    [
                        r.aspen_course_code,
                        r.aspen_course_name,
                        r.canonical_course_name,
                        r.canvas_course_id if r.canvas_course_id is not None else "",
                        r.title,
                        r.category,
                        r.assigned_date or "",
                        r.due_date or "",
                        r.score_raw,
                        f"{r.score_pct:.1f}%" if r.score_pct is not None else "",
                        r.status_flag,
                        "YES" if r.is_missing_or_zero else "NO",
                    ]
                )

            aspen_ws = self._get_or_create_tab(
                aspen_tab,
                rows=max(200, len(aspen_rows) + 10),
                cols=len(aspen_headers),
            )
            if not aspen_ws:
                return False

            if aspen_ws.row_count < len(aspen_rows) or aspen_ws.col_count < len(aspen_headers):
                aspen_ws.resize(
                    rows=max(aspen_ws.row_count, len(aspen_rows) + 10),
                    cols=max(aspen_ws.col_count, len(aspen_headers)),
                )

            aspen_ws.clear()
            aspen_ws.update(range_name="A1", values=aspen_rows, value_input_option="USER_ENTERED")
            logger.info(
                "Synced %d raw Aspen records to tab '%s' for '%s'",
                len(aspen_records),
                aspen_tab,
                entry.id,
            )
            return True
        except Exception as exc:
            logger.error("Aspen tab Google Sheets sync failed for '%s': %s", entry.id, exc)
            return False

    def sync_changes_tab(
        self,
        student: StudentEntryConfig | StudentConfig,
        change_events: List[AssignmentChangeRecord],
    ) -> bool:
        """Write chronological field-level change records to a Changes_<Student> tab."""
        if not self._client and not self.connect():
            return False

        entry = student.to_student_entry() if isinstance(student, StudentConfig) else student
        changes_tab = f"Changes_{entry.display_name}"
        headers = [
            "Detected At (UTC)",
            "Event",
            "Course",
            "Assignment",
            "Field",
            "Old Value",
            "New Value",
            "UID",
        ]

        try:
            filtered_events = [ev for ev in change_events if ev.field_name != "seconds_late"]
            rows: list[list[object]] = [headers]
            for ev in filtered_events:
                rows.append(ev.to_sheet_row())

            ws = self._get_or_create_tab(
                changes_tab,
                rows=max(200, len(rows) + 10),
                cols=len(headers),
            )
            if not ws:
                return False

            if ws.row_count < len(rows) or ws.col_count < len(headers):
                ws.resize(
                    rows=max(ws.row_count, len(rows) + 10),
                    cols=max(ws.col_count, len(headers)),
                )

            ws.clear()
            ws.update(range_name="A1", values=rows, value_input_option="USER_ENTERED")
            logger.info(
                "Synced %d change records to tab '%s' for '%s'",
                len(filtered_events),
                changes_tab,
                entry.id,
            )
            return True
        except Exception as exc:
            logger.error("Changes tab Google Sheets sync failed for '%s': %s", entry.id, exc)
            return False

    def sync_teacher_emails_tab(
        self,
        student: StudentEntryConfig | StudentConfig,
        emails: List[ProcessedTeacherEmail],
    ) -> bool:
        """Write analyzed teacher emails to a Teacher_Emails_<Student> tab."""
        if not self._client and not self.connect():
            return False

        entry = student.to_student_entry() if isinstance(student, StudentConfig) else student
        tab_name = f"Teacher_Emails_{entry.display_name}"
        headers = [
            "Received At (UTC)",
            "Teacher",
            "Course",
            "Subject",
            "Summary",
            "Extracted Updates",
        ]

        try:
            rows: list[list[object]] = [headers]
            for rec in emails:
                rows.append(rec.to_sheet_row())

            ws = self._get_or_create_tab(
                tab_name,
                rows=max(100, len(rows) + 10),
                cols=len(headers),
            )
            if not ws:
                return False

            if ws.row_count < len(rows) or ws.col_count < len(headers):
                ws.resize(
                    rows=max(ws.row_count, len(rows) + 10),
                    cols=max(ws.col_count, len(headers)),
                )

            ws.clear()
            ws.update(range_name="A1", values=rows, value_input_option="USER_ENTERED")
            logger.info(
                "Synced %d teacher email records to tab '%s' for '%s'",
                len(emails),
                tab_name,
                entry.id,
            )
            return True
        except Exception as exc:
            logger.error("Teacher emails tab Google Sheets sync failed for '%s': %s", entry.id, exc)
            return False


# Top-level standalone function for direct pipeline calls
def sync_to_google_sheets(
    student: StudentEntryConfig,
    assignments: List[UnifiedAssignment],
    spreadsheet_id: str,
    service_account_file: Path,
) -> None:
    """Wrapper function preserving canvas_scaper.py signature."""
    client = GoogleSheetsSync(
        service_account_path=service_account_file,
        spreadsheet_name_or_id=spreadsheet_id,
    )
    client.sync_unified_assignments(student=student, assignments=assignments)
