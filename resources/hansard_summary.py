"""AI summaries of parliamentary reports, for browsing and search.

A summary says what a report is about: what was asked, moved or debated,
and who spoke. It is written by this project's LLM, not by Parliament or
Open Hansard, and may contain errors.

The prompt asks for description only. Open Hansard publishes no analysis of
the record (no comparisons between parties, no verdicts on members), and an
index built on it should not smuggle one in through a summary.

Any OpenAI-compatible endpoint works (``LLM_BASE_URL``, ``LLM_API_KEY``,
``LLM_MODEL``). With ``LLM_BASE_URL`` unset there are no summaries and the
build is otherwise unaffected.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Optional

MAX_INPUT_CHARS = int(os.environ.get("HANSARD_SUMMARY_MAX_INPUT_CHARS", "8000"))
MAX_SUMMARY_CHARS = 1200
MIN_SUMMARY_WORDS = 12

SYSTEM_PROMPT = """You summarise items from the official report of Singapore's Parliament for a \
searchable index used by lawyers and researchers.

Write one paragraph of at most 100 words. Say what the item is (a question and answer, a Bill \
at a named stage, a motion, a statement), what it is about, and who spoke, using the names and \
offices given. Name any Bill, Act, section or scheme mentioned, because people search for those.

Describe; do not evaluate. Do not say whether an answer was adequate, who was right, or what a \
speaker's position implies. Use only what the text says. Reply with the paragraph only."""


def make_client():
    """An OpenAI-compatible client, or None when ``LLM_BASE_URL`` is unset."""
    base_url = os.environ.get("LLM_BASE_URL", "").strip()
    if not base_url:
        return None
    from openai import OpenAI

    api_key = os.environ.get("LLM_API_KEY", "").strip() or "not-needed"
    return OpenAI(base_url=base_url, api_key=api_key, max_retries=2, timeout=120.0)


def resolve_model(default: str = "llama3.1:8b") -> str:
    return os.environ.get("LLM_MODEL", "").strip() or default


def summary_input(row: Dict[str, Any], text: str) -> str:
    """Header lines plus the opening of the text, within the input budget."""
    header = [f"Title: {row.get('title') or ''}"]
    if row.get("subtitle"):
        header.append(f"Subtitle: {row['subtitle']}")
    header.append(f"Type: {row.get('report_type') or ''}")
    header.append(f"Sitting date: {row.get('sitting_date') or ''}")
    return "\n".join(header) + "\n\n" + text[:MAX_INPUT_CHARS]


def summarise(client, model: str, row: Dict[str, Any], text: str) -> Optional[str]:
    """A summary of ``text``, or None when there is nothing to summarise.

    Raises on an LLM error, and ``ValueError`` on an empty or stub reply,
    so the caller can leave the row for a later run.
    """
    if not text or not text.strip():
        return None
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": summary_input(row, text)},
        ],
        temperature=0.0,
        max_tokens=400,
    )
    content = response.choices[0].message.content or ""
    summary = re.sub(r"\s+", " ", content).strip()
    if len(summary.split()) < MIN_SUMMARY_WORDS:
        raise ValueError(f"summary too short: {summary!r}")
    return summary[:MAX_SUMMARY_CHARS]
