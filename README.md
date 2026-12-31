# Job explorer

Python CLI that crawls job sources from HTTP requests in `config.json`, scores each opening against local DOCX resumes with [sentence-transformers](https://www.sbert.net/), and writes a ranked report (new vs previously seen) as HTML and JSON files.

There is no database. A job is previous when its id appears in any JSON report in `reports/` (or `reports_dir` in config). Resume fingerprints and cached scores come from the newest seven of those files.

See [issue #1](https://github.com/HrrrXppp/job-explorer/issues/1) and the [implementation plan](.cursor/skills/job-explorer/implementation-plan.md).

## Install

Python 3.11+.

```bash
uv sync --extra dev --extra ml
```

`[ml]` installs `sentence-transformers` (needed for a real run). Tests mock the encoder and only need `--extra dev`. Dependencies are locked in `uv.lock`.

The repo includes a working `config.json`. Point `resumes[].path` at your DOCX files. Do not commit resumes, `.env`, or files under `reports/`.

## Run

```bash
uv run job-explorer --config config.json
```

Each run writes a pair of files named with the UTC date and time, for example:

- `reports/job-explorer-2026-09-15T013600Z.html`
- `reports/job-explorer-2026-09-15T013600Z.json`

To seed previous positions (for example the last Gmail `job-explorer-state.json` attachment), copy that file into `reports/` before the first run. A file named `job-explorer-state.json` is read the same way as a dated JSON report.

## How a run works

1. Load `config.json` (search sources and resume paths) and any `${VARS}` from the environment.
2. Read every JSON report in `reports_dir`. A position id in any of them is previous; fingerprints and cached scores come from the newest seven. A job URL that shows up in more than one source is kept once. One failed search or detail request is logged and skipped; the rest of the run continues.
3. Hash each resume file (SHA-256) and compare to fingerprints in that state.
4. Execute each source’s **search** request and extract job items with per-source rules. The CLI sends those requests with `curl`, because Workday’s Cloudflare front answers Python’s HTTP client with a challenge page and status 429. Wait `request_delay_seconds` (default 2) between HTTP requests, including detail calls and retries, so sources are not called back-to-back. A 429 waits 8 seconds before the first retry and 16 seconds before the second, or longer when the response includes `Retry-After`. If `title_contains_any` is a non-empty list, keep a position only when its title contains one of those strings, in any letter case. Skipped titles are logged after the skip count.
5. Issue **detail** requests when the job has never been cached in the newest seven reports, or the resumes changed. Other previous jobs reuse cached scores (no detail HTTP).
6. Score fetched descriptions against resumes (cosine similarity as a percent).
7. Write one HTML report and one JSON state file: **New positions** then **Previous positions**, each sorted by match percent descending. Matches at **20% or below** are omitted from the HTML (and visible counts) but stay in the JSON so they remain processed.

## Configuration

| Location | Contents |
|----------|----------|
| `config.json` | `user_agent`, `request_delay_seconds`, resume paths, source HTTP requests, extract/detail rules, optional model name, `reports_dir`, optional `title_contains_any` |
| Environment | Any `${VARS}` used in request headers |

### User-Agent (all requests)

Set `user_agent` once. It is sent on every search and detail request (advertise yourself here). Per-source `headers` do not need to repeat it.

```json
"user_agent": "Your Name (you@example.com; https://github.com/you) — open to backend roles"
```

### Matching

- Resumes are `.docx` files on disk.
- Default local model: `sentence-transformers/all-MiniLM-L6-v2`. The first run downloads it into `.models/` next to `config.json`; later runs load that snapshot and do not contact Hugging Face.
- Score is `max(0, cosine) * 100`, one decimal. With several resumes, the sort key is the best score.

## Tests

```bash
uv sync --extra dev
uv run pytest
```

Default CI mocks HTTP (no live job sites).

## License

[Apache License 2.0](LICENSE)
