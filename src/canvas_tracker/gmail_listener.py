"""Gmail IMAP listener and Gemini-powered teacher email extractor for Canvas Tracker."""

from __future__ import annotations

import email
import hashlib
import imaplib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from canvas_tracker.reconciler import UnifiedAssignment

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None  # type: ignore

try:
    from google import genai as google_genai
    from google.genai import types as google_genai_types
except ImportError:
    google_genai = None  # type: ignore
    google_genai_types = None  # type: ignore

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None  # type: ignore

logger = logging.getLogger(__name__)

GEMINI_OPENAI_COMPAT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


# ==============================================================================
# Configuration & Pydantic Models
# ==============================================================================


class GmailListenerConfig(BaseModel):
    """Configuration for headless Gmail IMAP polling & teacher email analysis."""

    enabled: bool = False
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    username: str = ""
    app_password: str = ""
    mailbox: str = "INBOX"
    allowed_sender_domains: list[str] = Field(default_factory=lambda: ["knoxschools.org"])
    allowed_senders: list[str] = Field(default_factory=list)
    lookback_days: int = Field(default=14, ge=1, le=90)
    max_messages: int = Field(default=30, ge=1, le=200)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    temperature: float = 0.0
    timeout_seconds: float = 45.0


class TeacherEmailMessage(BaseModel):
    """Raw parsed email message retrieved from Gmail."""

    message_id: str
    gmail_uid: str = ""
    sender_name: str = ""
    sender_email: str
    subject: str = ""
    received_at: str  # ISO-8601 UTC
    body_text: str = ""


class ExtractedEmailAssignment(BaseModel):
    """Single actionable assignment, deadline, or grade update extracted from an email."""

    action_type: Literal[
        "new_assignment",
        "due_date_change",
        "grade_update",
        "test_or_quiz",
        "extra_credit",
        "general_update",
    ]
    course_name: str = Field(
        description="Course name matched to the student's known courses when possible."
    )
    title: str = Field(description="Concise assignment, quiz, or update title.")
    due_date: str | None = Field(
        default=None,
        description="Due date or exam date in YYYY-MM-DD format if explicitly stated, else null.",
    )
    summary: str = Field(
        description="1-sentence actionable summary for parent/student."
    )
    urgency: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"] = "MEDIUM"
    student_name_mentioned: str | None = None


class TeacherEmailAnalysis(BaseModel):
    """Structured Gemini extraction output for one teacher email."""

    is_academic_relevant: bool = Field(
        description="True if the email contains homework, due-date changes, tests/quizzes, grades, or classwork updates."
    )
    course_name: str | None = None
    summary: str = ""
    extracted_items: list[ExtractedEmailAssignment] = Field(default_factory=list)


class ProcessedTeacherEmail(BaseModel):
    """Persisted teacher email record combining headers and Gemini analysis."""

    message_id: str
    student_id: str
    sender_name: str = ""
    sender_email: str
    subject: str = ""
    received_at: str
    course_name: str | None = None
    summary: str = ""
    is_academic_relevant: bool = False
    extracted_items: list[ExtractedEmailAssignment] = Field(default_factory=list)
    captured_at: str

    def to_sheet_row(self) -> list[Any]:
        items_str = "; ".join(
            f"[{i.action_type}] {i.title}" + (f" (due {i.due_date})" if i.due_date else "")
            for i in self.extracted_items
        )
        teacher = (
            f"{self.sender_name} <{self.sender_email}>"
            if self.sender_name
            else self.sender_email
        )
        return [
            self.received_at,
            teacher,
            self.course_name or "",
            self.subject,
            self.summary,
            items_str,
        ]


# ==============================================================================
# MIME / Email Parsing Helpers
# ==============================================================================


def _decode_mime_header(raw_val: str | None) -> str:
    if not raw_val:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(raw_val):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_body_text(msg: Message, max_chars: int = 6000) -> str:
    """Extract clean plain text from a MIME email (preferring text/plain, falling back to stripped HTML)."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            content_disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in content_disp:
                continue
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    if plain_parts:
        text = "\n".join(plain_parts)
    elif html_parts:
        raw_html = "\n".join(html_parts)
        if BeautifulSoup is not None:
            soup = BeautifulSoup(raw_html, "html.parser")
            for tag in soup(["script", "style"]):
                tag.decompose()
            text = soup.get_text("\n", strip=True)
        else:
            text = re.sub(r"<[^>]+>", " ", raw_html)
    else:
        text = ""

    # Collapse excessive blank lines and cap length for LLM efficiency
    cleaned = re.sub(r"\n{3,}", "\n\n", text).strip()
    return cleaned[:max_chars]


def parse_raw_email_bytes(raw_bytes: bytes, gmail_uid: str = "") -> TeacherEmailMessage:
    """Parse raw RFC 822 email bytes into a TeacherEmailMessage."""
    msg = email.message_from_bytes(raw_bytes)
    sender_name, sender_email = parseaddr(_decode_mime_header(msg.get("From")))
    subject = _decode_mime_header(msg.get("Subject"))
    message_id = (msg.get("Message-ID") or "").strip()
    if not message_id:
        digest = hashlib.sha256(raw_bytes[:2048]).hexdigest()[:16]
        message_id = f"<generated-{digest}@local>"

    date_hdr = msg.get("Date")
    received_dt: datetime
    if date_hdr:
        try:
            parsed_dt = parsedate_to_datetime(date_hdr)
            received_dt = (
                parsed_dt.astimezone(timezone.utc)
                if parsed_dt.tzinfo
                else parsed_dt.replace(tzinfo=timezone.utc)
            )
        except Exception:
            received_dt = datetime.now(timezone.utc)
    else:
        received_dt = datetime.now(timezone.utc)

    return TeacherEmailMessage(
        message_id=message_id,
        gmail_uid=gmail_uid,
        sender_name=sender_name.strip(),
        sender_email=sender_email.strip().lower(),
        subject=subject,
        received_at=received_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        body_text=_extract_body_text(msg),
    )


def _sender_matches_filter(
    sender_email: str,
    allowed_domains: list[str],
    allowed_senders: list[str],
) -> bool:
    """Return True if sender matches explicit allowlist or allowed school domains."""
    email_lower = sender_email.strip().lower()
    if not email_lower or "@" not in email_lower:
        return False
    if not allowed_domains and not allowed_senders:
        return True
    if any(email_lower == s.strip().lower() for s in allowed_senders if s.strip()):
        return True
    domain = email_lower.rsplit("@", 1)[1]
    return any(
        domain == d.strip().lower().lstrip("@")
        or domain.endswith("." + d.strip().lower().lstrip("@"))
        for d in allowed_domains
        if d.strip()
    )


_EMAIL_SYSTEM_PROMPT = """\
You analyze school teacher emails sent to parents/students and extract structured academic updates
for integration with Canvas LMS and Follett Aspen SIS tracking.

Identify:
- New assignments, projects, or homework announced by email
- Due-date extensions or deadline changes
- Upcoming tests, quizzes, or exams
- Grade/missing-work updates or extra credit opportunities
- Ignore purely administrative/PTA/lunch/bus newsletters (set is_academic_relevant=false).

Rules:
- Map course_name to one of the student's known_courses whenever the teacher or subject clearly matches.
- Resolve relative dates (like "this Friday" or "tomorrow") into YYYY-MM-DD using the email's received_at date.
- Keep summaries crisp (1 sentence).
"""


# ==============================================================================
# Gmail Teacher Listener & Analyzer
# ==============================================================================


class GmailTeacherListener:
    """Polls Gmail over IMAP (read-only) for teacher emails and extracts actionable updates via Gemini."""

    def __init__(
        self,
        config: GmailListenerConfig,
        analyzer: Callable[[TeacherEmailMessage, list[str], str], TeacherEmailAnalysis]
        | None = None,
    ) -> None:
        self.config = config
        self._custom_analyzer = analyzer

    def fetch_teacher_emails(
        self,
        seen_message_ids: set[str] | None = None,
    ) -> list[TeacherEmailMessage]:
        """Connect to Gmail IMAP (read-only) and return unseen emails from allowed teachers/domains."""
        if not self.config.enabled:
            return []
        if not self.config.username or not self.config.app_password:
            logger.warning(
                "Gmail listener is enabled but GMAIL_USERNAME / GMAIL_APP_PASSWORD is missing; skipping."
            )
            return []

        seen = seen_message_ids or set()
        since_str = (
            datetime.now(timezone.utc) - timedelta(days=self.config.lookback_days)
        ).strftime("%d-%b-%Y")

        messages: list[TeacherEmailMessage] = []
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = imaplib.IMAP4_SSL(self.config.imap_host, self.config.imap_port)
            conn.login(self.config.username, self.config.app_password)
            status, _ = conn.select(self.config.mailbox, readonly=True)
            if status != "OK":
                logger.warning("Failed to select Gmail mailbox '%s'", self.config.mailbox)
                return []

            status, data = conn.uid("search", None, f"(SINCE {since_str})")
            if status != "OK" or not data or not data[0]:
                return []

            uids = data[0].decode("ascii", errors="ignore").split()
            # Process most recent messages first, capped by max_messages
            for uid in reversed(uids[-self.config.max_messages :]):
                fetch_status, msg_data = conn.uid("fetch", uid, "(RFC822)")
                if fetch_status != "OK" or not msg_data:
                    continue
                raw_bytes = next(
                    (part[1] for part in msg_data if isinstance(part, tuple) and isinstance(part[1], bytes)),
                    None,
                )
                if not raw_bytes:
                    continue

                parsed = parse_raw_email_bytes(raw_bytes, gmail_uid=uid)
                if parsed.message_id in seen:
                    continue
                if not _sender_matches_filter(
                    parsed.sender_email,
                    self.config.allowed_sender_domains,
                    self.config.allowed_senders,
                ):
                    continue
                messages.append(parsed)

            logger.info(
                "Gmail listener fetched %d unseen teacher email(s) from '%s'",
                len(messages),
                self.config.mailbox,
            )
            return messages
        except Exception as exc:
            logger.error("Gmail IMAP fetch failed (graceful fallback): %s", exc)
            return []
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    def _heuristic_analyze(
        self,
        msg: TeacherEmailMessage,
        known_courses: list[str],
    ) -> TeacherEmailAnalysis:
        """Lightweight keyword fallback when Gemini API key is unavailable."""
        combined = f"{msg.subject}\n{msg.body_text}".lower()
        keywords = (
            "assignment",
            "homework",
            "quiz",
            "test",
            "exam",
            "project",
            "due",
            "missing",
            "grade",
            "extra credit",
        )
        relevant = any(kw in combined for kw in keywords)
        if not relevant:
            return TeacherEmailAnalysis(is_academic_relevant=False, summary=msg.subject)

        matched_course = next(
            (c for c in known_courses if c.lower() in combined),
            "Teacher Update",
        )
        return TeacherEmailAnalysis(
            is_academic_relevant=True,
            course_name=matched_course,
            summary=msg.subject or "Teacher academic update",
            extracted_items=[
                ExtractedEmailAssignment(
                    action_type="general_update",
                    course_name=matched_course,
                    title=msg.subject or "Teacher Email Update",
                    due_date=None,
                    summary=msg.subject or "See teacher email for details.",
                    urgency="MEDIUM",
                )
            ],
        )

    def analyze_email(
        self,
        msg: TeacherEmailMessage,
        known_courses: list[str],
        student_name: str,
    ) -> TeacherEmailAnalysis:
        """Analyze a teacher email with Gemini structured output (or heuristic fallback)."""
        if self._custom_analyzer is not None:
            return self._custom_analyzer(msg, known_courses, student_name)

        if not self.config.gemini_api_key:
            return self._heuristic_analyze(msg, known_courses)

        user_payload = json.dumps(
            {
                "student_name": student_name,
                "known_courses": known_courses,
                "email": {
                    "sender_name": msg.sender_name,
                    "sender_email": msg.sender_email,
                    "subject": msg.subject,
                    "received_at": msg.received_at,
                    "body_text": msg.body_text,
                },
            },
            ensure_ascii=False,
        )

        try:
            if google_genai is not None and google_genai_types is not None:
                client = google_genai.Client(api_key=self.config.gemini_api_key)
                response = client.models.generate_content(
                    model=self.config.gemini_model,
                    contents=user_payload,
                    config=google_genai_types.GenerateContentConfig(
                        system_instruction=_EMAIL_SYSTEM_PROMPT,
                        temperature=self.config.temperature,
                        response_mime_type="application/json",
                        response_schema=TeacherEmailAnalysis,
                    ),
                )
                if getattr(response, "parsed", None) is not None:
                    parsed = response.parsed
                    if isinstance(parsed, TeacherEmailAnalysis):
                        return parsed
                    return TeacherEmailAnalysis.model_validate(parsed)
                raw_text = (response.text or "").strip()
                if raw_text:
                    return TeacherEmailAnalysis.model_validate_json(raw_text)

            if OpenAI is not None:
                client = OpenAI(
                    api_key=self.config.gemini_api_key,
                    base_url=GEMINI_OPENAI_COMPAT_BASE_URL,
                    timeout=self.config.timeout_seconds,
                )
                completion = client.beta.chat.completions.parse(
                    model=self.config.gemini_model,
                    temperature=self.config.temperature,
                    messages=[
                        {"role": "system", "content": _EMAIL_SYSTEM_PROMPT},
                        {"role": "user", "content": user_payload},
                    ],
                    response_format=TeacherEmailAnalysis,
                )
                parsed = completion.choices[0].message.parsed
                if isinstance(parsed, TeacherEmailAnalysis):
                    return parsed
        except Exception as exc:
            logger.warning(
                "Gemini email analysis failed for '%s' (using heuristic fallback): %s",
                msg.subject,
                exc,
            )

        return self._heuristic_analyze(msg, known_courses)

    def process_emails_for_student(
        self,
        student_id: str,
        student_name: str,
        known_courses: list[str],
        seen_message_ids: set[str] | None = None,
        messages_override: list[TeacherEmailMessage] | None = None,
    ) -> tuple[list[ProcessedTeacherEmail], list[UnifiedAssignment]]:
        """
        Fetch unseen teacher emails, extract structured updates via Gemini, and return:
        - list of ProcessedTeacherEmail records for DB & Google Sheets persistence
        - list of UnifiedAssignment records (source="email") for pipeline integration
        """
        raw_messages = (
            messages_override
            if messages_override is not None
            else self.fetch_teacher_emails(seen_message_ids=seen_message_ids)
        )
        if not raw_messages:
            return [], []

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        processed_emails: list[ProcessedTeacherEmail] = []
        email_assignments: list[UnifiedAssignment] = []

        for msg in raw_messages:
            analysis = self.analyze_email(msg, known_courses, student_name)
            proc = ProcessedTeacherEmail(
                message_id=msg.message_id,
                student_id=student_id,
                sender_name=msg.sender_name,
                sender_email=msg.sender_email,
                subject=msg.subject,
                received_at=msg.received_at,
                course_name=analysis.course_name,
                summary=analysis.summary,
                is_academic_relevant=analysis.is_academic_relevant,
                extracted_items=analysis.extracted_items,
                captured_at=now_iso,
            )
            processed_emails.append(proc)

            if not analysis.is_academic_relevant:
                continue

            for idx, item in enumerate(analysis.extracted_items):
                if item.action_type == "general_update" and not item.due_date:
                    continue
                # Skip if email explicitly targets a different sibling
                if (
                    item.student_name_mentioned
                    and student_name.lower() not in item.student_name_mentioned.lower()
                    and item.student_name_mentioned.lower() not in student_name.lower()
                ):
                    continue

                uid_hash = hashlib.sha256(
                    f"{msg.message_id}::{idx}::{item.title}".encode("utf-8")
                ).hexdigest()[:12]
                start_date = msg.received_at[:10]
                due_date = item.due_date or start_date
                status_map = {
                    "new_assignment": "Upcoming",
                    "test_or_quiz": "Upcoming",
                    "due_date_change": "Upcoming",
                    "extra_credit": "Upcoming",
                    "grade_update": "Teacher Update",
                    "general_update": "Teacher Update",
                }
                email_assignments.append(
                    UnifiedAssignment(
                        uid=f"email_{uid_hash}",
                        course=item.course_name or analysis.course_name or "Teacher Email",
                        name=item.title,
                        start_date=start_date,
                        due_date=due_date,
                        status=status_map.get(item.action_type, "Upcoming"),
                        source="email",
                        urgency_tier=item.urgency,
                        rationale=f"Teacher email ({msg.sender_email}): {item.summary}",
                    )
                )

        return processed_emails, email_assignments
