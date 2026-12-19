# CLAUDE.md - Sg-Parliament Project Development Guide

This file provides Claude Code with project-specific context and guidance for developing this project.

## Project Overview

**Project Name:** sg-parliament
**Database:** sg-parliament.db
**Purpose:** Database project for sg-parliament data management

## Development Environment

This project uses **uv** for dependency management with an isolated virtual environment:

- `pyproject.toml` - Project dependencies and metadata
- `.venv/` - Isolated virtual environment (auto-created)
- All commands should be run with `uv run` prefix

### Dependency Management
- **Add dependencies:** `uv add package_name` (e.g., `uv add requests pandas`)
- **Install dependencies:** `uv sync` (automatically creates .venv if needed)
- **Common packages:** requests, beautifulsoup4, pandas, lxml, pdfplumber, openpyxl

### Environment Variables
Zeeker automatically loads `.env` files when running build, deploy, and asset commands:

- **Create `.env` file:** Store sensitive credentials and configuration
- **Auto-loaded:** Environment variables are available in your resources during `zeeker build`
- **S3 deployment:** Required for `zeeker deploy` and `zeeker assets deploy`

**Example `.env` file:**
```
# S3 deployment credentials
S3_BUCKET=my-datasette-bucket
AWS_ACCESS_KEY_ID=your_access_key
AWS_SECRET_ACCESS_KEY=your_secret_key
S3_ENDPOINT_URL=https://s3.amazonaws.com

# API keys for data resources
JINA_API_TOKEN=your_jina_token
OPENAI_API_KEY=your_openai_key
```

**Usage in resources:**
```python
import os

def fetch_data(existing_table):
    api_key = os.getenv("MY_API_KEY")  # Loaded from .env automatically
    # ... rest of your code
```

## Development Commands

### Quick Commands
- `uv run zeeker add RESOURCE_NAME` - Add new resource to this project
- `uv run zeeker add RESOURCE_NAME --fragments` - Add resource with document fragments support
- `uv run zeeker build` - Build database from all resources in this project
- `uv run zeeker deploy` - Deploy this project's database to S3

### Code Formatting
- `uv run black .` - Format code with black
- `uv run ruff check .` - Lint code with ruff
- `uv run ruff check --fix .` - Auto-fix ruff issues

### Testing This Project
- `uv run pytest` - Run tests (if added to project)
- Check generated `sg-parliament.db` after build
- Verify metadata.json structure

### Working with Dependencies
When implementing resources that need external libraries:
1. **First add the dependency:** `uv add library_name`
2. **Then use in your resource:** `import library_name` in `resources/resource_name.py`
3. **Build works automatically:** `uv run zeeker build` uses the isolated environment

## Resources in This Project

### `hansard_reports` Resource
- **Description:** Thin index of Singapore's parliamentary record: one row per report
- **File:** `resources/hansard_reports.py` (phases), with `openhansard.py` (API client and JSON mapping) and `hansard_summary.py` (LLM summaries)
- **Facets:** report_type, parliament_number, is_text_available
- **FTS:** title, subtitle, zeeker_summary, speakers, bill_title, content_text
- **Default Sort:** sitting_date desc
- **Page Size:** 25
- **Schema:** `zeeker.toml` `[resource.hansard_reports.columns]`; the column order is `openhansard.ALL_COLUMNS`

## Project-Specific Notes

### Data source
- **API:** https://openhansard.sg/api (read-only JSON, no key). Guide: `api/static/api-docs-guide.md` in github.com/openhansard/hansard. Policies: https://openhansard.sg/about/policies
- **Endpoints used:** `GET /sittings?year=YYYY` (sittings of a year), `GET /sittings/{date}` (a sitting with its list of reports), `GET /reports/{slug}` (one report with its paragraphs, askers and Bill). Search is never called; it has its own stricter limit.
- **Limits:** one request a second per operator across all scripts, with a User-Agent naming the operator and a contact. `openhansard.Client` enforces the pace and cannot be set below one second.
- **Stability:** the API is unversioned. A taken-down report answers 410 and is left out of its sitting's response. A renamed report answers 404 under its old slug.
- **Scale (end 2026):** 1,760 sittings, 46,965 reports, about 1.12 million paragraphs.
- **Cadence:** Tier 1 daily, **after 06:00 Singapore time** (22:00 UTC), as Open Hansard's maintainer asked, so its morning refresh and cache have updated first.
- **Licence:** the record belongs to the Parliament of Singapore; its terms of use require permission to reproduce content. Open Hansard does not publish its database for that reason. This index publishes metadata, links and its own summaries, never the text.
- **Open Hansard's agreement (19 December 2026).** Royce, its maintainer, agreed to this index: the request rate and volumes, the User-Agent and the backoff are fine. His three requests are part of the design:
  - Daily runs start **after 06:00 SGT** (see Cadence).
  - Attribution, in his words: "Source: Parliament of Singapore's Official Report, via Open Hansard (openhansard.sg), an unofficial archive." This is `[project] source` in `zeeker.toml`, without the leading "Source: ", which the Datasette page prints as the field's label. Keep it verbatim.
  - **Summaries are clearly Zeeker's own**, so readers do not take them for Open Hansard's or Parliament's. Hence the column name `zeeker_summary` and its description. Do not rename it to `summary`, and keep the wording wherever a summary is shown or described.

### Design decisions
- **One request per sitting for discovery.** The sitting response already lists every report with its title, type and counts, so the whole archive is indexed in about 1,760 requests. Per-report requests are needed only for Phase 2.
- **No checkpoint file.** Where to resume is derived from the table: the backfill walks down from the year of the oldest sitting held. A failed sitting stops the walk, so the next run resumes there and nothing older is skipped. This keeps the build stateless, so it can run on a fresh CI machine with `--sync-from-s3`.
- **Gaps above the oldest sitting** are not looked for on a normal run (only recent years are listed). `HANSARD_FULL_AUDIT=1` lists every year since 1955 and fills them.
- **Takedowns are honoured by re-checking.** A row whose report is missing from its sitting's response is deleted. Recent sittings are re-checked every run, the rest in rotation (`HANSARD_RECHECK_PER_RUN`, about a month for the whole archive at the default). `HANSARD_RECHECK_PER_RUN=-1` sweeps everything at once.
- **Mass disappearance is confirmed first.** If more than half of a sitting's rows would be deleted, up to five of the missing reports are requested directly, and nothing is deleted unless each answers 404 or 410. An API change must not empty the index.
- **`content_text` is the protected column name.** The Datasette deployment's strip-columns plugin denies `content_text` by default. Do not rename the column, and do not copy report text into any other column. Add `"sg-parliament": {"hansard_reports": ["content_text"]}` to that plugin's `tables` map in zeeker-sg/datasette `metadata.json` so the protection is explicit as well as default.
- **Summaries describe, never evaluate.** Open Hansard publishes no analysis of the record. The prompt in `hansard_summary.py` holds this index to the same line.
- **`Discovery` is a plain class, not a dataclass.** Zeeker loads a resource module without registering it in `sys.modules`; a module-level `@dataclass` then fails at import. `tests/test_zeeker_load.py` loads the module through zeeker's own loader to catch this.
- **Schema is fixed by the first insert.** Every row carries every column (`None` until a later phase fills it), and staged rows are sorted newest first so the rows zeeker samples have every integer field present.

### Going live (outside this repo)
1. **zeeker-sg/datasette `metadata.json`**: add `"sg-parliament": {"hansard_reports": ["content_text"]}` under `plugins.strip-columns.tables`.
2. **zeeker-sg/mcp `src/mcp_zeeker/config.py`**: add `sg-parliament` to `ALLOWED_DATABASES`, `DATABASE_DESCRIPTIONS` and `HIDDEN_TABLES`, and `"sg-parliament.hansard_reports": "source_url"` to `URL_COLUMNS`. Decide whether it joins `SEARCH_DEFAULT_DATABASES`; 47,000 rows of parliamentary questions will compete with judgments for result slots.
3. **Build trigger**: add the project to the host-side zeeker-build schedule, after 06:00 SGT, or enable `.github/workflows/sync-hansard.yml`.
4. **Open Hansard**: told, and agreed on 19 December 2026 (see above). Set `HANSARD_CONTACT` so the User-Agent names a contact.

### Not done
- Per-paragraph fragments. The index is per report; paragraph-level search is Open Hansard's own job, and its MCP server (https://openhansard.sg/api/mcp) does it without any copy being made.
- Re-fetching detail when Parliament edits a report's text without changing its paragraph count. The sitting response does not show such an edit.
- Divisions, attendance, Select Committee reports.

### Environment variables
See `.env.example` and the table in RUNBOOK.md. None is required.

### Smoke test
```bash
# Newest 3 sittings only, no detail, no LLM: about 10 requests.
HANSARD_MAX_SITTINGS_PER_RUN=3 HANSARD_DETAIL_ENABLED=0 HANSARD_RECHECK_PER_RUN=0 \
  uv run zeeker build
sqlite3 sg-parliament.db "select sitting_date, count(*) from hansard_reports group by 1"
```
