"""Tests for resources.openhansard: the paced client and the JSON mapping."""

from __future__ import annotations

import json

import httpx
import openhansard
import pytest

from tests.fake_api import FakeApi, listing, speech


class Clock:
    """A clock that only moves when something sleeps."""

    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(api: FakeApi, clock: Clock = None, **kwargs) -> openhansard.Client:
    clock = clock or Clock()
    return openhansard.Client(
        base_url="https://openhansard.sg/api",
        transport=api.transport(),
        sleep=clock.sleep,
        clock=clock,
        **kwargs,
    )


@pytest.fixture
def api() -> FakeApi:
    api = FakeApi()
    api.add_sitting("2026-11-04", [listing("oral-answer-4257", "Corporate leasing", "oral-answer")])
    return api


class TestClient:
    def test_requests_are_at_least_a_second_apart(self, api):
        clock = Clock()
        client = make_client(api, clock, min_interval=1.2)
        for _ in range(3):
            client.get_json("/sittings/2026-11-04")
        assert clock.sleeps == [pytest.approx(1.2), pytest.approx(1.2)]

    def test_time_already_spent_counts_towards_the_gap(self, api):
        clock = Clock()
        client = make_client(api, clock, min_interval=1.2)
        client.get_json("/sittings/2026-11-04")
        clock.now += 5  # the caller did five seconds of other work
        client.get_json("/sittings/2026-11-04")
        assert clock.sleeps == []

    def test_a_faster_pace_than_the_policy_allows_is_refused(self, api):
        with pytest.raises(ValueError):
            make_client(api, min_interval=0.5)

    def test_identifies_itself(self, api):
        make_client(api).get_json("/sittings/2026-11-04")
        assert api.user_agents == [openhansard.USER_AGENT]
        assert "ZeekerBot" in openhansard.USER_AGENT and "zeeker.sg" in openhansard.USER_AGENT

    def test_404_and_410_are_not_retried(self, api):
        api.take_down("oral-answer-4257")
        client = make_client(api)
        with pytest.raises(openhansard.NotFound):
            client.get_json("/sittings/1999-01-01")
        with pytest.raises(openhansard.Gone):
            client.get_json("/reports/oral-answer-4257")
        assert client.requests == 2

    def test_server_errors_are_retried_then_raised(self, api):
        api.fail["/api/sittings/2026-11-04"] = 503
        client = make_client(api)
        with pytest.raises(openhansard.ApiError, match="HTTP 503"):
            client.get_json("/sittings/2026-11-04")
        assert client.requests == openhansard.MAX_ATTEMPTS

    def test_other_client_errors_are_not_retried(self, api):
        api.fail["/api/sittings/2026-11-04"] = 422
        client = make_client(api)
        with pytest.raises(openhansard.ApiError, match="HTTP 422"):
            client.get_json("/sittings/2026-11-04")
        assert client.requests == 1

    def test_rate_limit_waits_for_retry_after(self):
        answers = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json={})]
        clock = Clock()
        client = openhansard.Client(
            base_url="https://openhansard.sg/api",
            transport=httpx.MockTransport(lambda request: answers.pop(0)),
            sleep=clock.sleep,
            clock=clock,
        )
        assert client.get_json("/refresh") == {}
        assert clock.sleeps[0] == 7.0

    def test_network_errors_are_retried_then_raised(self):
        def boom(request):
            raise httpx.ConnectError("no route")

        clock = Clock()
        client = openhansard.Client(
            base_url="https://openhansard.sg/api",
            transport=httpx.MockTransport(boom),
            sleep=clock.sleep,
            clock=clock,
        )
        with pytest.raises(openhansard.ApiError, match="ConnectError"):
            client.get_json("/refresh")
        assert client.requests == openhansard.MAX_ATTEMPTS

    def test_non_json_body_is_an_api_error(self):
        client = openhansard.Client(
            base_url="https://openhansard.sg/api",
            transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>")),
            sleep=lambda s: None,
        )
        with pytest.raises(openhansard.ApiError, match="not JSON"):
            client.get_json("/refresh")


class TestUrls:
    def test_plain_slug(self):
        assert openhansard.report_url("bill-772") == "https://openhansard.sg/reports/bill-772"

    def test_older_slugs_are_percent_encoded(self):
        slug = "00076215-WA.00077517-WA_3#hansardContent43a6#"
        url = openhansard.report_url(slug)
        assert "#" not in url and url.endswith("%23hansardContent43a6%23")
        assert openhansard.report_path(slug).startswith("/reports/00076215-WA")

    def test_an_encoded_slug_reaches_the_api_whole(self, api):
        slug = "019_20111122_S0015_T0002#x#"
        api.add_sitting("2011-11-22", [listing(slug, "An older report", "oral-answer")])
        report = make_client(api).get_json(openhansard.report_path(slug))
        assert report["report_slug"] == slug


class TestRowsFromSitting:
    def test_one_row_per_report_with_every_column(self, api):
        (row,) = openhansard.rows_from_sitting(api.sittings["2026-11-04"], "NOW")
        assert list(row) == list(openhansard.ALL_COLUMNS)
        assert row["report_slug"] == "oral-answer-4257"
        assert row["source_url"] == "https://openhansard.sg/reports/oral-answer-4257"
        assert row["id"] == openhansard.make_id(row["source_url"])
        assert (row["sitting_date"], row["parliament_number"], row["sitting_number"]) == (
            "2026-11-04",
            15,
            1,
        )
        assert (row["speech_count"], row["is_text_available"]) == (3, 1)
        assert row["created_at"] == row["checked_at"] == "NOW"
        assert row["detail_fetched_at"] is None and row["zeeker_summary"] is None
        assert row["content_text"] is None

    def test_missing_optional_numbers_are_null(self):
        sitting = {
            "sitting_date": "1955-04-22",
            "parliament_number": 0,
            "volume_number": 1,
            "sitting_number": None,
            "session_number": None,
            "reports": [listing("old-1", "Election of Speaker", "speaker", text=False)],
        }
        (row,) = openhansard.rows_from_sitting(sitting, "NOW")
        assert row["parliament_number"] == 0
        assert row["sitting_number"] is None and row["session_number"] is None
        assert row["is_text_available"] == 0

    def test_reports_without_a_slug_and_repeats_are_dropped(self):
        sitting = {
            "sitting_date": "2026-01-12",
            "reports": [
                listing("a-1", "A", "motion"),
                listing("a-1", "A again", "motion"),
                listing("", "No slug", "motion"),
            ],
        }
        rows = openhansard.rows_from_sitting(sitting, "NOW")
        assert [r["title"] for r in rows] == ["A"]

    def test_a_sitting_with_no_reports(self):
        assert openhansard.rows_from_sitting({"sitting_date": "2026-01-12"}, "NOW") == []


class TestDetailFields:
    REPORT = {
        "official_record_url": "https://sprs.parl.gov.sg/search/#/sprs3topic?reportid=bill-772",
        "speeches": [
            speech(0, "The Minister for Law (Ms Member Two)", "Member Two", "I beg to move."),
            speech(1, "The Minister for Law (Ms Member Two)", "Member Two", "The Bill does this."),
            speech(2, "Mr Member One (Somewhere)", "Member One", "I support the Bill."),
            speech(3, "", "", "Question put, and agreed to."),
            speech(4, "The Minister for Law (Ms Member Two)", "Member Two", "  "),
        ],
        "askers": [{"person_id": 9, "person_slug": "x", "person_name": "Member Three"}],
        "bill": {
            "title": "Public Sector (Governance) (Amendment) Bill",
            "bill_text_url": "https://example.test/bill.pdf",
            "acts": [
                {
                    "sso_code": "PSGA2018",
                    "title": "Public Sector (Governance) Act 2018",
                    "is_made_by_bill": False,
                },
                {"sso_code": "", "title": "No code"},
            ],
        },
    }

    def test_fields(self):
        fields = openhansard.detail_fields(self.REPORT, index_text=True)
        assert set(fields) == set(openhansard.DETAIL_COLUMNS)
        assert fields["official_record_url"].startswith("https://sprs.parl.gov.sg/")
        assert json.loads(fields["speakers"]) == ["Member Two", "Member One"]
        assert json.loads(fields["askers"]) == ["Member Three"]
        assert fields["bill_title"] == "Public Sector (Governance) (Amendment) Bill"
        assert json.loads(fields["acts"]) == [
            {"sso_code": "PSGA2018", "title": "Public Sector (Governance) Act 2018"}
        ]

    def test_text_groups_paragraphs_under_one_speaker_label(self):
        text = openhansard.detail_fields(self.REPORT, index_text=True)["content_text"]
        assert text == (
            "The Minister for Law (Ms Member Two): I beg to move.\n\n"
            "The Bill does this.\n\n"
            "Mr Member One (Somewhere): I support the Bill.\n\n"
            "Question put, and agreed to."
        )

    def test_text_is_not_kept_when_indexing_is_off(self):
        fields = openhansard.detail_fields(self.REPORT, index_text=False)
        assert fields["content_text"] == ""
        assert json.loads(fields["speakers"]) == ["Member Two", "Member One"]

    def test_a_report_with_nothing_in_it(self):
        fields = openhansard.detail_fields({}, index_text=True)
        assert fields == {
            "official_record_url": "",
            "speakers": "[]",
            "askers": "[]",
            "bill_title": "",
            "bill_text_url": "",
            "acts": "[]",
            "content_text": "",
        }


def test_open_hansard_agreement_is_reflected_in_the_metadata():
    """Open Hansard's maintainer agreed on 19 December 2026 on condition of this
    attribution, word for word, and of summaries marked as Zeeker's own."""
    import tomllib
    from pathlib import Path

    toml = tomllib.loads((Path(__file__).parent.parent / "zeeker.toml").read_text())
    # The Datasette page prints this field under the label "Source".
    assert toml["project"]["source"] == (
        "Parliament of Singapore's Official Report, via Open Hansard (openhansard.sg), "
        "an unofficial archive."
    )
    columns = toml["resource"]["hansard_reports"]["columns"]
    assert "summary" not in columns
    assert columns["zeeker_summary"].startswith("Zeeker's own summary, not Open Hansard's")
    assert "zeeker_summary" in openhansard.ALL_COLUMNS
    assert "zeeker_summary" in toml["resource"]["hansard_reports"]["fts_fields"]
