# Canvas Project Management

Canvas Project Management is a consolidated Python homelab pipeline for collecting student assignments from Canvas LMS and Follett Aspen SIS, reconciling gradebook records with fuzzy matching, calculating risk and urgency scores, syncing to Google Sheets, and publishing rich entity and attribute states to Home Assistant through MQTT.

## Features

- **Multi-Source Extraction**:
  - **Canvas LMS**: Assignment extraction via `jdansak/Canvas-Scraper` Go CLI with a paginated direct Canvas REST API fallback that pulls `submission` status, scores/grades, assignment group weights, lock dates, and submission timeliness (`is_late`, `seconds_late`, `points_deducted`).
  - **Follett Aspen SIS**: Fault-isolated Playwright headless browser automation for Knox County's Angular login and multi-child Family Portal (`selectedStudentOid` switcher, `Assignments` gradebook parsing).
  - **Gmail Teacher-Email Gateway**: Read-only IMAP listener (`imap.gmail.com:993`) that polls teacher emails filtered by school domain (`GMAIL_SENDER_DOMAINS`) or explicit sender allowlist, deduplicates by `Message-ID`, and uses Gemini to extract new assignments, due-date changes, quizzes/tests, and extra credit into the unified pipeline (`source="email"`).
- **Two-Stage Reconciliation (Fuzzy + Gemini)**:
  - Automatic course-name prefix normalization (`2026-2027.FY ...: ALGEBRA 1` → `ALGEBRA 1`) and fuzzy title/date-window matching.
  - **Gemini Course-Level Semantic Reconciliation** (`gemini-3.5-flash-lite`) over remaining unmatched Canvas & Aspen items per course with strict 1-to-1 enforcement, date-gap guardrails, and persistent match caching (`data/gemini_match_cache_<student>.json`).
  - Official Aspen gradebook status reconciliation (`Graded`, `Low Grade`, `Missing`, `Excused`) while preserving Canvas late-submission timeliness separately.
- **Lifecycle Timestamps, Change Auditing & `--changes-only` Mode**:
  - Persists raw Canvas & Aspen pulls, `first_seen_at` / `last_seen_at` / `last_changed_at` timestamps, and an append-only field-level change log to **PostgreSQL** (schema `canvas_aspen`) or local **SQLite** (`data/canvas_tracker.db`).
  - Supports `--changes-only` diff syncs (used by the container's hourly daemon) to write `data/changes_<student>.json` and skip redundant external Sheets/MQTT updates when nothing changed.
- **Decision Engine & Agentic LLM Hooks**:
  - Multi-tier risk scoring (`CRITICAL`, `HIGH`, `MEDIUM`, `LOW`) and recommended actions.
  - Supports both **Google Gemini** (`LLM_PROVIDER=gemini`) and local **Ollama / OpenAI-compatible** endpoints for Aspen discrepancy teacher inquiry drafts and daily briefings.
- **Multi-Destination Synchronization**:
  - **Google Sheets**: Updates `Raw_Data_<Student>` (18 columns including `Category`, `Canvas Score`, `Canvas Grade`, `Submitted At`, `Lock Date`, `Timeliness`, `First Seen`, `Last Changed`), `Discrepancies_<Student>`, `Aspen_Data_<Student>`, `Changes_<Student>` (field-level audit log, excluding noisy `seconds_late` ticks), and `Teacher_Emails_<Student>`.
  - **Home Assistant (MQTT)**: Publishes MQTT Discovery sensors powering the full-width **Plotly Graph Card** Gantt dashboard (`homeassistant/Student Academic Tracker.yaml`) with class subheaders, color key, Aspen discrepancy alerts, Gemini daily briefing, and Missing/Upcoming action queue.
  - **PostgreSQL (`canvas_aspen`) & Disk Snapshots**: Writes `raw_canvas_records`, `raw_aspen_records`, `assignment_snapshots`, `assignment_changes`, `teacher_emails`, and `sync_runs` plus JSON snapshots (`state_<student>.json`, `changes_<student>.json`).

---

## Architecture & Pipeline Flow

```text
students.yaml + .env
         │
         ▼
  main.py (Startup Full Sync + Hourly Diff Daemon)
         │
         ▼
  sync.run_pipeline
         │
   ┌─────┴─────────────────────┬─────────────────────────┐
   ▼                           ▼                         ▼
Stage 1: Canvas Scraper   Stage 2: Aspen Scraper    Stage 4b: Gmail Listener
(Go CLI + REST API)       (Playwright Family/SIS)   (IMAP + Gemini Extractor)
   │                           │                         │
   └─────────────┬─────────────┘                         │
                 ▼                                       │
   Stage 3: Fuzzy + Stage 3b: Gemini Reconciler          │
   (Course-Level Semantic Matching + Match Cache)        │
                 │                                       │
                 └───────────────────┬───────────────────┘
                                     ▼
                  Stage 5: Decision Engine + LLM Briefing
                  Stage 5b: Postgres (canvas_aspen) / SQLite
                            History & Field-Level Change Diff
                                     │
                                     ▼
                       Stage 6: Multi-Output Export
   ┌───────────────────┼───────────────────┬───────────────────┐
   ▼                   ▼                   ▼                   ▼
Postgres / JSON    Google Sheets       Google Sheets      Home Assistant
(canvas_aspen.*    (Raw_Data 18-col,   (Changes &         (MQTT Discovery +
 & changes.json)    Discrepancies,      Teacher_Emails)    Plotly Gantt)
                    Aspen_Data)
```

---

## Project Layout

```text
canvas_project_management/
├── src/canvas_tracker/
│   ├── __init__.py             # Package metadata
│   ├── main.py                 # CLI entrypoint, startup full sync & hourly diff daemon
│   ├── sync.py                 # Multi-stage pipeline orchestrator (--changes-only aware)
│   ├── config.py               # Dual v1/v2 Pydantic models & YAML/.env loaders
│   ├── reconciler.py           # Course normalization, fuzzy matcher & UnifiedAssignment
│   ├── gemini_reconciler.py    # Gemini course-level semantic matcher & persistent cache
│   ├── gmail_listener.py       # Headless Gmail IMAP listener & Gemini email extractor
│   ├── history_store.py        # PostgreSQL (canvas_aspen) & SQLite change-tracking store
│   ├── decision_engine.py      # Rule-based risk scoring and urgency tiering
│   ├── hooks.py                # Re-export bridge for decision, Gemini, and LLM hooks
│   ├── llm_agent.py            # Gemini / Ollama / OpenAI briefing & inquiry draft hook
│   ├── scraper.py              # Canvas Go CLI wrapper + paginated REST API client
│   ├── aspen_scraper.py        # Playwright Follett Aspen SIS gradebook scraper
│   ├── sheets_client.py        # Google Sheets sync (Raw, Discrepancies, Aspen, Changes, Emails)
│   ├── mqtt_publisher.py       # Home Assistant MQTT Discovery & state publisher
│   ├── normalizer.py           # Date calculations (unlock_at, due_at, start_date)
│   └── prompts/                # Prompt templates for LLM agents & skills
├── homeassistant/
│   ├── Student Academic Tracker.yaml          # Full-width Plotly Gantt & action dashboard
│   ├── HA_Automation_Canvas_Aspen_Tracker.yaml # Discrepancy & daily briefing automations
│   ├── Multi-Student Tracking, Reconciliation & AI Hook Configuration.yaml
│   └── ...
├── config/
│   ├── students.example.yaml   # Example student configuration
│   └── Canvas-Tracker & Aspen Reconciliation Environment Configuration.txt
├── tests/
│   ├── test_normalizer.py            # Date parsing & status classification tests
│   ├── test_reconciliation.py        # Fuzzy matching, risk scoring, & MQTT payload tests
│   ├── test_gemini_reconciliation.py # Gemini matching, guardrails, & cache tests
│   ├── test_history_store.py         # Lifecycle timestamps, raw pulls, & change-diff tests
│   └── test_gmail_listener.py        # IMAP MIME parsing, domain filter, & email extraction tests
├── .github/workflows/
│   └── build-container.yml     # GitHub Actions CI build & publish to GHCR
├── Dockerfile                  # Multi-stage image with Go scraper, Python, psycopg & Playwright
├── docker-compose.yml          # Container configuration with env_file, .pgpass & host-gateway
└── pyproject.toml              # Unified package manifest (Hatchling)
```

---

## Configuration

Copy and customize the template files:

```bash
cp .env.example .env
cp config/students.example.yaml config/students.yaml
```

### Student Configuration Schemas

The system supports two YAML configuration styles:

#### 1. Multi-Student Reconciliation Schema (Recommended)
Defined in `homeassistant/Multi-Student Tracking, Reconciliation & AI Hook Configuration.yaml`:

```yaml
global_defaults:
  default_lead_days: 7
  gantt_horizon_days: 21
  reconciliation:
    fuzzy_match_threshold: 80
    fuzzy_gray_zone_min: 60
    due_date_window_days: 3
    low_grade_alert_threshold: 60.0
  decision_model:
    enabled: true
    provider: "rule_based"
  llm_agent:
    enabled: false

students:
  - id: "student_1"
    display_name: "Student One"
    enabled: true
    canvas:
      auth_type: "token"
      token: "${STUDENT_1_CANVAS_TOKEN}"
    aspen:
      enabled: true
      portal_type: "family"
      username: "${STUDENT_1_ASPEN_USERNAME}"
      password: "${STUDENT_1_ASPEN_PASSWORD}"
      course_map:
        "0301-1":
          canonical_name: "Algebra II"
    outputs:
      google_sheets:
        raw_data_tab: "Raw_Data_Student1"
        discrepancies_tab: "Discrepancies_Student1"
      home_assistant:
        sensor_object_id: "canvas_assignments_student1"
        device_name: "Canvas Tracker (Student One)"
```

#### 2. Legacy Schema
Supported seamlessly for backwards compatibility:

```yaml
students:
  - name: "Alex"
    canvas_domain: "school.instructure.com"
    canvas_token: "YOUR_CANVAS_API_TOKEN"
    canvas_scraper_bin: "canvas-scraper"
    google_sheet_tab: "Raw_Data_Alex"
    mqtt_sensor_suffix: "alex"
```

### Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `CONFIG_PATH` | `config/students.yaml` | Path to students configuration YAML |
| `GOOGLE_SERVICE_ACCOUNT_FILE` | `secrets/google-service-account.json` | Google Cloud service account JSON path |
| `DATA_DIR` | `data` | Directory for snapshots, caches, SQLite fallback, and debug artifacts |
| `SYNC_INTERVAL_MINUTES` | `60` | Daemon interval (minutes) for hourly diff-only syncs after startup full sync |
| `CHANGES_ONLY` | `false` | Skip external Sheets/MQTT writes when zero substantive field changes occurred |
| `CANVAS_BASE_URL` | `https://knoxschools.instructure.com` | Base URL for Canvas LMS |
| `ASPEN_BASE_URL` | `https://tn-knox.myfollett.com/aspen/logon.do` | Login URL for Follett Aspen SIS |
| `ASPEN_HEADLESS` | `true` | Run Playwright in headless mode |
| `GOOGLE_SPREADSHEET_ID` | `Canvas_Student_Assignments` | Spreadsheet ID (recommended) or name |
| `MQTT_HOST` | `bigdata` | MQTT broker hostname or IP |
| `MQTT_PORT` | `1883` | MQTT broker port |
| `MQTT_USERNAME` | *(optional)* | MQTT username |
| `MQTT_PASSWORD` | *(optional)* | MQTT password |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | Home Assistant MQTT discovery prefix |
| `GEMINI_API_KEY` | *(optional)* | Google Gemini API key (auto-enables Gemini reconciliation & LLM when `LLM_PROVIDER=gemini`) |
| `GEMINI_RECONCILE_ENABLED` | `true` *(when key set)* | Enable Gemini course-level Canvas ↔ Aspen semantic matching |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Gemini model ID for reconciliation, email extraction, and briefings |
| `GEMINI_MIN_CONFIDENCE` | `0.75` | Minimum confidence (`0.0–1.0`) to accept a Gemini match |
| `GEMINI_MAX_DATE_GAP_DAYS` | `21` | Max due-date gap guardrail for Gemini matches |
| `LLM_PROVIDER` | `openai` | `gemini` (Google Gemini) or `openai` (local Ollama / OpenAI-compatible) |
| `LLM_ENABLED` | `auto` | Explicitly enable/disable daily briefings & teacher inquiry drafts |
| `LLM_BASE_URL` | `http://bigdata:11434/v1` | OpenAI-compatible endpoint (used when `LLM_PROVIDER=openai`) |
| `LLM_MODEL` | `gpt-oss:20b` | Model name when `LLM_PROVIDER=openai` |
| `GMAIL_ENABLED` | `false` *(auto when creds set)* | Enable headless Gmail IMAP teacher-email listener |
| `GMAIL_USERNAME` | *(optional)* | Gmail address for IMAP login |
| `GMAIL_APP_PASSWORD` | *(optional)* | 16-character Google App Password (`myaccount.google.com/apppasswords`) |
| `GMAIL_MAILBOX` | `INBOX` | Gmail folder or label to poll (read-only) |
| `GMAIL_SENDER_DOMAINS` | `knoxschools.org` | Comma-separated school email domains to include |
| `GMAIL_ALLOWED_SENDERS` | *(optional)* | Comma-separated explicit teacher email allowlist |
| `GMAIL_LOOKBACK_DAYS` | `14` | Rolling lookback window (days) for unseen teacher emails |
| `POSTGRES_ENABLED` | `false` (`true` in Docker) | Persist raw pulls, snapshots, emails, and changes to PostgreSQL |
| `POSTGRES_SCHEMA` | `canvas_aspen` | PostgreSQL schema created/used for all tables |
| `DATABASE_URL` | *(optional)* | PostgreSQL DSN (password optional when using `.pgpass`) |
| `PGPASSFILE` | `/app/secrets/.pgpass` | Path to `chmod 0600` `.pgpass` file inside the container |

### Gmail Teacher-Email Gateway Setup

To integrate teacher emails (new assignments, due-date extensions, upcoming exams, extra credit):

1. Generate a Google App Password at `https://myaccount.google.com/apppasswords` (requires 2-Step Verification).
2. Add `GMAIL_ENABLED=true`, `GMAIL_USERNAME`, `GMAIL_APP_PASSWORD`, and `GMAIL_SENDER_DOMAINS=knoxschools.org` to `.env`.
3. On each sync, the listener connects **read-only** over IMAP (`imap.gmail.com:993`), skips any `Message-ID` already recorded in `canvas_aspen.teacher_emails`, extracts structured items with Gemini, merges actionable deadlines (`source="email"`) into the pipeline, and syncs relevant emails to the `Teacher_Emails_<Student>` Google Sheets tab.

---

## Local Development & Usage

Requirements:
- Python 3.12+
- `uv` (or standard virtual environment)

### Running Tests

```bash
# Run the complete test suite (normalization, reconciliation, Gemini, history store, Gmail, MQTT)
./.venv/bin/pytest -v
```

### CLI Commands

```bash
# Execute immediate scraping and reconciliation without writing to external services
uv run canvas-tracker --config config/students.yaml --dry-run

# Run full synchronization pipeline immediately and exit
uv run canvas-tracker --config config/students.yaml --run-now

# Run a changes-only diff sync (only pushes Sheets/MQTT when tracked fields changed)
uv run canvas-tracker --config config/students.yaml --run-now --changes-only

# Run as a persistent daemon (full sync on startup + hourly diff sync)
uv run canvas-tracker --config config/students.yaml --interval-minutes 60

# Or run on a fixed daily schedule
uv run canvas-tracker --config config/students.yaml --schedule 06:00
```

---

## Docker Deployment

The project includes a multi-stage Docker build that bundles the Go-based `Canvas-Scraper` CLI, Python dependencies (including PostgreSQL `psycopg`), and Playwright Chromium.

### Container Registry (GHCR)

Pushes to `main` and version tags (`v*`) automatically build and publish images to the repository's GitHub Container Registry via `.github/workflows/build-container.yml`:

- **Image:** `ghcr.io/ebpowell/canvas_project_management`
- **Tags:**
  - `latest` — latest build from `main`
  - `sha-<short-sha>` — immutable commit-specific build
  - `<tag>` — release builds for `v*` git tags (e.g. `v0.2.0`)

To deploy using the pre-built registry image (set `image: ghcr.io/ebpowell/canvas_project_management:latest` in `docker-compose.yml`):

```bash
# Authenticate once if the GHCR package is private (PAT with read:packages scope)
echo "<GITHUB_PAT>" | docker login ghcr.io -u ebpowell --password-stdin

# Pull the latest image and start the container
docker compose pull
docker compose up -d
```

### Local Build

```bash
# Build locally and start container
docker compose up -d --build

# View container logs
docker compose logs -f canvas-tracker
```

On startup, the container runs a complete initial sync and then remains active as a daemon running hourly diff syncs (`SYNC_INTERVAL_MINUTES=60`).
