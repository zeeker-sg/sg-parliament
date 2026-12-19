"""Client for the Open Hansard API, and the mapping from its JSON to index rows.

Open Hansard (https://openhansard.sg) is an independent, unofficial archive
of Singapore's parliamentary record, built from Parliament's own search
system. Its read-only JSON API needs no key. This module is the only place
that talks to it.

Access rules, from https://openhansard.sg/about/policies and the API guide:

- At most one request a second for an operator, across all of its scripts.
- A User-Agent that names the operator and gives a contact.
- Search has its own stricter limit. This client never calls search.

``Client`` paces every request to ``MIN_INTERVAL`` and refuses a setting
below one second, so no caller can break the first rule by accident.

The API is unversioned: fields can change, a report that was taken down
answers 410, and a merged person id answers 404. The mapping functions
read only the fields they need and tolerate missing ones.

The words of the reports belong to the Parliament of Singapore, whose terms
of use restrict reproduction. What this project keeps of them, and what it
does not publish, is set out in the ``hansard_reports`` module.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

import httpx

SITE_BASE = "https://openhansard.sg"
API_BASE = os.environ.get("HANSARD_API_BASE", f"{SITE_BASE}/api").rstrip("/")
# Names the operator and gives a contact, as the access policy asks. Set
# HANSARD_CONTACT to an email address so the maintainers can reach a person.
_CONTACT = os.environ.get("HANSARD_CONTACT", "").strip()
USER_AGENT = os.environ.get("HANSARD_USER_AGENT", "").strip() or (
    "ZeekerBot/1.0 (+https://data.zeeker.sg" + (f"; {_CONTACT}" if _CONTACT else "") + ")"
)
POLICY_MIN_INTERVAL = 1.0
MIN_INTERVAL = max(POLICY_MIN_INTERVAL, float(os.environ.get("HANSARD_MIN_INTERVAL", "1.2")))
REQUEST_TIMEOUT = 30.0
MAX_ATTEMPTS = 3
MAX_RETRY_AFTER = 120.0


class ApiError(Exception):
    """The API could not be read: network failure, 5xx, or 429 after retries."""


class NotFound(ApiError):
    """404: no such sitting or report."""


class Gone(ApiError):
    """410: the report was taken down."""


def make_id(*elements: str) -> str:
    """Opaque row id: 12 hex chars of a SHA-256, as in other Zeeker projects."""
    joined = "|".join(str(e) for e in elements)
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


def report_url(slug: str) -> str:
    """The report's page on Open Hansard. Older slugs contain ``#``."""
    return f"{SITE_BASE}/reports/{quote(slug, safe='')}"


def report_path(slug: str) -> str:
    return f"/reports/{quote(slug, safe='')}"


class Client:
    """Paced, identified GETs against the API.

    ``transport``, ``sleep`` and ``clock`` exist for tests. In production
    they are httpx's default transport, ``time.sleep`` and
    ``time.monotonic``.
    """

    def __init__(
        self,
        *,
        base_url: str = API_BASE,
        min_interval: float = MIN_INTERVAL,
        transport: Optional[httpx.BaseTransport] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        if min_interval < POLICY_MIN_INTERVAL:
            raise ValueError(
                f"min_interval {min_interval} breaks Open Hansard's limit of one request a second"
            )
        self.min_interval = min_interval
        self.requests = 0
        self._sleep = sleep
        self._clock = clock
        self._last: Optional[float] = None
        self._http = httpx.Client(
            base_url=base_url,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
            transport=transport,
        )

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _pace(self) -> None:
        if self._last is not None:
            wait = self.min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """GET ``path`` and return its JSON.

        Raises ``NotFound`` on 404 and ``Gone`` on 410 at once: asking again
        will not change the answer. A 429 waits for ``Retry-After``; a 5xx
        or a network error backs off. After ``MAX_ATTEMPTS`` the last
        failure is raised as ``ApiError``. Retries are paced like any other
        request.
        """
        error = "no attempt made"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._pace()
            self.requests += 1
            try:
                response = self._http.get(path, params=params)
            except httpx.RequestError as exc:
                error = f"{type(exc).__name__}: {exc}"
            else:
                status = response.status_code
                if status == 200:
                    try:
                        return response.json()
                    except json.JSONDecodeError as exc:
                        raise ApiError(f"{path}: response is not JSON ({exc.msg})") from exc
                if status == 404:
                    raise NotFound(f"{path}: 404")
                if status == 410:
                    raise Gone(f"{path}: 410")
                error = f"HTTP {status}"
                if status == 429:
                    self._sleep(_retry_after(response))
                    continue
                if status < 500:
                    break  # another 4xx: our request is wrong, do not repeat it
            if attempt < MAX_ATTEMPTS:
                self._sleep(min(2.0**attempt, 10.0))
        raise ApiError(f"{path}: {error}")


def _retry_after(response: httpx.Response) -> float:
    try:
        seconds = float(response.headers.get("Retry-After", ""))
    except ValueError:
        seconds = 30.0
    return max(1.0, min(seconds, MAX_RETRY_AFTER))


# ---------------------------------------------------------------------------
# JSON → rows
# ---------------------------------------------------------------------------

# Every column of hansard_reports, in table order. Discovery fills the first
# group; the rest stay None until the detail and summary phases reach the
# row. Rows always carry every key, so the first insert fixes the schema.
DISCOVERY_COLUMNS = (
    "id",
    "report_slug",
    "title",
    "subtitle",
    "report_type",
    "sitting_date",
    "parliament_number",
    "volume_number",
    "sitting_number",
    "session_number",
    "speech_count",
    "division_count",
    "is_text_available",
    "source_url",
)
DETAIL_COLUMNS = (
    "official_record_url",
    "speakers",
    "askers",
    "bill_title",
    "bill_text_url",
    "acts",
    "content_text",
)
STATE_COLUMNS = ("zeeker_summary", "created_at", "checked_at", "detail_fetched_at")
ALL_COLUMNS = DISCOVERY_COLUMNS + DETAIL_COLUMNS + STATE_COLUMNS

# Listing fields a re-check compares. A change in the last two means the
# report's text changed, so its detail is fetched again.
COMPARED_COLUMNS = (
    "title",
    "subtitle",
    "report_type",
    "division_count",
    "speech_count",
    "is_text_available",
)
TEXT_SIGNAL_COLUMNS = ("speech_count", "is_text_available")


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def rows_from_sitting(sitting: Dict[str, Any], now: str) -> List[Dict[str, Any]]:
    """One row per report of a ``GET /sittings/{date}`` response.

    A report with no slug is dropped: without it there is no link and no
    way to fetch its detail. Taken-down reports are already absent from
    this response, which is how a re-check finds them.
    """
    date = _text(sitting.get("sitting_date"))
    rows: List[Dict[str, Any]] = []
    seen = set()
    for report in sitting.get("reports") or []:
        slug = _text(report.get("report_slug"))
        if not slug or slug in seen:
            continue
        seen.add(slug)
        url = report_url(slug)
        row: Dict[str, Any] = dict.fromkeys(ALL_COLUMNS)
        row.update(
            id=make_id(url),
            report_slug=slug,
            title=_text(report.get("title")),
            subtitle=_text(report.get("subtitle")),
            report_type=_text(report.get("report_type")),
            sitting_date=date,
            parliament_number=_int(sitting.get("parliament_number")),
            volume_number=_int(sitting.get("volume_number")),
            sitting_number=_int(sitting.get("sitting_number")),
            session_number=_int(sitting.get("session_number")),
            speech_count=_int(report.get("speech_number")) or 0,
            division_count=_int(report.get("division_count")) or 0,
            is_text_available=1 if report.get("is_text_available") else 0,
            source_url=url,
            created_at=now,
            checked_at=now,
        )
        rows.append(row)
    return rows


def _names(people: Any) -> List[str]:
    """Distinct non-empty ``person_name`` values, in first-seen order."""
    out: List[str] = []
    for person in people or []:
        name = _text(person.get("person_name")) if isinstance(person, dict) else ""
        if name and name not in out:
            out.append(name)
    return out


def transcript_text(report: Dict[str, Any]) -> str:
    """The report's text as one string: each paragraph under its speaker label.

    The API calls each paragraph a speech; ``transcript`` is Markdown and is
    kept as it is. Consecutive paragraphs by one speaker share one label.
    """
    parts: List[str] = []
    previous = None
    for speech in report.get("speeches") or []:
        body = _text(speech.get("transcript"))
        if not body:
            continue
        label = _text(speech.get("speaker_label")) or _text(speech.get("person_name"))
        if label and label != previous:
            parts.append(f"{label}: {body}")
        else:
            parts.append(body)
        previous = label
    return "\n\n".join(parts)


def detail_fields(report: Dict[str, Any], *, index_text: bool) -> Dict[str, Any]:
    """Columns the detail phase sets, from a ``GET /reports/{slug}`` response.

    ``content_text`` is "" when the text is not kept (``index_text`` off) or
    the report has none, so a NULL there always means "detail not fetched".
    """
    bill = report.get("bill") if isinstance(report.get("bill"), dict) else None
    acts = [
        {"sso_code": _text(a.get("sso_code")), "title": _text(a.get("title"))}
        for a in ((bill or {}).get("acts") or [])
        if isinstance(a, dict) and _text(a.get("sso_code"))
    ]
    speakers = _names(report.get("speeches"))
    askers = _names(report.get("askers"))
    return {
        "official_record_url": _text(report.get("official_record_url")),
        "speakers": json.dumps(speakers, ensure_ascii=False),
        "askers": json.dumps(askers, ensure_ascii=False),
        "bill_title": _text((bill or {}).get("title")),
        "bill_text_url": _text((bill or {}).get("bill_text_url")),
        "acts": json.dumps(acts, ensure_ascii=False),
        "content_text": transcript_text(report) if index_text else "",
    }
