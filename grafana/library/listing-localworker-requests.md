# Listing text: Local worker: every request (PostgreSQL)

Files: `grafana/dashboards/library/localworker-requests.json` (Classic dashboard JSON with `__inputs` and `__requires`).
Screenshots to upload, in this order (real data, 1920x1080, five minutes of gentle load from `dispatcher/tools/repo_audit_load.py`): `screenshots/every-request/1.png` to `3.png` in the repository root.

## Title

Axiworker: Local worker, every request (PostgreSQL log)

## Short description (one line)

The exact wait, delivery time and prefill / decode speed of every single request of the Axiworker local LLM worker, per interval and per session, from PostgreSQL.

## Tags and categories

Axiumine, axiworker, llm, llama.cpp, queue, dispatcher, postgresql, audit. Data source: PostgreSQL.

## Description (README, Markdown)

[Axiworker](https://github.com/Axiumine/axiworker) puts a fair queue, the dispatcher, in front of a small local llama.cpp model that many coding-agent sessions share. Prometheus shows how the queue behaves on average; this dashboard shows **each request**: how long it waited, how long the model took to deliver the answer, how many prompt and answer tokens it had and how fast the model read and generated them. The dispatcher writes one row per request into `dispatcher.request_log`: ids, times and counts only, never prompts or answers.

**What it shows** (18 panels, six rows)

- **The selected time range**: requests, not served, wait p95, delivery p95, prefill and decode median.
- **Latest requests**: the newest 200 requests as a table, with colour on the wait.
- **Every request over time**: one dot per request for wait, delivery time, prefill speed and decode speed, coloured by outcome (served, error, dropped).
- **Per interval**: p50, p95 and max of wait, delivery time, prefill and decode speed (exact `percentile_cont` of the rows, not bucket estimates).
- **Outcomes and the shape of the wait**: requests per interval by outcome, and a histogram of the wait.
- **Sessions**: per agent session, requests, not served, mean and max wait, mean delivery, tokens in (processed and cached) and out.

The variables `Session` and `Queue` (All by default) filter every panel. Every query is read-only (`SELECT`) and tolerates NULLs: speeds and token counts are empty when llama.cpp sent no timings.

**What it needs**

- A PostgreSQL data source (you pick it on import; the built-in PostgreSQL plugin).
- The table `dispatcher.request_log` (part 4 of `dispatcher/schema.sql` in the repository) and the dispatcher with `audit.request_log` switched on, so that it writes the rows.
- A login that can only read it: `deploy/grafana-reader.sql` creates one (read-only session, statement timeout 15 s).

**Import**: Dashboards, New, Import, enter the ID of this page or upload the JSON, choose your PostgreSQL data source for the input `DS_POSTGRESQL`. Needs Grafana 12 or newer. Tested on Grafana 12.2, 13.0 and 13.2 against synthetic rows (every panel returns data without an error); see `docs/grafana-com.md` in the repository.

**Companion dashboard**: "Local worker" shows the queue, load, errors, model speed, GPU and health from Prometheus.

Source, installer, exporter, dispatcher and schema: https://github.com/Axiumine/axiworker. License: AGPL-3.0.

## Revision note (first upload)

First public release of the dashboard.
