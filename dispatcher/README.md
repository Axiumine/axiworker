# LLM request dispatcher

A small asyncio service that sits in front of local inference-engine models (llama.cpp's `llama-server` in the reference setup) and lets **a fixed number of requests** reach each model: **one at a time** by default, or `parallel` at once (see "Parallel slots").
Many agent sessions (for example through the axiworker MCP server) send OpenAI-style requests to one address; the dispatcher routes
them by the `model` field to the queue of that model (one queue per model; the example has one, LIGHT), orders them fairly, and answers each caller.

```mermaid
flowchart TD
    A["Agent sessions<br/>(any client, X-Client-Id = session)"] --> D
    D["Dispatcher 127.0.0.1:8090<br/>auth, routing by model, queues, metrics"]
    D -->|"queue LIGHT<br/>parallel requests in flight (default 1)"| L["Inference engine :8091<br/>small model, -np = parallel (default 1)"]
```

> **Engines.** The queue speaks plain OpenAI-style HTTP and does not care which agent sends the requests. The reference engine is llama.cpp's `llama-server` (tested, `-np 1` by default; `-np N` with `queues.<NAME>.parallel` = N): the health cache uses its `/health`, `/props` and `/slots`, and the per-request speed columns use its `timings` (or the OpenAI `usage` when `timings` is missing, see "Request log"). Other engines are not tested here; where an engine lacks those endpoints, expect the health cache and the speed columns to be empty or wrong until it is adapted.

No broker: the queues live in the process (every request is synchronous, so a
restart only drops the waiting requests; callers see a closed connection and retry).

Python 3.13, standard library only, plus, for the audit log only, psycopg 3 (Debian package
`python3-psycopg`, version 3.2.6 with the C implementation). **Use `/usr/bin/python3`**: the `python3` first in an interactive PATH may be
a conda or virtualenv Python that lacks psycopg. No pip install, no aiohttp/httpx: the HTTP server and the upstream client are
written on asyncio streams (`httpio.py`).

## Files

| File | What |
|---|---|
| `dispatcher.py` | entry point: HTTP routing, auth, handlers, accounting |
| `scheduler.py` | the queue policy (pure, clock injected, no I/O) |
| `httpio.py` | HTTP/1.1 server connection and upstream client |
| `upstream.py` | one inference engine (llama-server): key, background health/models/props/slots cache |
| `config.py` | strict JSON config validation |
| `metrics.py` | Prometheus text output |
| `audit.py` | audit log and per-request log: bounded buffer, batch writer, PostgreSQL sink (psycopg), local spool and replay |
| `timings.py` | reads the token counts and speeds (llama-server `timings` / `usage`) from the end of an answer; bounded, numbers only |
| `schema.sql` | the audit table, the per-request log table (part 4) and their roles (applied by an admin on the cluster) |
| `tools/` | helper scripts (`pg_secret.py`: password verifier for the audit login; `check_request_log.py`: sends test requests and checks one `request_log` row for each; `repo_audit_load.py`: gentle, useful load, a read-only yes/no audit of a git repository by simulated low-priority sessions, for demos and dashboards) |
| `config.example.json` | example config: LIGHT :8091, listening on 127.0.0.1:8090 |
| `dispatcher.service` | example systemd unit for the full dispatcher (LIGHT queue, audit database); copy and adjust it |
| `tests/` | mock inference engine, end-to-end tests (`test_dispatcher.py`), deterministic scheduler tests, audit tests (`test_audit.py`), per-request log and speed metrics (`test_requestlog.py`), regression tests of the security review (`test_security.py`) |

## Run and test

```
/usr/bin/python3 dispatcher.py config.json --check-config   # validates the config and the key files, exits 0 or 2
/usr/bin/python3 dispatcher.py config.json                  # runs; SIGTERM stops gracefully, SIGHUP re-reads the key files

DISPATCHER_TEST_TMP=<dir for throwaway keys> /usr/bin/python3 -m unittest discover -s tests -v
```

The tests use only 127.0.0.1 ports 18100-18110 and generate throwaway keys per test. The audit tests use a fake sink and need no database.
Tests against a real PostgreSQL are skipped unless `DISPATCHER_PG_TEST=1` (see "Audit log").

## How a request is handled

1. **Headers first, body later.** The caller's `Authorization: Bearer <key>` is checked as soon as the headers are in, before the body is read.
   Only `GET /health` is public (like llama-server).
2. **Routing.** The JSON `model` picks the queue through the alias lists in the config. Unknown model: 404. Missing model: the
   `default_queue` when configured, else 400. If the queue has `upstream_model`, the model name sent upstream is replaced by it.
3. **Class, client, deadline** (see the headers below), then the request enters its queue. A full queue answers 429 with `Retry-After`.
   Every queued request gets a request id (uuid4), returned as `X-Request-Id`, on errors too and in the head of a stream.
4. **Wait.** The caller's connection is watched: if it hangs up the request is dropped from the queue at once. The caller can also cancel it
   (`DELETE /v1/requests/<id>`), and the deadline can pass.
5. **Slot.** When the scheduler gives it the slot, the dispatcher sends it to the engine with the *upstream's own* key (the caller's
   key never leaves the dispatcher) and passes the answer back. Streamed answers (`text/event-stream`) are passed through piece by piece.
   While the model works the dispatcher watches the caller, the cancel API and the deadline: whichever comes first closes the connection to
   the llama-server (which stops generating), frees the slot and is written to the audit log.
   If the caller hangs up meanwhile, the upstream connection is closed, which makes llama-server stop generating, and the slot is released.
6. **Release.** The next request is picked. Nothing else ever reaches a model: max concurrency per model is 1 by construction.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 25, "rankSpacing": 22, "padding": 6}}}%%
flowchart TD
    IN["Request arrives"] --> CHK{"Checks, headers first:<br/>key, model, limits"}
    CHK -->|"fail"| REJ["401, 404, 400 or<br/>429 + Retry-After"]
    CHK -->|"ok"| Q["Queued, X-Request-Id issued"]
    Q -->|"hang up, DELETE, deadline"| DROP["Dropped: 499 or 504, audit event"]
    Q -->|"slot given"| RUN["Sent to the model<br/>with the dispatcher's own key"]
    RUN -->|"answer or stream"| DONE["Passed back, slot released"]
    RUN -->|"hang up, DELETE, deadline"| ABORT["Model request aborted,<br/>slot released, audit event"]
```

### Scheduling policy (`scheduler.py`)

| Rule | Behaviour |
|---|---|
| Classes | 1 interactive (agent sessions), 2 automated jobs, 3 batch. Class 1 first; class 2 gets at least 1 turn in `class2_every` (default 4) while classes 1 and 2 both wait; class 3 only when 1 and 2 are empty |
| Fairness | inside a class the client served least recently goes first (ties by arrival), so a client with 100 queued requests gets one turn, then every other waiting client gets one. A client that was never served takes its place at its arrival, as if it had just been served: it goes behind the clients that were served earlier and are already waiting, so a new `X-Client-Id` on every request buys nothing |
| Parallel slots | `queues.<NAME>.parallel` = N (1 to 16, default 1, must equal `llama-server -np`): up to N requests run at once, one connection to the model each. Each time a slot frees, the next request is chosen with the rules of this table (classes, fairness, deadlines) until all N slots are busy. A request that ends (answered, aborted, caller gone) frees only its own slot. With N above 1 there are **no bursts and no grace hold** (they exist to reuse the prompt cache of the one slot); with 1 everything below is exactly as before. `Retry-After` is the service-time estimate divided by N |
| Burst (parallel 1) | the client that has the slot keeps it for up to `max_requests` (4) consecutive requests or `max_seconds` (10 s), because requests over the same file chunk share the prompt prefix (llama.cpp prompt cache) |
| Burst cut (parallel 1) | a burst ends early when a higher class is due (including the class 2 turn), or another client of the same class waited longer than `overdue_factor` x (waiting clients) x (average service time) |
| Grace hold (parallel 1) | a session sends one request at a time, so its next request only arrives after the answer. If a client was seen sending a request within `follow_window_s` of its previous answer, and somebody else waits, the slot stays reserved for it for `grace_s` (0.25 s). One-shot clients never make the slot idle. `grace_s: 0` turns it off |
| Deadline | counted from the arrival of the request. Queued: dropped and answered 504, it never reaches the model. Running: the model request is aborted and the caller gets 504 (a stream already started is cut: its 200 was sent). Both are audit events. `upstream_timeout_s` still bounds the time at the model |
| Admission | `max_queue` waiting requests per queue (default 200), optional `class_max_queue` (the example keeps class 3 to 100), `client_max_queue` (32 waiting requests of one client id) and `key_max_queue` (150 waiting requests of all callers of one key file): 429 + `Retry-After` = 2 x average service time, 1-30 s. Reasons in the metrics: `queue_full`, `class_limit`, `client_limit`, `key_limit` |
| Connections per key | at most `limits.max_connections_per_key` (96) POST requests of one key file are in flight at once, counted from the end of the headers (the body being read included) to the end of the answer; the next one gets 429 + `Retry-After: 2` (`dispatcher_key_connection_limit_total`). So a key file can never use more than 96 of the 1024 `max_connections`, whatever its queue caps allow, and a flood of automated jobs cannot push the agent sessions to 503. Cancels and the cached GETs are not counted: a flooded key can still cancel. Keep (number of key files) x 96 below `max_connections` (a warning at start says when it is not) |
| Answer length | a request that asks for more than the queue's `max_tokens` (`max_tokens`, `max_completion_tokens` or `n_predict`; also -1, 0, NaN) is clamped to it, one that asks for nothing gets it (4096 unless the queue sets `max_tokens`). Not rejected. An `n` other than 1 is set to 1 (`dispatcher_n_clamped_total`): one request is one answer |
| Fail fast | after 3 failed health polls of an upstream, new requests get 503 + `Retry-After` instead of waiting in a queue nobody serves |

Who gets the slot next, in short:

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 25, "rankSpacing": 22, "padding": 6}}}%%
flowchart TD
    FREE["A slot is free"] --> BURST{"Burst running?<br/>(only with parallel 1)"}
    BURST -->|"yes, nobody more urgent"| SAME["Same client again<br/>(prompt cache reused)"]
    BURST -->|"no, or cut"| CLS{"Class due?"}
    CLS -->|"1 waits"| C1["Class 1 interactive<br/>(class 2 gets every class2_every-th turn)"]
    CLS -->|"class 2 turn, or only 2"| C2["Class 2 automated jobs"]
    CLS -->|"1 and 2 empty"| C3["Class 3 batch"]
    C1 & C2 & C3 --> FAIR["Then: least recently served client first;<br/>slot held grace_s for a follow-up client"]
```

## HTTP endpoints

| Endpoint | Auth | Answer |
|---|---|---|
| `POST /v1/chat/completions`, `/v1/completions` (also without `/v1`) | key | queued, streaming or not |
| `GET /v1/models`, `/models` | key | every model alias of every queue (`data[].queue` names the queue); aliases are listed in config order, and clients without a configured model take the first one |
| `GET /props`, `/slots` | key | cached llama-server state of the default queue, or `?model=<alias>` / `?queue=<NAME>`; header `X-Dispatcher-Cache-Age-S`. `/props` gets a `dispatcher` object added |
| `GET /health`, `/v1/health` | none | `{"status": ok/degraded/error, "queues": {name: {upstream, queued, in_flight, parallel}}}`; 503 only when every upstream is down |
| `GET /metrics` | key | Prometheus text (give Prometheus a `bearer_token_file`) |
| `DELETE /v1/requests/<id>` | key | cancel a waiting or running request (see "Cancel API"); 200 `{"id", "cancelled": true, "stage"}`, 404 for an unknown or foreign id. There is no listing of requests |

`/v1/models`, `/props`, `/slots` and `/health` come from a cache that a background task refreshes every `poll_interval_s` (5 s). They
never wait in a queue and never touch the busy model, so they answer in milliseconds while a long request runs.

### Request headers

| Header | Meaning |
|---|---|
| `Authorization: Bearer <key>` | required (not for `/health`) |
| `X-Client-Id` | fairness identity: the agent session id, `job:<name>` for an automated job. Characters outside `A-Za-z0-9._:@/+=-` become `_`, 64 characters at most. Missing: `ip:<source address>` (behind a trusted proxy, the last `X-Forwarded-For` entry). **Not authenticated**: a reverse proxy must overwrite it for network clients (see "Install and wiring") |
| `Content-Type` | must be `application/json` (parameters such as `charset` allowed); else 415. Only POST takes a body: `GET`, `DELETE` and `/health` with a `Content-Length` or `Transfer-Encoding` get 400 at once (nothing is waited for) |
| `X-Priority` | 1, 2 or 3 (a reverse proxy strips it for network clients). Missing: the longest matching `priority.client_prefix` (`job:` -> 2, `batch:` -> 3; class 2 is for automated jobs, class 3 for batch work), else `default_class`. Never better than the key's `best_priority` (a key for automated jobs asking for 1 gets 2) |
| `X-Deadline-S` | seconds from arrival until the request is dropped (queued) or aborted (running); default per class (300 / 900 / 21600; class 2 is 15 minutes, queue wait included), capped by `max_deadline_s` |
| `X-Request-Id` | optional UUID in the plain 8-4-4-4-12 form, chosen by the caller so that it can cancel before any answer has arrived (a streamed answer shows its id in the head only when the model starts). Other forms: 400. An id that is in flight, or finished within the last hour, is refused with 409 (a reused id would be swallowed by the unique audit row; the memory of finished ids is bounded to 100000 and forgotten at a restart). Missing: the dispatcher makes a uuid4 |

### Response headers (queued requests)

`X-Request-Id` (also on the errors of a queued request), `X-Dispatcher-Queue`, `X-Dispatcher-Priority` (the class actually used), `X-Dispatcher-Wait-Ms` (time in the queue),
`Retry-After` on 429 / 503 / 504 / 502.

### Errors

400 bad JSON (also invalid UTF-8 and nesting too deep), header, request target or limit; 401 missing or wrong key; 404 unknown model or path; 405; 408 slow client; 413 body over `max_body_bytes`; 415 not `application/json`;
409 `X-Request-Id` already in use; 429 queue full; 431 headers too large; 499 cancelled by the caller (`DELETE`; nginx convention); 502 upstream unreachable, invalid, or rejected the dispatcher's key (the caller's key is never at fault there);
503 shutting down, upstream down, or the upstream itself said 503; 504 deadline passed (queued or running) or `upstream_timeout_s` exceeded.
Error bodies are `{"error": {"message", "type", "code"}}`. An upstream error status (4xx, 5xx) is relayed with its body.

### Cancel API

`DELETE /v1/requests/<id>` cancels a request that is waiting or running. **The request id is the capability.** It is the `X-Request-Id` of the
request: read from the response head, or chosen by the caller in the request header (the only way to cancel a non-streamed request before it
has any answer). Whoever knows the id may cancel, with any `X-Client-Id`, but only with a key of **the same key file** that made the request.
An unknown id, an id of another key file, a malformed id and an id that has finished all answer the same 404. Ids are never listed (there is
no `GET /v1/requests`) and never shown to anybody else. A waiting request is removed from the queue; a running one has its model request
aborted at once. The original request gets 499 (or, for a stream already started, a cut connection).

## Config

JSON, validated strictly at start: unknown keys, wrong types and out-of-range values are errors; keys starting with `_` are comments. See
`config.example.json`.

| Key | Default | Meaning |
|---|---|---|
| `listen.host`, `listen.port` | 127.0.0.1, 8090 | host must be loopback (the config is refused otherwise) |
| `auth.key_files[]` | required | string path, or `{path, name, best_priority}`; one key per line, at least 16 characters, `#` comments; read at start, on SIGHUP, and (at most every 5 s) after a failed login when a file changed |
| `queues.<NAME>.upstream` | required | `http://127.0.0.1:<port>`; loopback only |
| `queues.<NAME>.upstream_key_file` | `""` | the llama-server's own `--api-key-file`; `""` sends no key |
| `queues.<NAME>.models` | required | aliases that route here (unique across queues) |
| `queues.<NAME>.upstream_model` | null | replaces the model name sent upstream |
| `queues.<NAME>.max_queue`, `class_max_queue` | 200, none | admission limits |
| `queues.<NAME>.client_max_queue`, `key_max_queue` | 32, 150 | waiting requests of one client id / of one key file in this queue |
| `queues.<NAME>.max_tokens` | 4096 | answer length cap (see "Answer length") |
| `queues.<NAME>.parallel` | 1 | requests in flight to the model at once, 1 to 16; must equal the engine's `-np` (the installer's `MODEL_PARALLEL` sets both). The engine's context (`-c`) is shared by its slots: size it as slots x context per slot |
| `queues.<NAME>.upstream_timeout_s` | 900 | longest a request may hold its slot |
| `queues.<NAME>.initial_service_s` | 5 | service-time guess (per request) until the first answer (feeds the overdue rule and `Retry-After`, which is divided by `parallel`) |
| `queues.<NAME>.yaml_repair` | false | deprecated: accepted and ignored (a warning at start when `true`), so that an older config still loads |
| `default_queue` | none | for requests without a model, and for `/props`, `/slots` |
| `priority.*` | see example | `default_class`, `client_prefix`, `deadline_s`, `max_deadline_s`, `class2_every` |
| `burst.*` | 4, 10, 2.0, 0.25, 2.0 | `max_requests`, `max_seconds`, `overdue_factor`, `grace_s`, `follow_window_s` |
| `limits.*` | 1 MiB, 16 KiB, 100, 10 s, 30 s, 30 s, 60 s, 1024, 128, 96 | `max_body_bytes`, `max_header_bytes`, `max_headers`, `header_timeout_s` (the whole request head must arrive this long after its first byte, and a new connection must send one this fast: absolute), `body_timeout_s` (absolute), `write_timeout_s` (a caller that stops reading a stream is cut off), `keepalive_timeout_s` (idle time between requests, absolute: blank lines do not extend it), `max_connections`, `max_idle_connections` (beyond it, and when `max_connections` is reached, the oldest idle connection is closed; a connection that is sending an authenticated request is never idle, one that needs no key is), `max_connections_per_key` (see "Connections per key") |
| `poll_interval_s` | 5 | upstream cache refresh |
| `trusted_proxies` | 127.0.0.1, ::1 | peers whose `X-Forwarded-For` is used when `X-Client-Id` is missing |
| `shutdown_grace_s` | 10 | on SIGTERM waiting requests get 503, the running one may finish for this long |
| `audit.*` | off | see "Audit log" (`key_rate_per_min`: 300) and "Request log" (`request_log`: false, `request_log_rate_per_min`: 600) |
| paths | | `${CREDENTIALS_DIRECTORY}` and `${STATE_DIRECTORY}` in `auth.key_files[].path`, `upstream_key_file`, `audit.password_file`, `audit.sslrootcert` and `audit.spool` are replaced by what systemd gives the service (`LoadCredential=`, `StateDirectory=`); a clear error when they are not set |

## Metrics (`GET /metrics`)

The token and speed metrics (`dispatcher_*_tokens_*`, `dispatcher_*_tokens_per_second`, `dispatcher_request_total_seconds`,
`dispatcher_timings_missing_total`) work with the audit database off: they come from the answer that passes through, not from PostgreSQL.

| Name | Type | Labels |
|---|---|---|
| `dispatcher_queue_length` | gauge | queue, priority |
| `dispatcher_queue_oldest_wait_seconds` | gauge | queue, priority |
| `dispatcher_in_flight` | gauge | queue (requests at the model now, 0 to `parallel`) |
| `dispatcher_queue_parallel` | gauge | queue (the configured `parallel`; the busy share of the model is `rate(dispatcher_service_seconds_sum[5m])` divided by it) |
| `dispatcher_queue_wait_seconds` | histogram | queue, priority |
| `dispatcher_service_seconds` | histogram | queue |
| `dispatcher_request_total_seconds` | histogram | queue; wait in the queue + time at the model = what the caller saw, of every request that was given the slot (buckets of `dispatcher_queue_wait_seconds`: 0.1 ... 1800 s) |
| `dispatcher_prompt_tokens_total` | counter | queue; prompt tokens the model processed (llama-server `timings.prompt_n`; the cached part is not in it) |
| `dispatcher_prompt_cached_tokens_total` | counter | queue; prompt tokens served from the model's prompt cache (`timings.cache_n`) |
| `dispatcher_completion_tokens_total` | counter | queue; tokens generated (`timings.predicted_n`) |
| `dispatcher_prefill_tokens_per_second` | histogram | queue; prompt processing speed of a finished request (`timings.prompt_per_second`; buckets 50, 100, 250, 500, 1000, 2000, 3000, 4000, 5000, 6000, 8000, 12000, 20000) |
| `dispatcher_decode_tokens_per_second` | histogram | queue; generation speed of a finished request (`timings.predicted_per_second`; buckets 5, 10, 20, 40, 80, 120, 160, 200, 250, 300, 350, 400, 500, 750, 1000) |
| `dispatcher_timings_missing_total` | counter | queue; complete answers (HTTP 200) without a usable `timings` object: the token counters then take `usage` (if there is any), the speed histograms get nothing |
| `dispatcher_service_estimate_seconds` | gauge | queue |
| `dispatcher_requests_served_total` | counter | queue, priority |
| `dispatcher_requests_dropped_total` | counter | queue, reason (queued: deadline, disconnected, cancelled; running: deadline_running, aborted, cancelled_running; shutdown) |
| `dispatcher_cancel_requests_total` | counter | result (accepted, not_found) |
| `dispatcher_max_tokens_clamped_total`, `dispatcher_n_clamped_total` | counter | queue |
| `dispatcher_connections_evicted_total` | counter | reason (idle_limit, connection_limit) |
| `dispatcher_audit_events_rate_limited_total` | counter | audit rows not written because the callers of one key file produced more than `key_rate_per_min` of them in a minute |
| `dispatcher_request_log_rate_limited_total` | counter | request-log rows not written for the same reason with `request_log_rate_per_min` (only with `audit.request_log`) |
| `dispatcher_key_connection_limit_total` | counter | key (POST requests refused with 429 because the key file had `max_connections_per_key` in flight) |
| `dispatcher_audit_events_logged_total` | counter | audit and request-log rows committed to PostgreSQL (spool replays included) |
| `dispatcher_audit_events_spooled_total`, `dispatcher_audit_events_spooled` | counter, gauge | rows written to the spool because the database was unavailable; rows waiting in it now |
| `dispatcher_audit_events_dropped_total` | counter | reason (buffer_full, spool_full, spool_error): rows lost (request-log rows first, see "Request log") |
| `dispatcher_audit_events_rejected_total` | counter | rows the database refused for good (constraint or data error; for request-log rows also a `request_log` table that is missing or not granted) |
| `dispatcher_audit_buffer_length`, `dispatcher_audit_db_up` | gauge | rows in the memory buffer; 1 when the last write or probe worked |
| `dispatcher_requests_rejected_total` | counter | queue, reason (queue_full, class_limit, client_limit, key_limit, upstream_down) |
| `dispatcher_upstream_errors_total` | counter | queue, kind (connect, timeout, bad_response, auth, http_5xx, bad_request: the model answered HTTP 400 for a reason other than the context size) |
| `dispatcher_bad_requests_total` | counter | requests the dispatcher itself refused as malformed (HTTP 400: request line, headers, body, `X-Priority`, `X-Deadline-S`, `X-Request-Id`) |
| `dispatcher_context_exceeded_total` | counter | queue: requests the model refused because the prompt does not fit the context of a slot (HTTP 400, llama.cpp `exceed_context_size_error`). The answer goes to the caller unchanged; only the count is kept. Alert `AxiworkerContextTooSmall` |
| `dispatcher_client_requests_total` | counter | queue, client, outcome (served, dropped, rejected, error); more than 200 distinct clients share `client="other"` |
| `dispatcher_burst_continued_total`, `dispatcher_burst_cut_total` | counter | queue (, reason) |
| `dispatcher_responses_total`, `dispatcher_auth_failures_total` | counter | code / none |
| `dispatcher_upstream_up`, `dispatcher_connections`, `dispatcher_start_time_seconds` | gauge | queue / none |

## Audit log

Every deadline expiry and every cancellation is logged to PostgreSQL, table `dispatcher.request_events` (`schema.sql`, applied by
an admin on your PostgreSQL server, for example `db.example.com`; the writer role `llm_dispatcher` can only INSERT). **Metadata only**: ids, queue, model
alias, class, times, counts, status, a short fixed text. Never prompts, answers, keys or tokens.

| Event | Stage | When |
|---|---|---|
| `deadline_expired` | queued | the deadline passed while waiting: dropped, never sent to the model, 504 |
| `deadline_expired` | running | the deadline passed while the model worked: the model request was aborted, 504 (a started stream is cut) |
| `client_disconnected` | queued, running | the caller closed the connection (or stopped reading a stream) |
| `cancel_requested` | queued, running | `DELETE /v1/requests/<id>` with a key of the key file that made the request |
| `upstream_aborted` | running | the dispatcher closed its connection to the model for one of the three above (so the model stops generating) |

A running request that ends this way writes two rows (for example `deadline_expired/running` and `upstream_aborted/running`). Columns:
`ts` (event time), `request_id` (= `X-Request-Id`), `client_id`, `queue`, `model` (the alias the caller used), `priority`, `enqueued_at`,
`deadline_at`, `waited_ms` (time in the queue), `ran_ms` (time at the model; only for running), `tokens_out`, `http_status` (the status the
caller got; empty when it was gone), `detail` (a fixed phrase), `host`. `tokens_out` is the number of events relayed so far of a
streamed answer (about one per token; llama-server sends one event per token) and empty for non-streamed requests.

**How it is written.** The request path only appends a row to a bounded in-memory buffer (10000 rows) and never waits for the database. A
background task writes batches (every second or 200 rows) in one transaction with psycopg 3 (`AsyncConnection`, one connection, reconnect with
backoff 1-30 s). `INSERT ... ON CONFLICT DO NOTHING` plus the unique index on `(request_id, event, stage)` makes every retry and replay idempotent.
(Without a conflict target on purpose: `ON CONFLICT (request_id, event, stage)` needs SELECT on those columns, which the INSERT-only writer
does not have; verified on a local PostgreSQL.) When a write fails or times out, the batch, and every row that arrives while the database is
down, goes to a **spool** directory (`audit.spool`, JSON lines in segments of 4 MB, at most `spool_max_bytes` = 100 MB, mode 0600/0700,
fsync per batch). When the database is back the spool is replayed **oldest first**; a spooled row is removed only after the transaction that
inserted it committed (a crash in between replays it, the unique index swallows the duplicate). After a restart the spool is replayed too.
A row the database refuses for good (constraint or data error: for example a queue name the table's check does not accept) is found by retrying the
batch row by row, dropped, logged as an error and counted in `events_rejected_total`; it never blocks the rows behind it. On shutdown one
last flush is tried, the rest goes to the spool.

```mermaid
flowchart LR
    REQ["Request path"] -->|"append, never waits"| BUF["Bounded buffer<br/>10000 rows"]
    BUF -->|"batch every 1 s or 200 rows"| W["Writer task<br/>one transaction"]
    W -->|"INSERT ... ON CONFLICT DO NOTHING"| PG[("PostgreSQL<br/>request_events, request_log")]
    W -->|"write fails or database down"| SP[("Spool on disk<br/>4 MB segments, 100 MB max")]
    SP -->|"database back: replay oldest first,<br/>remove after commit"| W
```

**Losses.** The buffer is full (database down *and* faster than the spool can absorb, or the event loop starved): the newest row is dropped
and counted (`reason="buffer_full"`). The spool is full: the newest rows are dropped and counted (`spool_full`); disk errors count as
`spool_error`. Alert on `rate(dispatcher_audit_events_dropped_total[5m]) > 0` and on `dispatcher_audit_db_up == 0` for more than a few minutes.
`kill -9` loses at most the rows still in the memory buffer (up to one second of events).

**Connection.** `audit.host` is the database server, or the proxy in front of the cluster leader (for example `db.example.com`; under the unit's address
filter use the IP address, see `dispatcher.service`), port 5432, TLS `sslmode=verify-ca` with `sslrootcert` = the server certificate or the CA certificate that
signed it (several certificates can sit in one file), for example `/etc/axiworker/dispatcher/db-ca.crt`. The password is read from `audit.password_file` at start (first line; warn if the file is readable by others), never
logged and never put in a DSN string (psycopg gets keyword arguments; `repr()` of the sink hides it). The role has `statement_timeout` 5 s.
**Host name check.** `verify-ca` checks the certificate chain only, not the host name: the traffic is encrypted and a stranger's certificate is refused,
but a certificate of another host from the same CA is accepted. When the server certificate carries the host name in its subject alternative names, set
`sslmode` to `verify-full` and `audit.host` to that name (the unit's address filter must then let the lookup through, or `/etc/hosts` must resolve it).
With self-signed server certificates, pin them all in `sslrootcert`; when one is renewed or a node is added, update that file or the dispatcher cannot
connect (rows then wait in the spool).

**Config** (`audit` in the config; example in `config.example.json`): `enabled`, `host`, `port`, `dbname`, `user`, `password_file`, `sslmode`
(`require`, `verify-ca`, `verify-full`; never plain text), `sslrootcert`, `spool`, `application_name`, and the tuning values `buffer_max`
(10000), `batch_rows` (200), `flush_interval_s` (1), `spool_max_bytes` (100 MiB), `connect_timeout_s` (5), `write_timeout_s` (10),
`probe_interval_s` (30, how often an idle writer checks the database so `db_up` is current), `max_backoff_s` (30), `key_rate_per_min` (300), and
`request_log` (false) with `request_log_rate_per_min` (600), see "Request log". With `enabled: false` nothing
is logged (and psycopg is not needed; `request_log` then does nothing, the speed metrics still work). `--check-config` reads the password file and prepares the spool directory.

**Tests.** `tests/test_audit.py` uses a fake sink (rows, can fail, hang, lose the answer after committing, refuse rows) for: deadline queued /
running / streaming, disconnect queued / running / streaming, cancel queued / running, foreign cancel, request ids, shutdown flush, database
down then back (spool, replay, no duplicates), a commit whose answer was lost, refused rows, bounded spool, restart replay, buffer overflow,
and request latency while the sink hangs. `tests/test_requestlog.py` covers the per-request log: the number parsing (streamed, non-streamed, `usage`
fallback, hostile values, bounded work), the metrics and that the caller's answer is untouched, the rows of every outcome, their spool, replay,
idempotency and rate budget, and `schema.sql` part 4 against the column contract. The real-database tests (`RealDatabase`, `RealRequestLog`) run only with `DISPATCHER_PG_TEST=1`:

```
DISPATCHER_PG_TEST=1 [DISPATCHER_PG_AUDIT_JSON=<file with the audit block>] [DISPATCHER_PG_READER_JSON=<file with a read-only login>] \
  /usr/bin/python3 -m unittest discover -s tests -p test_audit.py -k RealDatabase -v
```

`DISPATCHER_PG_AUDIT_JSON` defaults to `tests/pg_audit.example.json` (plain paths, no systemd placeholders; the file only holds placeholders: copy it and fill in a
throwaway PostgreSQL on 127.0.0.1 with TLS and `scram-sha-256`, `schema.sql` applied, and files of your own; never point the tests at a production database). `RealRequestLog` needs the reader file
(the writer cannot SELECT) and, for the missing-table test, `DISPATCHER_PG_ADMIN_JSON` (same keys, a login that may `ALTER TABLE` the log; skipped without it). The writer cannot SELECT, so exact row counts need
`DISPATCHER_PG_READER_JSON` (`host`, `port`, `dbname`, `user`, `password_file`, `sslmode`, `sslrootcert` of a login in `llm_dispatcher_read`);
without it the tests only check that the writes succeed. The tests write rows with client id `pg-test` / `pg-e2e` and one deliberately invalid
row (queue `NOT-A-QUEUE`, refused by the CHECK constraint, checked to be rejected without blocking the others).

## Request log (per-request speed)

Every request can be logged and shown in Grafana with **(a)** its waiting time in the queue, **(b)** the time to
deliver the result and **(c)** tokens per second for prefill and for generation. `audit.request_log: true` (default **false**; only effective with
`audit.enabled: true`) writes **one row per finished request** to `dispatcher.request_log` through the audit pipeline described above (bounded
buffer, batches, spool when the database is down, idempotent insert). Part 4 of `schema.sql` creates the table; an admin applies it **before**
the key is switched on (without the table the dispatcher drops those rows, counts them in `dispatcher_audit_events_rejected_total`, writes one
error line per 30 s, and the audit events in the same batch are not affected).

| Column | Meaning |
|---|---|
| `ts`, `logged_at` | when the request ended (dispatcher clock); when the row reached the database (later = it was spooled) |
| `request_id`, `client_id`, `queue`, `model`, `priority`, `stream` | `X-Request-Id`, the (sanitised) `X-Client-Id`, queue, the model alias the caller used, the class actually used, streamed or not |
| `outcome`, `http_status` | `served` (a 2xx answer), `error` (upstream error or timeout, or a 4xx/5xx relayed), `dropped` (deadline, cancel, caller gone, shutdown); `http_status` is what the caller got, empty when it was gone before any answer (a stream cut after its head: 200) |
| `enqueued_at`, `waited_ms` | arrival time; **(a)** time in the queue (for a request dropped in the queue: until it left) |
| `ran_ms` | **(b)** time it held the slot: from the grant to the end of the answer (the answer fully read from the model **and** written to the caller); empty when it never reached the model. It is the same number as `dispatcher_service_seconds` |
| `total_ms` | `waited_ms + ran_ms`: what the caller saw (also `dispatcher_request_total_seconds`) |
| `prompt_tokens`, `prompt_cached_tokens`, `completion_tokens` | llama-server `timings.prompt_n` (tokens actually processed, **cached ones not included**), `timings.cache_n`, `timings.predicted_n` |
| `prefill_tps`, `decode_tps` | **(c)** `timings.prompt_per_second`, `timings.predicted_per_second` (tokens/s); empty when there were no tokens of that kind (a fully cached prompt has no prefill speed) |
| `prompt_ms`, `predicted_ms` | `timings.prompt_ms`, `timings.predicted_ms`: the time the model spent on each phase |
| `host` | the machine the dispatcher runs on |

Rows exist for every request that **entered a queue**; requests refused before that (400, 401, 404, 409, 429, 503 at admission) have none (they are in
`dispatcher_responses_total` and `dispatcher_requests_rejected_total`). The audit events (`request_events`) are written as before, in addition.

**Where the numbers come from.** llama-server reports them in its answer: a non-streamed answer has `timings` and `usage` at the end of the JSON; a
streamed answer carries `timings` in its last chunk (and, with `stream_options.include_usage`, in a final chunk of its own with `usage`); both
verified against llama-server b12303 on the LIGHT queue. While the answer passes through, the dispatcher keeps only its **last 16 KiB** (a
non-streamed answer: the tail of the body; a stream: a rolling buffer) and reads the numbers from it **after the caller has been served**, so
what the caller receives is byte for byte what the model said and nothing is added to the request path. Without a `timings` object (an older
llama-server, or a proxy that strips it) the token counts come from `usage` (prompt tokens minus `prompt_tokens_details.cached_tokens`, so the
meaning stays "processed"), the speeds and the two `*_ms` columns stay empty, and `dispatcher_timings_missing_total` counts it.

**What is stored, what is not.** Numbers and ids only: never a prompt, an answer, a header, a key. The answer text is never parsed, only the
numbers of a `timings` or `usage` object of at most 4 KiB are, and only ints and floats count: a string, a list, a boolean, NaN or infinity is
ignored, a negative value becomes 0, an absurd one is clamped (tokens 10^8, speeds 10^6 tokens/s, times about 11 days), so a broken or hostile
answer can neither fake a number nor put garbage in a counter or a row. A `"timings"` inside the model's own text cannot be mistaken for the
real one: a quote inside a JSON string is always escaped. The client id is clipped to 200 characters (the dispatcher already limits it to 64).

**Protection of the audit events.** Request rows are far more numerous than deadline and cancel events, so they cannot push those out: the
request log has a **rate budget of its own** per key file (`request_log_rate_per_min`, 600; the rest is only counted in
`dispatcher_request_log_rate_limited_total`; 0 = no limit), a request row is refused when the memory buffer is 75 % full (`buffer_full`), and it may
use only 75 % of `spool_max_bytes`. The audit events keep their budget (`key_rate_per_min`) and the rest of the room.

**Retention.** The table grows by one row per request (about 200 bytes). Nothing deletes old rows by itself; an admin or a scheduled job keeps 90 days:
`DELETE FROM dispatcher.request_log WHERE ts < now() - interval '90 days';` (also in `schema.sql`; delete in slices when the backlog is large).

## Security

Findings of the security review (2 red, 10 yellow, 5 green) and what was done; every one has a regression test in `tests/test_security.py`
(or `test_audit.py`).

- Listens on 127.0.0.1 only (a config with another host is refused); upstreams must be loopback too. TLS and any allow-list of remote
  callers belong to a reverse proxy in front, if there is one.
- Keys live in key files, are compared as SHA-256 digests in constant time, and are never logged or printed (a test checks the process output).
  A key file readable by other users logs a warning. The dispatcher sends the upstream's own key, never the caller's.
  **An empty, deleted or unreadable key file means zero keys from that file**: emptying a file and sending SIGHUP (or the next failed login,
  at most every 5 s) revokes its keys. At start the files may be empty as long as one key is left; a malformed line stops a start but is only
  skipped (logged) on a reload.
- `best_priority` per key file: a key for automated jobs can never take class 1 whatever header it sends.
- Cancel: the request id is the capability (see "Cancel API"); ids are uuid4 or caller-chosen UUIDs that are never reused within an hour (409); no
  listing.
- Fairness and floods: per-client (32) and per-key-file (150) caps on queued requests, new client ids go to the back of the round, the answer
  length is capped per queue, audit rows are limited per key file (300 per minute, the rest only counted; never per client id, which the caller chooses), at most 96 requests of one key file in flight (`max_connections_per_key`), `n` forced to 1.
- Requests: body 1 MiB (413 before reading), headers 16 KiB / 100 (431), `Content-Type: application/json` (415), the request target must be visible
  ASCII, start with `/`, and contain no `//`, `#`, `\`, TAB or control character, and is matched **exactly as sent** (no normalisation: `//x/metrics`
  and `/me<TAB>trics` are refused instead of reaching `/metrics`), JSON must be UTF-8 without a BOM (invalid input or nesting too deep: 400, never a dropped
  connection; an unexpected error is a 500), a parsed body is never kept while a request waits (only the bytes).
- Time limits (all absolute, none is extended by sending more): request head 10 s after its first byte, first byte of a new connection 10 s, body
  30 s, idle keep-alive 60 s, blank lines before a request at most 16; more than `max_idle_connections` idle connections (or a full server) close
  the oldest idle one first. A connection counts as busy (never evicted) only while an authenticated request is being read or handled: `/health`,
  `GET` and `DELETE` take no body (400 at once), so nothing without a key can hold a slot. Duplicate or conflicting `Content-Length` / `Transfer-Encoding` are refused, authentication happens before the body is read.
- Relayed state: `/slots` shows only numbers and flags of a fixed list of fields (never a prompt, text, grammar or stop list); `/props` loses every
  field with `prompt` in its name.
- Only the server's own request logs are written (client, class, wait, service time, status, token counts and speeds; never a prompt or an answer). The audit log and the request log hold metadata only.
- Request log: the numbers of an answer are read from its last 16 KiB only, after the caller has been served, with ints and floats accepted and everything else
  (strings, NaN, infinity, negatives, absurd sizes) ignored or clamped; the request rows have their own rate budget and cannot crowd out the audit events (see "Request log").
- Audit: TLS to the database (`verify-ca`, see the known gap), `require_auth=scram-sha-256` (a server cannot talk the client into a weaker method),
  password from a credential file and never logged, spool files 0600 in a 0700 directory.
- systemd unit (example, `systemd-analyze security --offline` rates it 1.4 OK): own user `llmdisp` that owns nothing and shares nothing with the llama-servers'
  user; code root-owned and read-only in `/opt/axiworker/dispatcher`; the only writable path is `/var/lib/axiworker/dispatcher` (`StateDirectory=`, the
  spool); secrets (the upstream keys, the database password, the pinned certificates) arrive through `LoadCredential=` from root-owned files, so
  the user needs no access to the model servers' folders; network only loopback and the database; no devices, no capabilities, `SystemCallFilter=@system-service`,
  `ProtectProc=invisible`, `ProtectClock`, `ProtectHostname`, `ProtectKernelLogs`, `RemoveIPC`, `LimitCORE=0`, `UMask=0077`.

## Install and wiring (as root)

1. The header of `dispatcher.service` has the whole sequence: user `llmdisp`, code in `/opt/axiworker/dispatcher` (root-owned), config and client key
   files in `/etc/axiworker/dispatcher` (`root:llmdisp 0640`), secrets as root-owned `0600` files in `/etc/axiworker/dispatcher` handed over by
   `LoadCredential=` (a copy of the llama-server api key as `up-light.key`, the database password as
   `dispatcher-pg.pass`, the pinned server certificate as `db-ca.crt`), then `daemon-reload` and `enable --now`. Create `config.json` from
   `config.example.json` (it already uses `${CREDENTIALS_DIRECTORY}` and `${STATE_DIRECTORY}`). An admin applies `schema.sql` first (part 4 creates `dispatcher.request_log`; only then set `audit.request_log` to `true`). Without the
   database the dispatcher still serves (rows wait in the spool); with `audit.enabled: false` it needs no psycopg. Start order does not matter:
   the dispatcher polls its upstreams. **Check the journal for `SIGSYS` (a killed process, status 31/SYS) on the first start**: `SystemCallFilter=@system-service` is not tested on every system; if the service dies that way, `journalctl -u dispatcher` and `systemd-analyze syscall-filter` say which call to allow. Make the root-owned `/etc/axiworker/dispatcher/dispatcher-pg.pass` with `tools/pg_secret.py <path>` (as root) and run the `ALTER ROLE llm_dispatcher PASSWORD '<verifier>'` it prints, so the password
   lives only in that root-owned file and arrives through `LoadCredential=`; if the password was created under another user or in an earlier layout, this **rotates** it: delete the old file afterwards. `db.example.com` is not resolvable under the unit's address filter: either `/etc/hosts` resolves it or `audit.host` is the address
   (`192.0.2.10` in the example; `verify-ca` does not check the name).
2. Axiworker: `AXIWORKER_URL=http://127.0.0.1:8090/v1` and a key file named `claude` in its `key_file` (a name from the example config, any name works). It already sends `X-Client-Id` (the
   agent session id), so every session is one fair-share client. `ids[0]` of `/v1/models` is the light model.
3. Reverse proxy (optional, for callers on the network): the dispatcher itself listens on 127.0.0.1 only. A proxy in front must overwrite
   `X-Client-Id` and remove `X-Priority` for every network client, so that a caller cannot choose its own identity or class (the class then
   comes from the `priority.client_prefix` and the key's `best_priority`); it must not pass its own request id as `X-Request-Id` (it must be a
   UUID in the 8-4-4-4-12 form, anything else gets 400; an empty value removes the header and the dispatcher makes its own id); and it must turn
   buffering off and allow a long read timeout (answers can take minutes). `/metrics`, `/props` and `/slots` should not be reachable from the
   network. A file of the proxy that holds a key must not be world-readable.
4. Prometheus: scrape `127.0.0.1:8090/metrics` with a `bearer_token_file`.

## Limitations

- The queues are in memory: a restart drops waiting requests (the callers get a closed connection and retry). Each waiting request holds its
  body in memory (the bytes only); with 1 MiB bodies, at most 96 requests in flight per key file and 200 waiting per queue that is up to 96 MB per key file (200 MB per queue), in practice a few hundred KB. Lower
  `max_body_bytes` or `max_queue` if that matters (the example unit caps the process at 1 GB).
- Aborting relies on llama-server noticing the closed connection. The dispatcher does not wait for the slot to be idle again: if a
  llama-server version keeps generating for a dropped caller, its own internal queue serves the next request after it.
- The deadline is counted from arrival and now also aborts a running request: set it above wait + the longest answer you accept. The defaults
  (300 / 1800 / 21600 s) are well above `upstream_timeout_s` (900 s) for classes 2 and 3; for class 1 a long wait plus a long answer can pass 300 s.
- Audit: `tokens_out` counts relayed stream events (about tokens), not exact tokens, and is empty for non-streamed requests. The audit
  `model` is the alias the caller sent. A request cancelled or timed out exactly while its answer is being relayed may produce no
  `upstream_aborted` row (the model was already done). `kill -9`, a full spool or a full buffer lose rows (counted when the process lives).
- The request id is a bearer capability: whoever learns it (it travels in a response header and in the audit table) can cancel that request with a
  key of the same key file. Two callers of the same key file who see each other's ids can cancel each other's requests; ids are random and not
  listed, and the audit table is readable only by the read role.
- `X-Client-Id` is not authenticated: callers with a key can claim any id (fairness assumes cooperative callers unless a reverse proxy overwrites it; a key
  cannot buy a better class than `best_priority`). The audit budget (300 rows per minute) belongs to the key file, not to a client id: the holders of one key file can use each other's budget (the budget of the key for automated jobs never touches the interactive key's).
- A caller-chosen `X-Request-Id` that is reused after more than an hour (or after a restart) is accepted again, and the audit table's unique row swallows the second set of events (`ON CONFLICT DO NOTHING`); a caller who needs its events logged uses a fresh UUID per request. No schema change is planned.
- Audit retention is not handled here: the table grows (one or two rows per early end); an admin should delete old rows (for example older than a
  year) with a scheduled job. `request_log` grows by one row per request: delete rows older than 90 days (see "Request log").
- Request log: `ran_ms` is the time the slot was held, so it includes writing the answer to a slow caller; the speeds are the model's own numbers
  (`timings`), taken from the end of the answer: a request cut before its last chunk (deadline, cancel, caller gone) has no token counts or speeds, and
  neither has an answer from a llama-server that sends no `timings` and no `usage`. `completion_tokens` of a streamed request is the model's count, unlike
  the audit `tokens_out` (events relayed). With `parallel` above 1 the speeds are per slot (each request is timed by the engine on its own slot), so the sum over slots is higher than any one of them.
- Fairness counts requests, not tokens: a client sending huge prompts gets the same number of turns as one sending small ones.
- A caller that half-closes its sending side after the request (`shutdown(SHUT_WR)`) is treated as gone and its request is dropped.
- Requests that reach the upstream while it is loading its model get its 503 (relayed with `Retry-After`).
- HTTP/1.1 only, no TLS, no HTTP/2, no `HEAD`/`OPTIONS`, request bodies of at most 1 MiB, one process and one event loop (measured overhead
  about 3 ms per request in the tests, where dispatcher, mock and client share one process of 55 MB).
- The model server must be on this machine (loopback), by design.
- Only the endpoints listed above exist (no embeddings, no `/v1/responses`).
