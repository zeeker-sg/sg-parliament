# sg-parliament

A thin index of Singapore's parliamentary record (Hansard), 1955 to the present,
for [data.zeeker.sg](https://data.zeeker.sg). One table, `hansard_reports`: one row
per report, a report being one item of business in a sitting (a question and its
answer, a Bill at one stage, a motion, a statement).

The data comes from the [Open Hansard](https://openhansard.sg) API, an independent,
unofficial archive built from Parliament's own search system.

Source: Parliament of Singapore's Official Report, via Open Hansard (openhansard.sg),
an unofficial archive.

## What a row holds, and what it does not

A row points to a report; it does not reproduce it.

- Title, type, sitting date, Parliament and sitting numbers
- Who spoke and who asked, as Open Hansard links the printed names to members
- The Bill the report is a stage of, and the Acts that Bill made or amended
- Zeeker's own AI-generated summary of about 100 words, in `zeeker_summary` (when
  an LLM is configured). It is written by Zeeker's model, not by Open Hansard or
  Parliament, and may contain errors.
- Links to the report on Open Hansard and on Parliament's own system

The words of the record belong to the Parliament of Singapore, whose
[terms of use](https://www.parliament.gov.sg/terms-of-use) restrict reproduction.
They are not published here. By default the text is kept in a `content_text` column
so full-text search can find a report by what was said; the Zeeker platform strips
that column from every response, as it does for judgment text. Set
`HANSARD_INDEX_TEXT=0` to keep no text at all.

This project is not affiliated with, and is not endorsed by, the Parliament of
Singapore or Open Hansard. Quote speeches from the Official Report on Parliament's
system (`official_record_url`), which is the authoritative record.

## Running it

```bash
uv sync
cp .env.example .env          # optional: contact address, LLM endpoint, S3
uv run zeeker build --setup-fts
```

No environment variable is required. The first build starts at the newest sitting
and works backwards, 300 sittings a run by default, so the index is useful from the
first run and complete after about six. Each later build:

1. picks up sittings published since the last run;
2. re-checks every sitting of the last 30 days, and 60 older ones in rotation, adding
   reports that appeared and deleting rows for reports Open Hansard has taken down;
3. fetches detail for up to 300 reports that lack it, Bills and motions first;
4. writes summaries, if `LLM_BASE_URL` is set.

A normal daily run takes about seven minutes, nearly all of it waiting: Open Hansard
allows scripts one request a second, and this client keeps to 1.2 seconds.

See [RUNBOOK.md](RUNBOOK.md) for schedules, expected output, failure modes and the
queries that show progress, and [CLAUDE.md](CLAUDE.md) for design notes.

## Tests

```bash
uv run pytest
```

The suite is offline. `tests/fake_api.py` is an in-memory Open Hansard API shaped
like the real responses, and `tests/conftest.py` fails any test that opens a socket.

## Being a good client

Open Hansard is run by volunteers. Before pointing a new deployment at it:

- Set `HANSARD_CONTACT` to an address a person reads. It goes in the User-Agent.
- Do not run two builds at once. The limit is per operator, not per script.
- Leave `HANSARD_MIN_INTERVAL` alone. A value below one second is ignored.
- Schedule daily runs after 06:00 Singapore time, once Open Hansard's morning
  refresh and cache have updated.
- Tell the maintainers what you are building (contact@openhansard.sg). The full
  detail backfill is about 47,000 requests. Zeeker's own deployment was agreed with
  them on 19 December 2026.
