"""Gemini-powered holistic course-level reconciliation between Canvas LMS and Follett Aspen SIS."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field

from canvas_tracker.aspen_scraper import AspenAssignmentRecord
from canvas_tracker.reconciler import (
    AssignmentReconciler,
    CanvasAssignmentRecord,
    ReconciliationResult,
    _normalize_course_name,
)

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
# Configuration & Structured Output Schemas
# ==============================================================================


class GeminiReconcilerConfig(BaseModel):
    """Configuration for Gemini-assisted course-level dataset reconciliation."""

    enabled: bool = False
    api_key: str = ""
    model: str = "gemini-3.5-flash-lite"
    temperature: float = 0.0
    timeout_seconds: float = 45.0
    min_confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    max_date_gap_days: int = Field(default=21, ge=0)
    use_cache: bool = True


class GeminiCourseMatch(BaseModel):
    """Single 1-to-1 Canvas <-> Aspen match proposed by Gemini."""

    canvas_id: str = Field(description="Exact canvas_id from the unmatched Canvas list.")
    aspen_index: str = Field(description="Exact aspen_index from the unmatched Aspen list.")
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description="Confidence from 0.0 to 1.0 that both records represent the exact same assignment.",
    )
    reasoning: str = Field(
        description="Brief 1-sentence explanation citing title, date, points, or category evidence."
    )


class GeminiCourseReconciliationResponse(BaseModel):
    """Structured batch response returned by Gemini for one course."""

    matches: list[GeminiCourseMatch] = Field(default_factory=list)


# ==============================================================================
# Helpers
# ==============================================================================


def _parse_ymd(date_str: str | None) -> datetime | None:
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _date_gap_within_limit(
    canvas_due: str | None,
    aspen_due: str | None,
    max_days: int,
) -> bool:
    """Guardrail preventing cross-quarter false matches when both due dates exist."""
    c_dt = _parse_ymd(canvas_due)
    a_dt = _parse_ymd(aspen_due)
    if c_dt is None or a_dt is None:
        return True
    return abs((c_dt - a_dt).days) <= max_days


def _aspen_fingerprint(a_rec: AspenAssignmentRecord) -> str:
    """Stable key for caching an Aspen assignment across daily runs."""
    course = _normalize_course_name(a_rec.canonical_course_name or a_rec.aspen_course_name)
    title = " ".join(a_rec.title.strip().lower().split())
    due = (a_rec.due_date or "").strip()
    return f"{course}||{title}||{due}"


_SYSTEM_PROMPT = """\
You reconcile school assignments between two systems for the same course:
1. Canvas LMS (where teachers post assignments, sometimes with CamelCase, module prefixes like '0.00' or 'M2.1:', or school year tags like '26-27').
2. Follett Aspen SIS (the official gradebook, where teachers frequently abbreviate titles, omit prefixes, or enter due dates 1 to 14 days earlier/later than Canvas).

Given all remaining unmatched Canvas items and unmatched Aspen items for ONE course, identify ONLY genuine 1-to-1 matches that refer to the exact same coursework assignment.

Matching signals to weigh together:
- Semantic title equivalence (abbreviations like 'ZZ' = 'Zig Zag', 'Sorter' = 'Sorting Project', 'CW' = 'Classwork', 'HW' = 'Homework', 'Ch' = 'Chapter', 'Mod' = 'Module', 'WS' = 'Worksheet').
- Proximity of due dates (teachers often shift due dates by several days between Canvas and Aspen).
- Matching points_possible vs Aspen score_max (e.g. both 25.0 pts, or matching earned score).
- Matching category/assignment group.

Rules:
- Each canvas_id and each aspen_index may appear AT MOST ONCE in matches.
- Do NOT force matches for unrelated items (e.g., offline in-class participation or benchmark exams that genuinely exist only in Aspen).
- Return an empty matches list if no confident matches exist.
"""


# ==============================================================================
# Gemini Course-Level Dataset Reconciler
# ==============================================================================


class GeminiDatasetReconciler:
    """
    Improves Canvas <-> Aspen integration by sending remaining unmatched records
    per course to Gemini for holistic semantic 1-to-1 matching, with persistent caching
    and strict 1-to-1 + date-gap validation.
    """

    def __init__(
        self,
        config: GeminiReconcilerConfig,
        cache_path: Path | None = None,
        course_matcher: Callable[
            [str, list[dict[str, Any]], list[dict[str, Any]]],
            GeminiCourseReconciliationResponse,
        ]
        | None = None,
    ) -> None:
        self.config = config
        self.cache_path = cache_path
        self._custom_course_matcher = course_matcher
        self._cache: dict[str, dict[str, Any]] = {}
        if self.config.use_cache and self.cache_path and self.cache_path.exists():
            self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_path:
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._cache = raw
        except Exception as exc:
            logger.warning("Failed to load Gemini match cache from %s: %s", self.cache_path, exc)
            self._cache = {}

    def _save_cache(self) -> None:
        if not self.config.use_cache or not self.cache_path:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps(self._cache, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Failed to persist Gemini match cache to %s: %s", self.cache_path, exc)

    def _call_gemini_for_course(
        self,
        course_name: str,
        canvas_items: list[dict[str, Any]],
        aspen_items: list[dict[str, Any]],
    ) -> GeminiCourseReconciliationResponse:
        """Invoke Gemini with Pydantic structured output (native google-genai SDK with OpenAI-compat fallback)."""
        if self._custom_course_matcher is not None:
            return self._custom_course_matcher(course_name, canvas_items, aspen_items)

        user_payload = json.dumps(
            {
                "course": course_name,
                "unmatched_canvas": canvas_items,
                "unmatched_aspen": aspen_items,
            },
            ensure_ascii=False,
        )

        # 1. Preferred: official google-genai SDK with native structured JSON output
        if google_genai is not None and google_genai_types is not None:
            client = google_genai.Client(api_key=self.config.api_key)
            response = client.models.generate_content(
                model=self.config.model,
                contents=user_payload,
                config=google_genai_types.GenerateContentConfig(
                    system_instruction=_SYSTEM_PROMPT,
                    temperature=self.config.temperature,
                    response_mime_type="application/json",
                    response_schema=GeminiCourseReconciliationResponse,
                ),
            )
            if getattr(response, "parsed", None) is not None:
                parsed = response.parsed
                if isinstance(parsed, GeminiCourseReconciliationResponse):
                    return parsed
                return GeminiCourseReconciliationResponse.model_validate(parsed)
            raw_text = (response.text or "").strip()
            if not raw_text:
                return GeminiCourseReconciliationResponse()
            return GeminiCourseReconciliationResponse.model_validate_json(raw_text)

        # 2. Fallback: Gemini OpenAI-compatible endpoint via installed openai package
        if OpenAI is not None:
            client = OpenAI(
                api_key=self.config.api_key,
                base_url=GEMINI_OPENAI_COMPAT_BASE_URL,
                timeout=self.config.timeout_seconds,
            )
            completion = client.beta.chat.completions.parse(
                model=self.config.model,
                temperature=self.config.temperature,
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": user_payload},
                ],
                response_format=GeminiCourseReconciliationResponse,
            )
            parsed = completion.choices[0].message.parsed
            if isinstance(parsed, GeminiCourseReconciliationResponse):
                return parsed
            return GeminiCourseReconciliationResponse()

        raise RuntimeError(
            "Neither 'google-genai' nor 'openai' package is installed for Gemini reconciliation."
        )

    def reconcile_unmatched(
        self,
        reconciler: AssignmentReconciler,
        result: ReconciliationResult,
    ) -> ReconciliationResult:
        """
        Group remaining unmatched Canvas & Aspen records by course, match them with Gemini
        (reusing cached matches when available), validate 1-to-1 constraints, and merge.
        """
        if not self.config.enabled:
            return result
        if not self.config.api_key and self._custom_course_matcher is None:
            logger.warning(
                "Gemini reconciler is enabled but GEMINI_API_KEY is empty; skipping Gemini pass."
            )
            return result
        if not result.unmatched_canvas_map or not result.unmatched_aspen_map:
            return result

        # Group unmatched Canvas & Aspen records by normalized course name
        canvas_by_course: dict[str, dict[str, CanvasAssignmentRecord]] = defaultdict(dict)
        aspen_by_course: dict[str, dict[str, AspenAssignmentRecord]] = defaultdict(dict)

        for c_id, c_rec in result.unmatched_canvas_map.items():
            canvas_by_course[_normalize_course_name(c_rec.course_name)][str(c_id)] = c_rec

        for a_idx, a_rec in result.unmatched_aspen_map.items():
            course_key = _normalize_course_name(
                a_rec.canonical_course_name or a_rec.aspen_course_name
            )
            aspen_by_course[course_key][str(a_idx)] = a_rec

        confirmed_pairs: list[tuple[str, str, float, str]] = []
        cache_dirty = False

        for course_key, c_map in sorted(canvas_by_course.items()):
            a_map = aspen_by_course.get(course_key)
            if not a_map:
                continue

            used_canvas: set[str] = set()
            used_aspen: set[str] = set()

            # Step 1: Apply cached matches for this course first
            if self.config.use_cache and self._cache:
                aspen_by_fp = {
                    _aspen_fingerprint(a_rec): a_idx for a_idx, a_rec in a_map.items()
                }
                for c_id, c_rec in c_map.items():
                    cached = self._cache.get(f"canvas:{c_id}")
                    if not cached:
                        continue
                    a_fp = cached.get("aspen_fingerprint")
                    a_idx = aspen_by_fp.get(a_fp) if a_fp else None
                    if not a_idx or a_idx in used_aspen:
                        continue
                    conf = float(cached.get("confidence", 0.0))
                    if conf < self.config.min_confidence:
                        continue
                    a_rec = a_map[a_idx]
                    if not _date_gap_within_limit(
                        c_rec.due_date, a_rec.due_date, self.config.max_date_gap_days
                    ):
                        continue
                    used_canvas.add(c_id)
                    used_aspen.add(a_idx)
                    confirmed_pairs.append(
                        (
                            c_id,
                            a_idx,
                            round(conf * 100.0, 1),
                            str(cached.get("reasoning") or "Cached Gemini match"),
                        )
                    )

            # Step 2: Query Gemini for remaining unmatched items in this course
            rem_canvas = {cid: rec for cid, rec in c_map.items() if cid not in used_canvas}
            rem_aspen = {aid: rec for aid, rec in a_map.items() if aid not in used_aspen}
            if not rem_canvas or not rem_aspen:
                continue

            canvas_payload = [
                {
                    "canvas_id": cid,
                    "title": rec.title,
                    "due_date": rec.due_date,
                    "points_possible": rec.points_possible,
                    "canvas_score": rec.canvas_score,
                    "category": rec.assignment_group_name,
                    "status": rec.status,
                }
                for cid, rec in rem_canvas.items()
            ]
            aspen_payload = [
                {
                    "aspen_index": aid,
                    "title": rec.title,
                    "assigned_date": rec.assigned_date,
                    "due_date": rec.due_date,
                    "score_raw": rec.score_raw,
                    "score_max": rec.score_max,
                    "category": rec.category,
                    "status_flag": rec.status_flag,
                }
                for aid, rec in rem_aspen.items()
            ]

            try:
                response = self._call_gemini_for_course(
                    course_key, canvas_payload, aspen_payload
                )
            except Exception as exc:
                logger.warning(
                    "Gemini reconciliation failed for course '%s' (model=%s, graceful fallback): %s",
                    course_key,
                    self.config.model,
                    exc,
                )
                continue

            # Step 3: Validate proposed matches (highest confidence first, strict 1-to-1 + date guardrail)
            sorted_matches = sorted(
                response.matches, key=lambda m: m.confidence, reverse=True
            )
            course_matched = 0
            for match in sorted_matches:
                c_id = str(match.canvas_id)
                a_idx = str(match.aspen_index)
                if match.confidence < self.config.min_confidence:
                    continue
                if c_id not in rem_canvas or a_idx not in rem_aspen:
                    continue
                if c_id in used_canvas or a_idx in used_aspen:
                    continue

                c_rec = rem_canvas[c_id]
                a_rec = rem_aspen[a_idx]
                if not _date_gap_within_limit(
                    c_rec.due_date, a_rec.due_date, self.config.max_date_gap_days
                ):
                    logger.debug(
                        "Rejected Gemini match (%s <-> %s) due to date gap > %d days (%s vs %s)",
                        c_rec.title,
                        a_rec.title,
                        self.config.max_date_gap_days,
                        c_rec.due_date,
                        a_rec.due_date,
                    )
                    continue

                used_canvas.add(c_id)
                used_aspen.add(a_idx)
                course_matched += 1
                confirmed_pairs.append(
                    (
                        c_id,
                        a_idx,
                        round(match.confidence * 100.0, 1),
                        match.reasoning,
                    )
                )

                if self.config.use_cache:
                    self._cache[f"canvas:{c_id}"] = {
                        "aspen_fingerprint": _aspen_fingerprint(a_rec),
                        "confidence": round(match.confidence, 3),
                        "reasoning": match.reasoning,
                    }
                    cache_dirty = True

            if course_matched:
                logger.info(
                    "Gemini matched %d additional assignment(s) in course '%s'",
                    course_matched,
                    course_key,
                )

        if cache_dirty:
            self._save_cache()

        return reconciler.apply_gemini_matches(result, confirmed_pairs)
