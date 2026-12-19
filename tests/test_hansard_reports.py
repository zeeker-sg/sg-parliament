"""Tests for resources.hansard_reports: discovery, re-check, detail, summaries.

Each test builds a small archive in ``FakeApi`` and runs a phase against a
real SQLite table created the way zeeker creates it: by inserting the rows
``fetch_data`` returns, with no primary key.
"""

from __future__ import annotations

import json
from datetime import date

import hansard_reports as hr
import openhansard
import pytest
import sqlite_utils
from zeeker import Skip

from tests.fake_api import FakeApi, listing

TODAY = date(2026, 12, 12)


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    """Pin every knob, so a developer's environment cannot change a test."""
    for name, value in {
        "MAX_SITTINGS_PER_RUN": 300,
        "RECHECK_DAYS": 30,
        "RECHECK_PER_RUN": 60,
        "FULL_AUDIT": False,
        "DETAIL_ENABLED": True,
        "DETAIL_MAX_PER_RUN": 300,
        "INDEX_TEXT": True,
        "SUMMARY_ENABLED": True,
        "SUMMARY_MAX_PER_RUN": 50,
    }.items():
        monkeypatch.setattr(hr, name, value)
    monkeypatch.setattr(hr, "_today", lambda: TODAY)
    monkeypatch.setattr(hr.hansard_summary, "make_client", lambda: None)


@pytest.fixture
def api(monkeypatch) -> FakeApi:
    """Sittings in 2026, 2025 and 1955; nothing in between."""
    api = FakeApi()
    api.add_sitting(
        "2026-12-01",
        [
            listing("oral-answer-1", "Rent arrears", "oral-answer"),
            listing("bill-1", "Evidence (Amendment) Bill", "bill"),
        ],
        number=42,
    )
    api.add_sitting("2026-02-03", [listing("motion-1", "Cost of living", "motion")], number=14)
    api.add_sitting("2025-09-05", [listing("atbp-1", "Assent to Bills", "atbp", 0, text=False)])
    api.add_sitting("1955-04-22", [listing("old#1#", "Election of Speaker", "speaker")], 0)

    real_client = openhansard.Client

    def client(**kwargs):
        return real_client(
            base_url="https://openhansard.sg/api", transport=api.transport(), sleep=lambda s: None
        )

    monkeypatch.setattr(hr.openhansard, "Client", client)
    api.client = client
    return api


@pytest.fixture
def db(tmp_path):
    return sqlite_utils.Database(tmp_path / "sg-parliament.db")


def build(db) -> list:
    """One build, as zeeker runs it: fetch, then insert what came back."""
    table = db[hr.TABLE] if db[hr.TABLE].exists() else None
    rows = hr.fetch_data(table)
    if rows:
        db[hr.TABLE].insert_all(rows)
    return rows


def slugs(db, where="1=1") -> list:
    return [r["report_slug"] for r in db[hr.TABLE].rows_where(where, order_by="report_slug")]


def row(db, slug) -> dict:
    (found,) = db[hr.TABLE].rows_where("report_slug = ?", [slug])
    return found


class FakeLlm:
    """Stands in for the OpenAI client; ``hansard_summary.summarise`` is patched to use it."""

    def __init__(self):
        self.calls = []
        self.error = None

    def summarise(self, client, model, row, text):
        self.calls.append(row["report_slug"])
        if self.error:
            raise self.error
        return f"Summary of {row['title']}." if text.strip() else None


@pytest.fixture
def llm(monkeypatch) -> FakeLlm:
    llm = FakeLlm()
    monkeypatch.setattr(hr.hansard_summary, "make_client", lambda: llm)
    monkeypatch.setattr(hr.hansard_summary, "summarise", llm.summarise)
    return llm


class TestFirstBuild:
    def test_walks_the_whole_archive_newest_first(self, api, db):
        rows = build(db)
        assert [r["report_slug"] for r in rows] == [
            "oral-answer-1",
            "bill-1",
            "motion-1",
            "atbp-1",
            "old#1#",
        ]
        # One listing per year from 2026 down to 1955, one request per sitting.
        listings = [r for r in api.requests if r.startswith("/api/sittings?")]
        assert len(listings) == 2026 - 1955 + 1
        assert len([r for r in api.requests if r.startswith("/api/sittings/")]) == 4

    def test_schema_from_the_first_insert_matches_the_column_list(self, api, db):
        build(db)
        table = db[hr.TABLE]
        assert list(table.columns_dict) == list(openhansard.ALL_COLUMNS)
        assert table.columns_dict["parliament_number"] is int
        assert table.columns_dict["sitting_number"] is int
        assert table.columns_dict["is_text_available"] is int
        assert table.columns_dict["content_text"] is str

    def test_budget_spreads_the_backfill_over_runs(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "MAX_SITTINGS_PER_RUN", 2)
        monkeypatch.setattr(hr, "RECHECK_PER_RUN", 0)
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        assert len(build(db)) == 3  # both 2026 sittings
        assert sorted({r["sitting_date"] for r in db[hr.TABLE].rows}) == [
            "2026-02-03",
            "2026-12-01",
        ]
        assert [r["report_slug"] for r in build(db)] == ["atbp-1", "old#1#"]
        assert build(db) == []

    def test_no_limit(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "MAX_SITTINGS_PER_RUN", 0)
        assert len(build(db)) == 5


class TestSteadyState:
    def test_a_quiet_day_costs_a_handful_of_requests(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        build(db)
        api.requests.clear()
        monkeypatch.setattr(hr, "RECHECK_PER_RUN", 0)
        assert build(db) == []
        # The current year, the re-check of the one sitting inside 30 days,
        # and the oldest year held (1955), which shows the backfill is done.
        assert api.requests == [
            "/api/sittings?year=2026",
            "/api/sittings/2026-12-01",
            "/api/sittings?year=1955",
        ]

    def test_a_new_sitting_is_picked_up(self, api, db):
        build(db)
        api.add_sitting("2026-12-10", [listing("oral-answer-9", "Haze", "oral-answer")], number=43)
        assert [r["report_slug"] for r in build(db)] == ["oral-answer-9"]

    def test_january_also_lists_december(self, api, db, monkeypatch):
        build(db)
        monkeypatch.setattr(hr, "_today", lambda: date(2027, 1, 5))
        api.requests.clear()
        build(db)
        assert "/api/sittings?year=2026" in api.requests
        assert "/api/sittings?year=2027" in api.requests

    def test_a_gap_above_the_oldest_sitting_needs_the_full_audit(self, api, db, monkeypatch):
        build(db)
        api.add_sitting("1990-03-01", [listing("gap-1", "A missed sitting", "motion")], 7)
        assert build(db) == []
        monkeypatch.setattr(hr, "FULL_AUDIT", True)
        assert [r["report_slug"] for r in build(db)] == ["gap-1"]


class TestRecheck:
    def test_late_report_in_a_recent_sitting_is_added(self, api, db):
        build(db)
        late = listing("written-answer-7", "A late written answer", "written-answer")
        api.sittings["2026-12-01"]["reports"].append(late)
        api.add_report("written-answer-7", "2026-12-01", late)
        assert [r["report_slug"] for r in build(db)] == ["written-answer-7"]

    def test_taken_down_report_is_deleted(self, api, db):
        build(db)
        api.take_down("oral-answer-1")
        build(db)
        assert "oral-answer-1" not in slugs(db)
        assert "bill-1" in slugs(db)

    def test_changed_title_is_updated_and_detail_kept(self, api, db):
        build(db)
        build(db)  # details fetched
        assert row(db, "bill-1")["detail_fetched_at"]
        api.sittings["2026-12-01"]["reports"][1]["title"] = "Evidence (Amendment No 2) Bill"
        build(db)
        updated = row(db, "bill-1")
        assert updated["title"] == "Evidence (Amendment No 2) Bill"
        assert updated["detail_fetched_at"] and updated["content_text"]

    def test_changed_text_resets_detail_and_summary(self, api, db, monkeypatch):
        build(db)
        build(db)
        db.execute(f"UPDATE {hr.TABLE} SET zeeker_summary = 'old summary'")
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        api.sittings["2026-12-01"]["reports"][1]["speech_number"] = 9
        build(db)
        reset = row(db, "bill-1")
        assert reset["speech_count"] == 9
        assert reset["detail_fetched_at"] is None and reset["zeeker_summary"] is None
        assert reset["content_text"] is None
        assert row(db, "oral-answer-1")["zeeker_summary"] == "old summary"

    def test_older_sittings_are_rechecked_in_rotation(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        build(db)
        db.execute(
            f"UPDATE {hr.TABLE} SET checked_at = '2026-01-01' WHERE sitting_date = '1955-04-22'"
        )
        db.execute(
            f"UPDATE {hr.TABLE} SET checked_at = '2026-06-01' WHERE sitting_date = '2025-09-05'"
        )
        monkeypatch.setattr(hr, "RECHECK_PER_RUN", 1)
        api.requests.clear()
        build(db)
        assert "/api/sittings/1955-04-22" in api.requests
        assert "/api/sittings/2025-09-05" not in api.requests
        assert row(db, "old#1#")["checked_at"] > "2026-06-01"
        api.requests.clear()
        build(db)
        assert "/api/sittings/2025-09-05" in api.requests

    def test_a_full_sweep_rechecks_every_sitting(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        build(db)
        monkeypatch.setattr(hr, "RECHECK_PER_RUN", -1)
        api.take_down("old#1#")
        build(db)
        assert "old#1#" not in slugs(db)

    def test_a_sitting_that_loses_most_of_its_reports_is_not_believed(self, api, db, capsys):
        # The sitting response comes back empty although the reports still
        # answer on their own: an API fault or change, not a takedown.
        build(db)
        api.sittings["2026-12-01"]["reports"] = []
        build(db)
        assert {"oral-answer-1", "bill-1"} <= set(slugs(db))
        assert "not deleting" in capsys.readouterr().err
        assert hr.__zeeker_report__["failed"] == 1

    def test_a_whole_sitting_taken_down_is_deleted_once_confirmed(self, api, db, monkeypatch):
        # Every report of the sitting is gone from its response, and each
        # answers 410 when asked for directly: a real takedown.
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        build(db)
        api.take_down("oral-answer-1")
        api.take_down("bill-1")
        build(db)
        assert not {"oral-answer-1", "bill-1"} & set(slugs(db))
        assert hr.__zeeker_report__["removed"] == 2

    def test_a_failed_probe_does_not_confirm_a_removal(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        build(db)
        api.sittings["2026-12-01"]["reports"] = []
        api.fail["/api/reports/oral-answer-1"] = 503
        api.fail["/api/reports/bill-1"] = 503
        build(db)
        assert {"oral-answer-1", "bill-1"} <= set(slugs(db))

    def test_a_report_that_moved_sitting_is_not_duplicated(self, api, db):
        build(db)
        api.add_sitting("2026-12-11", [listing("bill-1", "Evidence (Amendment) Bill", "bill")])
        assert build(db) == []
        assert slugs(db).count("bill-1") == 1


class TestFailures:
    def test_a_failed_sitting_stalls_the_backfill_there(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        api.fail["/api/sittings/2025-09-05"] = 503
        rows = build(db)
        # Nothing older than the failed sitting was fetched past it.
        assert {r["sitting_date"] for r in rows} == {"2026-12-01", "2026-02-03"}
        del api.fail["/api/sittings/2025-09-05"]
        assert {r["sitting_date"] for r in build(db)} == {"2025-09-05", "1955-04-22"}

    def test_an_unreachable_api_is_a_blocked_skip(self, api, db):
        api.fail["/api/sittings"] = 503
        with pytest.raises(Skip) as skipped:
            build(db)
        assert skipped.value.kind == "blocked"

    def test_three_failures_in_a_row_abort_but_keep_what_was_found(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        build(db)
        for n in range(4):
            day = f"2026-12-{5 + n:02d}"
            api.add_sitting(day, [listing(f"new-{n}", f"New {n}", "motion")])
            if n < 3:
                api.fail[f"/api/sittings/{day}"] = 500
        rows = build(db)  # newest first: 08 succeeds, then 07, 06, 05 fail
        assert [r["report_slug"] for r in rows] == ["new-3"]
        assert "discovery aborted" in hr.__zeeker_report__["notes"]


class TestDetail:
    def test_fills_detail_columns(self, api, db):
        api.reports["bill-1"]["bill"] = {
            "title": "Evidence (Amendment) Bill",
            "bill_text_url": "",
            "acts": [
                {"sso_code": "EA1893", "title": "Evidence Act 1893", "is_made_by_bill": False}
            ],
        }
        build(db)
        build(db)
        bill = row(db, "bill-1")
        assert bill["official_record_url"].endswith("reportid=bill-1")
        assert json.loads(bill["speakers"]) == ["Member One", "Member Two"]
        assert bill["bill_title"] == "Evidence (Amendment) Bill"
        assert json.loads(bill["acts"]) == [{"sso_code": "EA1893", "title": "Evidence Act 1893"}]
        assert "Mr Member One (Somewhere): I ask about" in bill["content_text"]
        assert bill["detail_fetched_at"]
        assert row(db, "atbp-1")["content_text"] == ""  # no text, but detailed

    def test_bills_first_then_newest(self, api, db, monkeypatch):
        build(db)
        monkeypatch.setattr(hr, "DETAIL_MAX_PER_RUN", 2)
        monkeypatch.setattr(hr, "RECHECK_PER_RUN", 0)
        api.requests.clear()
        build(db)
        fetched = [r for r in api.requests if r.startswith("/api/reports/")]
        assert fetched == ["/api/reports/bill-1", "/api/reports/motion-1"]
        assert hr.__zeeker_report__["detail_backlog"] == 3

    def test_older_slugs_are_fetched_encoded(self, api, db):
        build(db)
        build(db)
        assert row(db, "old#1#")["detail_fetched_at"]

    def test_gone_report_is_deleted(self, api, db, monkeypatch):
        build(db)
        monkeypatch.setattr(hr, "RECHECK_DAYS", 0)
        monkeypatch.setattr(hr, "RECHECK_PER_RUN", 0)
        api.take_down("motion-1")
        del api.reports["atbp-1"]
        build(db)
        assert slugs(db) == ["bill-1", "old#1#", "oral-answer-1"]
        assert hr.__zeeker_report__["removed"] == 2

    def test_text_is_not_stored_when_indexing_is_off(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "INDEX_TEXT", False)
        build(db)
        build(db)
        assert {r["content_text"] for r in db[hr.TABLE].rows} == {""}
        assert json.loads(row(db, "bill-1")["speakers"]) == ["Member One", "Member Two"]

    def test_three_failures_in_a_row_stop_the_phase(self, api, db, monkeypatch):
        build(db)
        monkeypatch.setattr(hr, "RECHECK_DAYS", 0)
        monkeypatch.setattr(hr, "RECHECK_PER_RUN", 0)
        for slug in ("bill-1", "motion-1", "oral-answer-1", "atbp-1"):
            api.fail[f"/api/reports/{slug}"] = 500
        build(db)
        report = hr.__zeeker_report__
        assert report["failed"] == 3 and report["detailed"] == 0
        assert report["detail_backlog"] == 5

    def test_disabled(self, api, db, monkeypatch):
        monkeypatch.setattr(hr, "DETAIL_ENABLED", False)
        build(db)
        api.requests.clear()
        build(db)
        assert not [r for r in api.requests if r.startswith("/api/reports/")]
        assert hr.__zeeker_report__["detail_backlog"] == 5


class TestSummaries:
    def test_written_with_the_detail_when_an_llm_is_configured(self, api, db, llm):
        build(db)
        build(db)
        assert row(db, "bill-1")["zeeker_summary"] == "Summary of Evidence (Amendment) Bill."
        assert row(db, "atbp-1")["zeeker_summary"] is None  # no text to summarise
        assert "atbp-1" not in llm.calls
        assert hr.__zeeker_report__["summarised"] == 4

    def test_without_stored_text_the_summary_comes_from_the_fetched_text(
        self, api, db, llm, monkeypatch
    ):
        monkeypatch.setattr(hr, "INDEX_TEXT", False)
        build(db)
        build(db)
        bill = row(db, "bill-1")
        assert bill["content_text"] == "" and bill["zeeker_summary"].startswith("Summary of")

    def test_backlog_is_summarised_later_from_stored_text(self, api, db, monkeypatch):
        build(db)
        build(db)  # detailed with no LLM configured
        assert row(db, "bill-1")["zeeker_summary"] is None
        llm = FakeLlm()
        monkeypatch.setattr(hr.hansard_summary, "make_client", lambda: llm)
        monkeypatch.setattr(hr.hansard_summary, "summarise", llm.summarise)
        monkeypatch.setattr(hr, "SUMMARY_MAX_PER_RUN", 2)
        build(db)
        assert llm.calls == ["bill-1", "motion-1"]
        assert hr.__zeeker_report__["summary_backlog"] == 2

    def test_one_budget_covers_both_phases(self, api, db, llm, monkeypatch):
        build(db)
        monkeypatch.setattr(hr, "SUMMARY_MAX_PER_RUN", 3)
        build(db)
        assert len(llm.calls) == 3

    def test_a_failed_summary_keeps_the_detail(self, api, db, llm):
        build(db)
        llm.error = TimeoutError("endpoint down")
        build(db)
        bill = row(db, "bill-1")
        assert bill["detail_fetched_at"] and bill["zeeker_summary"] is None

    def test_disabled(self, api, db, llm, monkeypatch):
        monkeypatch.setattr(hr, "SUMMARY_ENABLED", False)
        build(db)
        build(db)
        assert llm.calls == []


def test_report_counters_are_ints_and_notes_is_a_string(api, db):
    build(db)
    report = dict(hr.__zeeker_report__)
    notes = report.pop("notes")
    assert isinstance(notes, str) and "API requests" in notes
    assert all(isinstance(v, int) and not isinstance(v, bool) for v in report.values())
    assert report["sittings"] == 4
