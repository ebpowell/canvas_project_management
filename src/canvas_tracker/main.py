"""Command-line interface and daily daemon entrypoint for Canvas Tracker."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from dotenv import load_dotenv

from canvas_tracker.config import AppSettings
from canvas_tracker.sync import run_pipeline


def setup_logging(log_level: str) -> None:
    """Configure structured logging format."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format='{"timestamp": "%(asctime)s", "level": "%(levelname)s", "module": "%(name)s", "message": "%(message)s"}',
        datefmt="%Y-%m-%dT%H:%M:%S",
    )


def run_scheduler(
    settings: AppSettings,
    interval_minutes: int = 60,
    schedule_hhmm: str | None = None,
) -> None:
    """
    Container daemon loop with graceful SIGTERM/SIGINT shutdown:
    1. Executes a complete full sync on container/service startup.
    2. Runs periodic diff-only syncs every `interval_minutes` (default 60 = hourly),
       or a daily sync at `schedule_hhmm` if --schedule is explicitly specified.
    """
    logger = logging.getLogger("canvas_tracker.scheduler")
    stop_requested = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        logger.info("Received signal %s; shutting down scheduler cleanly.", signum)
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # 1. Complete full sync on container startup
    logger.info("Performing complete initial synchronization on startup...")
    try:
        run_pipeline(settings=settings, dry_run=False, changes_only=False)
    except Exception as exc:
        logger.exception("Initial startup sync failed: %s", exc)

    if schedule_hhmm:
        last_run_date: str | None = None
        logger.info("Scheduler active; daily sync scheduled at %s local time", schedule_hhmm)
        while not stop_requested:
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            current_hhmm = now.strftime("%H:%M")

            if current_hhmm == schedule_hhmm and last_run_date != today_str:
                last_run_date = today_str
                logger.info("Triggering scheduled run for %s at %s", today_str, current_hhmm)
                try:
                    run_pipeline(settings=settings, dry_run=False, changes_only=False)
                except Exception as exc:
                    logger.exception("Scheduled sync failed: %s", exc)

            time.sleep(5)
        return

    # 2. Periodic diff-only sync loop (default: hourly)
    interval_seconds = max(60, interval_minutes * 60)
    logger.info(
        "Daemon active; running diff-only sync every %d minute(s).",
        interval_minutes,
    )
    next_run_monotonic = time.monotonic() + interval_seconds

    while not stop_requested:
        if time.monotonic() >= next_run_monotonic:
            logger.info("Triggering periodic diff-only sync (interval=%dm)...", interval_minutes)
            try:
                run_pipeline(settings=settings, dry_run=False, changes_only=True)
            except Exception as exc:
                logger.exception("Periodic diff sync failed: %s", exc)
            next_run_monotonic = time.monotonic() + interval_seconds

        time.sleep(5)


def main() -> None:
    """CLI entrypoint supporting --run-now, --schedule, and --dry-run flags."""
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Canvas + Aspen Academic Tracker & Home Assistant Sync"
    )
    parser.add_argument(
        "--run-now",
        action="store_true",
        help="Run sync pipeline immediately and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Execute scraping, normalization, and reconciliation without external Google Sheets / MQTT sync",
    )
    parser.add_argument(
        "--changes-only",
        action="store_true",
        help="Only push external updates (Google Sheets / MQTT) when new or changed assignment fields are detected",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to students.yaml configuration file",
    )
    parser.add_argument(
        "--schedule",
        type=str,
        default=None,
        help="Optional daily run time in HH:MM format (overrides hourly diff interval)",
    )
    parser.add_argument(
        "--interval-minutes",
        type=int,
        default=None,
        help="Interval in minutes for periodic diff-only syncs in daemon mode (default: 60)",
    )

    args = parser.parse_args()

    settings = AppSettings()
    if args.config:
        settings.config_path = args.config

    setup_logging(os.getenv("LOG_LEVEL", settings.log_level))
    logger = logging.getLogger("canvas_tracker.main")

    if args.run_now or args.dry_run:
        logger.info(
            "Executing immediate run (dry_run=%s, changes_only=%s, config=%s)...",
            args.dry_run,
            args.changes_only,
            settings.config_path,
        )
        run_pipeline(settings=settings, dry_run=args.dry_run, changes_only=args.changes_only)
        sys.exit(0)

    # Daemon mode: full sync on startup + hourly diff sync (or explicit --schedule HH:MM)
    interval_minutes = (
        args.interval_minutes
        if args.interval_minutes is not None
        else int(os.getenv("SYNC_INTERVAL_MINUTES", "60"))
    )
    logger.info(
        "Starting Canvas Tracker daemon (startup full sync + %s, config=%s)...",
        f"daily at {args.schedule}" if args.schedule else f"diff sync every {interval_minutes}m",
        settings.config_path,
    )
    run_scheduler(settings, interval_minutes=interval_minutes, schedule_hhmm=args.schedule)


if __name__ == "__main__":
    main()
