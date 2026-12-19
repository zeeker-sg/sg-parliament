"""
Thin index of Singapore's parliamentary record, from the Open Hansard API.

Source:   https://openhansard.sg (API at /api; see resources/openhansard.py)
Scope:    Every report of every sitting, Legislative Assembly of 1955 to the
          present Parliament: about 47,000 reports over 1,760 sittings at
          the end of 2026. A report is one item of business in a sitting: a
          question, a Bill at one stage, a motion, a statement.
Cadence:  Tier 1, daily, after 06:00 Singapore time: Open Hansard's
          maintainer asked for that, so its morning refresh and cache have
          updated first.

What "thin" means
-----------------
A row is a pointer to a report, not a copy of it: title, type, sitting,
who spoke, which Bill and Acts it concerns, an AI summary, and links to the
report on Open Hansard and on Parliament's own system. The words of the
record belong to the Parliament of Singapore, whose terms of use restrict
reproduction, so they are not published here.

The report text is fetched to write the summary. By default it is also
kept in ``content_text`` so full-text search can find a report by what was
said; the Zeeker platform strips any column of that name from every
response (the same rule that protects judgment text). Set
``HANSARD_INDEX_TEXT=0`` to keep no text at all: search then covers titles
and summaries only.

Three phases run in one ``fetch_data`` call per build
----------------------------------------------------
Phase 1 (discovery): list the sittings of recent years, fetch each new
  sitting's list of reports, and return one row per report. The sitting
  response carries every listing field, so discovery costs one request per
  sitting, not per report. Until the archive is complete, each run also
  walks backwards from the oldest sitting held, ``HANSARD_MAX_SITTINGS_PER_RUN``
  sittings at a time. No checkpoint file: where to resume is read from the
  table, so the build can run on a fresh machine each time.

  Discovery also re-checks sittings it already holds: every sitting of the
  last ``HANSARD_RECHECK_DAYS`` days on each run, because Parliament adds
  and edits reports after a sitting; and ``HANSARD_RECHECK_PER_RUN`` of the
  longest-unchecked older sittings, so the whole archive is revisited about
  once a month. A re-check inserts reports that appeared, deletes rows for
  reports that are gone (Open Hansard leaves taken-down reports out of the
  sitting response), and updates listing fields that changed. If most of a
  sitting's reports seem to have gone at once, a sample is asked for
  directly first, and nothing is deleted unless each answers 404 or 410.

Phase 2 (detail): for rows not yet detailed, fetch the report and set the
  speakers, askers, Bill and Acts, the link to the official record and,
  unless switched off, the text. Bills, motions and statements go first,
  newest first. ``HANSARD_DETAIL_MAX_PER_RUN`` reports per run. When an LLM
  is configured the summary is written in the same step.

Phase 3 (summaries): summarise rows that have text but no summary yet,
  within what is left of ``HANSARD_SUMMARY_MAX_PER_RUN``.

Being a good client
-------------------
Open Hansard is run by volunteers. Its policy allows scripts one request a
second per operator, with a User-Agent that identifies the operator. The
client enforces the pace (1.2 s by default, never below 1 s) and sends
``ZeekerBot/1.0 (+https://data.zeeker.sg)``; set ``HANSARD_CONTACT`` to add
an email address. Three failures in a row end the phase for that run.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set
from zoneinfo import ZoneInfo

import click

# Sibling modules in resources/ import by bare name: zeeker puts this
# directory on sys.path while it loads a resource module.
import hansard_summary
import openhansard
from openhansard import ApiError, Gone, NotFound
from sqlite_utils.db import Table
from zeeker import Skip

# =============================================================================
# CONFIGURATION
# =============================================================================
TABLE = "hansard_reports"
ARCHIVE_START_YEAR = 1955  # the Legislative Assembly first sat on 22 April 1955
SGT = ZoneInfo("Asia/Singapore")

# Phase 1. New and backfilled sittings fetched per run; 0 = no limit (the
# whole archive is about 1,830 requests, 37 minutes at the default pace).
MAX_SITTINGS_PER_RUN = int(os.environ.get("HANSARD_MAX_SITTINGS_PER_RUN", "300"))
# Sittings this recent are re-checked on every run.
RECHECK_DAYS = int(os.environ.get("HANSARD_RECHECK_DAYS", "30"))
# Older sittings re-checked per run, longest-unchecked first. 0 = none,
# -1 = all of them (a full takedown sweep, about 37 minutes).
RECHECK_PER_RUN = int(os.environ.get("HANSARD_RECHECK_PER_RUN", "60"))
# List every year since 1955 and fetch any sitting the table lacks. The
# normal run only looks at recent years and below the oldest sitting held.
FULL_AUDIT = os.environ.get("HANSARD_FULL_AUDIT", "0") == "1"

# Phase 2
DETAIL_ENABLED = os.environ.get("HANSARD_DETAIL_ENABLED", "1") == "1"
DETAIL_MAX_PER_RUN = int(os.environ.get("HANSARD_DETAIL_MAX_PER_RUN", "300"))
INDEX_TEXT = os.environ.get("HANSARD_INDEX_TEXT", "1") == "1"

# Phase 3 (also bounds summaries written during Phase 2)
SUMMARY_ENABLED = os.environ.get("HANSARD_SUMMARY_ENABLED", "1") == "1"
SUMMARY_MAX_PER_RUN = int(os.environ.get("HANSARD_SUMMARY_MAX_PER_RUN", "50"))

MAX_CONSECUTIVE_FAILURES = 3
# A re-check that would delete more than this share of a sitting's rows is
# not believed on the sitting response alone: a changed API is likelier
# than a mass takedown. A sample of the missing reports is asked for
# directly, and the rows go only if every one answers 404 or 410.
MAX_REMOVED_SHARE = 0.5
REMOVAL_PROBE_SAMPLE = 5

# Detail and summary order: legislation and set-piece business first, then
# questions, then procedural items. Types not listed sort last.
TYPE_PRIORITY = (
    "bill",
    "bill-intro",
    "motion",
    "ministerial-statement",
    "budget",
    "president-address",
    "matter-adj",
    "oral-answer",
    "written-answer",
    "written-answer-na",
    "written-statement",
    "clarification",
    "atbp",
)


# =============================================================================
# HELPERS
# =============================================================================
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> date:
    return datetime.now(SGT).date()


def _priority_sql() -> str:
    cases = " ".join(f"WHEN '{t}' THEN {n}" for n, t in enumerate(TYPE_PRIORITY))
    return f"CASE report_type {cases} ELSE {len(TYPE_PRIORITY)} END, sitting_date DESC"


def _ensure_indexes(table: Table) -> None:
    """Indexes the phases query by. Zeeker creates the table without a key."""
    for column in ("id", "sitting_date", "report_slug", "detail_fetched_at"):
        table.db.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_{column} ON {TABLE}({column})")


def _known_dates(table: Optional[Table]) -> Set[str]:
    if table is None:
        return set()
    return {r["sitting_date"] for r in table.db.query(f"select distinct sitting_date from {TABLE}")}


def _rows_for_date(table: Table, sitting_date: str) -> Dict[str, Dict[str, Any]]:
    columns = ", ".join(("id", "report_slug") + openhansard.COMPARED_COLUMNS)
    rows = table.db.query(f"select {columns} from {TABLE} where sitting_date = ?", [sitting_date])
    return {r["report_slug"]: r for r in rows}


def _existing_ids(table: Optional[Table], ids: Sequence[str]) -> Set[str]:
    if table is None:
        return set()
    found: Set[str] = set()
    for start in range(0, len(ids), 500):
        chunk = list(ids[start : start + 500])
        marks = ", ".join("?" for _ in chunk)
        found.update(
            r["id"] for r in table.db.query(f"select id from {TABLE} where id in ({marks})", chunk)
        )
    return found


def _oldest_checked(table: Table, limit: int, exclude: Set[str]) -> List[str]:
    """Sittings whose rows were checked longest ago, oldest check first."""
    sql = f"select sitting_date from {TABLE} group by sitting_date order by min(checked_at)"
    dates = [r["sitting_date"] for r in table.db.query(sql) if r["sitting_date"] not in exclude]
    return dates if limit < 0 else dates[:limit]


def _update(table: Table, row_id: str, values: Dict[str, Any]) -> None:
    assignments = ", ".join(f'"{column}" = ?' for column in values)
    table.db.execute(f"UPDATE {TABLE} SET {assignments} WHERE id = ?", [*values.values(), row_id])


# =============================================================================
# PHASE 1 — DISCOVERY AND RE-CHECK
# =============================================================================
class Discovery:
    """What Phase 1 did. A plain class, not a dataclass: zeeker loads a
    resource module without registering it in ``sys.modules``, and
    ``@dataclass`` under ``from __future__ import annotations`` needs it
    there to resolve the field types."""

    def __init__(self) -> None:
        self.staged: List[Dict[str, Any]] = []
        self.sittings = 0  # new sittings ingested (recent or backfilled)
        self.rechecked = 0
        self.updated = 0
        self.removed = 0
        self.failed = 0
        self.backfill_pending = False
        self.aborted: Optional[str] = None


class _Abort(Exception):
    """Too many failures in a row: stop asking for this run."""


def _list_year(client: openhansard.Client, year: int) -> List[str]:
    """Sitting dates of one calendar year, ascending. [] when there are none."""
    try:
        data = client.get_json("/sittings", {"year": year})
    except NotFound:
        return []
    sittings = data.get("sittings") if isinstance(data, dict) else None
    return sorted(s["sitting_date"] for s in sittings or [] if s.get("sitting_date"))


def _confirmed_gone(client: openhansard.Client, slugs: Sequence[str]) -> bool:
    """True when every one of ``slugs`` answers 404 or 410 on its own URL.

    Anything else, including a report that still answers or a request that
    fails, means the disappearance is not confirmed.
    """
    for slug in slugs:
        try:
            client.get_json(openhansard.report_path(slug))
        except (Gone, NotFound):
            continue
        except ApiError:
            return False
        return False
    return True


def _run_discovery(client: openhansard.Client, table: Optional[Table], today: date) -> Discovery:
    """Find new sittings, backfill older ones, and re-check sittings held."""
    out = Discovery()
    known = _known_dates(table)
    staged_ids: Set[str] = set()
    listed: Dict[int, List[str]] = {}
    consecutive = 0
    budget = MAX_SITTINGS_PER_RUN if MAX_SITTINGS_PER_RUN > 0 else None

    def list_year(year: int) -> List[str]:
        if year not in listed:
            listed[year] = _list_year(client, year)
        return listed[year]

    def fetch(sitting_date: str) -> Optional[List[Dict[str, Any]]]:
        """Rows of one sitting, or None when it could not be read."""
        nonlocal consecutive
        try:
            data = client.get_json(f"/sittings/{sitting_date}")
        except ApiError as exc:
            out.failed += 1
            consecutive += 1
            click.echo(f"  {sitting_date} → failed: {exc}", err=True)
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                raise _Abort(f"{consecutive} sittings failed in a row; last: {exc}") from exc
            return None
        consecutive = 0
        return openhansard.rows_from_sitting(data, _now())

    def stage(rows: List[Dict[str, Any]]) -> int:
        fresh = [r for r in rows if r["id"] not in staged_ids]
        held = _existing_ids(table, [r["id"] for r in fresh])
        fresh = [r for r in fresh if r["id"] not in held]
        staged_ids.update(r["id"] for r in fresh)
        out.staged.extend(fresh)
        return len(fresh)

    def ingest(sitting_date: str) -> bool:
        """Fetch a sitting the table lacks. False when it failed."""
        nonlocal budget
        rows = fetch(sitting_date)
        if rows is None:
            return False
        added = stage(rows)
        known.add(sitting_date)
        out.sittings += 1
        if budget is not None:
            budget -= 1
        click.echo(f"  {sitting_date} → {added} reports")
        return True

    def recheck(sitting_date: str) -> None:
        rows = fetch(sitting_date)
        if rows is None:
            return
        held = _rows_for_date(table, sitting_date)
        fetched = {r["report_slug"]: r for r in rows}
        gone = [slug for slug in held if slug not in fetched]
        if gone and len(gone) > max(1, len(held) * MAX_REMOVED_SHARE):
            if not _confirmed_gone(client, gone[:REMOVAL_PROBE_SAMPLE]):
                out.failed += 1
                click.echo(
                    f"  {sitting_date} → {len(gone)} of {len(held)} reports missing from the "
                    "sitting response but still served on their own; not deleting. "
                    "Check the API before the next run.",
                    err=True,
                )
                return
        added = stage([r for slug, r in fetched.items() if slug not in held])
        for slug in gone:
            table.db.execute(f"DELETE FROM {TABLE} WHERE id = ?", [held[slug]["id"]])
        changed = 0
        for slug, new in fetched.items():
            old = held.get(slug)
            if old is None:
                continue
            diff = {c: new[c] for c in openhansard.COMPARED_COLUMNS if new[c] != old[c]}
            if not diff:
                continue
            if any(c in diff for c in openhansard.TEXT_SIGNAL_COLUMNS):
                # The text changed upstream: fetch and summarise it again.
                diff.update(detail_fetched_at=None, content_text=None, zeeker_summary=None)
            _update(table, old["id"], diff)
            changed += 1
        table.db.execute(
            f"UPDATE {TABLE} SET checked_at = ? WHERE sitting_date = ?", [_now(), sitting_date]
        )
        table.db.conn.commit()
        out.rechecked += 1
        out.updated += changed
        out.removed += len(gone)
        if added or gone or changed:
            click.echo(
                f"  {sitting_date} → re-check: +{added} new, {changed} changed, -{len(gone)}"
            )

    try:
        # --- recent years: new sittings, and the re-check window ------------
        cutoff = (today - timedelta(days=RECHECK_DAYS)).isoformat()
        new_dates: List[str] = []
        recent: List[str] = []
        for year in sorted({today.year, (today - timedelta(days=RECHECK_DAYS)).year}):
            for sitting_date in list_year(year):
                if sitting_date not in known:
                    new_dates.append(sitting_date)
                elif sitting_date >= cutoff:
                    recent.append(sitting_date)
        if new_dates:
            click.echo(f"Phase 1: {len(new_dates)} new sittings in recent years")
        for sitting_date in sorted(new_dates, reverse=True):
            if budget is not None and budget <= 0:
                out.backfill_pending = True
                break
            ingest(sitting_date)

        if table is not None:
            for sitting_date in recent:
                recheck(sitting_date)

        # --- backfill: walk back from the oldest sitting held ---------------
        top = today.year if FULL_AUDIT or not known else int(min(known)[:4])
        for year in range(top, ARCHIVE_START_YEAR - 1, -1):
            if budget is not None and budget <= 0:
                out.backfill_pending = True
                break
            missing = sorted((d for d in list_year(year) if d not in known), reverse=True)
            if missing:
                click.echo(f"Phase 1: {year}: {len(missing)} sittings to fetch")
            for sitting_date in missing:
                # A failure stops the walk here: everything older waits for
                # the next run, which resumes at this sitting instead of
                # skipping past it.
                if (budget is not None and budget <= 0) or not ingest(sitting_date):
                    out.backfill_pending = True
                    break
            if out.backfill_pending:
                break

        # --- rolling re-check of older sittings ------------------------------
        if table is not None and RECHECK_PER_RUN != 0:
            for sitting_date in _oldest_checked(table, RECHECK_PER_RUN, set(recent)):
                recheck(sitting_date)
    except (_Abort, ApiError) as exc:
        out.aborted = str(exc)
        out.backfill_pending = True
        if table is not None:
            table.db.conn.commit()
        click.echo(f"Phase 1 ABORTED: {exc}", err=True)

    # Newest first, so the rows zeeker infers the schema from on the very
    # first build are recent ones, which have every sitting field filled.
    out.staged.sort(key=lambda r: r["sitting_date"], reverse=True)
    click.echo(
        f"Phase 1: {out.sittings} sittings fetched ({len(out.staged)} new reports), "
        f"{out.rechecked} re-checked ({out.updated} changed, {out.removed} removed), "
        f"{out.failed} failed" + ("; more to backfill" if out.backfill_pending else "")
    )
    return out


# =============================================================================
# PHASE 2 — DETAIL
# =============================================================================
def _detail_stats(**overrides: int) -> Dict[str, int]:
    stats = {"details": 0, "removed": 0, "failed": 0, "summarised": 0, "backlog": 0}
    stats.update(overrides)
    return stats


def _count(table: Table, where: str) -> int:
    return table.db.execute(f"select count(*) from {TABLE} where {where}").fetchone()[0]


def _run_details(
    client: openhansard.Client, table: Optional[Table], llm, model: str
) -> Dict[str, int]:
    """Fetch report details for rows that lack them.

    Keys: ``details`` (rows detailed), ``removed`` (rows deleted because
    the report now answers 404 or 410), ``failed``, ``summarised``
    (summaries written here) and ``backlog`` (rows still waiting).
    """
    if table is None:
        return _detail_stats()
    pending = "detail_fetched_at IS NULL"
    if not DETAIL_ENABLED or DETAIL_MAX_PER_RUN <= 0:
        click.echo("Phase 2: disabled — skipping.")
        return _detail_stats(backlog=_count(table, pending))

    rows = list(
        table.db.query(
            f"select id, report_slug, title, subtitle, report_type, sitting_date from {TABLE} "
            f"where {pending} order by {_priority_sql()} limit ?",
            [DETAIL_MAX_PER_RUN],
        )
    )
    if not rows:
        click.echo("Phase 2: no reports need detail.")
        return _detail_stats()
    click.echo(f"Phase 2: fetching detail for {len(rows)} reports")

    done = removed = failed = summarised = consecutive = 0
    summary_budget = SUMMARY_MAX_PER_RUN if llm is not None else 0
    for row in rows:
        if consecutive >= MAX_CONSECUTIVE_FAILURES:
            click.echo(f"Phase 2: {consecutive} failures in a row — stopping this run.", err=True)
            break
        try:
            report = client.get_json(openhansard.report_path(row["report_slug"]))
        except (Gone, NotFound):
            # Taken down, or renamed upstream: either way the pointer is dead.
            table.db.execute(f"DELETE FROM {TABLE} WHERE id = ?", [row["id"]])
            table.db.conn.commit()
            removed += 1
            consecutive = 0
            continue
        except ApiError as exc:
            failed += 1
            consecutive += 1
            click.echo(f"  {row['report_slug']} → failed: {exc}", err=True)
            continue
        consecutive = 0
        values = openhansard.detail_fields(report, index_text=INDEX_TEXT)
        text = values["content_text"] if INDEX_TEXT else openhansard.transcript_text(report)
        if summary_budget > 0 and text:
            try:
                values["zeeker_summary"] = hansard_summary.summarise(llm, model, row, text)
                if values["zeeker_summary"]:
                    summarised += 1
                    summary_budget -= 1
            except Exception as exc:  # the detail is still worth keeping
                click.echo(f"  {row['report_slug']} → summary failed: {exc}", err=True)
        values["detail_fetched_at"] = _now()
        _update(table, row["id"], values)
        table.db.conn.commit()
        done += 1

    backlog = _count(table, pending)
    click.echo(
        f"Phase 2 complete: {done} detailed, {summarised} summarised, {removed} removed, "
        f"{failed} failed; {backlog} reports remain."
    )
    return _detail_stats(
        details=done, removed=removed, failed=failed, summarised=summarised, backlog=backlog
    )


# =============================================================================
# PHASE 3 — SUMMARIES
# =============================================================================
def _run_summaries(table: Optional[Table], llm, model: str, budget: int) -> Dict[str, int]:
    """Summarise rows that hold text but no summary. Returns counters.

    Only rows with stored text can be summarised later, so with
    ``HANSARD_INDEX_TEXT=0`` a report is summarised when its detail is
    fetched or not at all.
    """
    stats = {"summarised": 0, "failed": 0, "backlog": 0}
    if table is None:
        return stats
    pending = "zeeker_summary IS NULL AND content_text IS NOT NULL AND content_text != ''"
    stats["backlog"] = _count(table, pending)
    if llm is None or budget <= 0 or stats["backlog"] == 0:
        return stats

    rows = list(
        table.db.query(
            f"select id, report_slug, title, subtitle, report_type, sitting_date, content_text "
            f"from {TABLE} where {pending} order by {_priority_sql()} limit ?",
            [budget],
        )
    )
    click.echo(f"Phase 3: summarising {len(rows)} of {stats['backlog']} reports (model={model})")
    consecutive = 0
    for row in rows:
        if consecutive >= MAX_CONSECUTIVE_FAILURES:
            click.echo(f"Phase 3: {consecutive} failures in a row — stopping this run.", err=True)
            break
        try:
            summary = hansard_summary.summarise(llm, model, row, row["content_text"])
        except Exception as exc:
            stats["failed"] += 1
            consecutive += 1
            click.echo(f"  {row['report_slug']} → summary failed: {exc}", err=True)
            continue
        consecutive = 0
        _update(table, row["id"], {"zeeker_summary": summary})
        table.db.conn.commit()
        stats["summarised"] += 1
    stats["backlog"] = _count(table, pending)
    click.echo(
        f"Phase 3 complete: {stats['summarised']} summarised, {stats['failed']} failed; "
        f"{stats['backlog']} remain."
    )
    return stats


# =============================================================================
# ENTRY POINT
# =============================================================================
def fetch_data(existing_table: Optional[Table]) -> List[Dict[str, Any]]:
    """Run the three phases and return the new report rows for insert.

    Re-checks, details and summaries change rows that already exist; that
    work is reported through ``__zeeker_report__`` and shows on the build
    status line even when no new row is returned. When the API cannot be
    reached and nothing at all was done, raises ``Skip(kind="blocked")`` so
    the build shows an outage, not a quiet day.
    """
    if existing_table is not None:
        _ensure_indexes(existing_table)
    llm = hansard_summary.make_client() if SUMMARY_ENABLED else None
    model = hansard_summary.resolve_model()

    with openhansard.Client() as client:
        discovery = _run_discovery(client, existing_table, _today())
        if discovery.aborted is None:
            details = _run_details(client, existing_table, llm, model)
        else:
            click.echo("Phase 2: skipped — the API is failing.", err=True)
            details = _detail_stats()
        requests = client.requests
    summaries = _run_summaries(
        existing_table, llm, model, SUMMARY_MAX_PER_RUN - details["summarised"]
    )

    summarised = details["summarised"] + summaries["summarised"]
    removed = discovery.removed + details["removed"]
    notes = [
        f"{requests} API requests",
        f"phase1 +{discovery.sittings} sittings, {discovery.rechecked} re-checked",
        f"phase2 +{details['details']} detailed ({details['backlog']} backlog)",
        f"phase3 +{summarised} summarised ({summaries['backlog']} backlog)",
    ]
    if discovery.backfill_pending:
        notes.insert(1, "backfill continues next run")
    if discovery.aborted:
        notes.insert(0, f"discovery aborted ({discovery.aborted})")
    global __zeeker_report__
    __zeeker_report__ = {
        "sittings": discovery.sittings,
        "rechecked": discovery.rechecked,
        "updated": discovery.updated,
        "removed": removed,
        "detailed": details["details"],
        "summarised": summarised,
        "detail_backlog": details["backlog"],
        "summary_backlog": summaries["backlog"],
        "failed": discovery.failed + details["failed"] + summaries["failed"],
        "notes": "; ".join(notes),
    }

    worked = discovery.sittings + discovery.rechecked + details["details"] + summarised + removed
    if discovery.aborted and not discovery.staged and not worked:
        raise Skip(f"Open Hansard could not be read: {discovery.aborted}", kind="blocked")
    return discovery.staged
