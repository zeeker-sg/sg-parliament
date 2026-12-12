"""An in-memory Open Hansard API for tests, shaped like the real responses.

Field names follow the API's own schemas (openhansard/hansard,
api/schemas/sitting.py and report.py) and a live response read on
12 December 2026.
"""

from __future__ import annotations

from typing import Dict, List, Optional
from urllib.parse import unquote

import httpx


def listing(slug: str, title: str, report_type: str, speeches: int = 3, text: bool = True) -> dict:
    return {
        "report_slug": slug,
        "title": title,
        "subtitle": "",
        "report_type": report_type,
        "speech_number": speeches,
        "is_text_available": text,
        "division_count": 0,
    }


def speech(n: int, label: str, name: str, text: str) -> dict:
    return {
        "ordinal": n,
        "speaker_label": label,
        "language_note": None,
        "transcript": text,
        "kind": "SPEECH" if name else "PROCEDURAL",
        "person_id": n + 1 if name else None,
        "person_slug": name.lower().replace(" ", "-"),
        "person_name": name,
        "is_shared_role_credit": False,
        "anchor": "",
        "column_start": None,
        "column_note": None,
        "column_suggested": None,
    }


class FakeApi:
    """Sittings and reports held in dicts, served through httpx.MockTransport."""

    def __init__(self):
        self.sittings: Dict[str, dict] = {}
        self.reports: Dict[str, dict] = {}
        self.taken_down: set = set()
        self.fail: Dict[str, int] = {}  # path → status to answer with
        self.requests: List[str] = []
        self.user_agents: List[str] = []

    # -- building the archive -------------------------------------------------
    def add_sitting(self, date: str, reports: List[dict], parliament: int = 15, number: int = 1):
        self.sittings[date] = {
            "sitting_date": date,
            "parliament_number": parliament,
            "volume_number": 96,
            "sitting_number": number,
            "session_number": 1,
            "reports": reports,
            "is_attendance_available": True,
            "attendance": [],
        }
        for report in reports:
            self.add_report(report["report_slug"], date, report)

    def add_report(self, slug: str, date: str, item: dict, **detail) -> None:
        self.reports[slug] = {
            "report_slug": slug,
            "title": item["title"],
            "subtitle": item["subtitle"],
            "report_type": item["report_type"],
            "parliament_number": 15,
            "volume_number": 96,
            "sitting_number": 1,
            "sitting_date": date,
            "official_record_url": f"https://sprs.parl.gov.sg/search/#/sprs3topic?reportid={slug}",
            "is_text_available": item["is_text_available"],
            "speeches": (
                [
                    speech(
                        0,
                        "Mr Member One (Somewhere)",
                        "Member One",
                        f"I ask about {item['title']}.",
                    ),
                    speech(
                        1,
                        "The Minister for Law (Ms Member Two)",
                        "Member Two",
                        "The answer is this.",
                    ),
                    speech(2, "", "", "Question put, and agreed to."),
                ]
                if item["is_text_available"]
                else []
            ),
            "askers": [],
            "bill": None,
            **detail,
        }

    def take_down(self, slug: str) -> None:
        self.taken_down.add(slug)

    # -- serving ---------------------------------------------------------------
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.raw_path.decode().split("?")[0])
        self.requests.append(path + (f"?{request.url.query.decode()}" if request.url.query else ""))
        self.user_agents.append(request.headers.get("User-Agent", ""))
        if path in self.fail:
            return httpx.Response(self.fail[path], json={"detail": "error"})
        if path == "/api/sittings":
            year = request.url.params.get("year")
            found = [
                {
                    "sitting_date": d,
                    "parliament_number": s["parliament_number"],
                    "legislative_assembly_election_year": None,
                    "volume_number": s["volume_number"],
                    "sitting_number": s["sitting_number"],
                    "session_number": s["session_number"],
                    "report_count": len(self._visible(s)),
                    "written_answer_count": 0,
                    "written_statement_count": 0,
                    "chamber_titles": [],
                }
                for d, s in sorted(self.sittings.items())
                if d.startswith(str(year))
            ]
            return httpx.Response(200, json={"sittings": found})
        if path.startswith("/api/sittings/"):
            sitting = self.sittings.get(path.rsplit("/", 1)[1])
            if sitting is None:
                return httpx.Response(404, json={"detail": "sitting.not_found"})
            return httpx.Response(200, json={**sitting, "reports": self._visible(sitting)})
        if path.startswith("/api/reports/"):
            slug = path[len("/api/reports/") :]
            if slug in self.taken_down:
                return httpx.Response(410, json={"detail": "report.taken_down"})
            report: Optional[dict] = self.reports.get(slug)
            if report is None:
                return httpx.Response(404, json={"detail": "report.not_found"})
            return httpx.Response(200, json=report)
        return httpx.Response(404, json={"detail": "not found"})

    def _visible(self, sitting: dict) -> List[dict]:
        return [r for r in sitting["reports"] if r["report_slug"] not in self.taken_down]
