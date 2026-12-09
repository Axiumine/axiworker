# Axiworker on the GPU behind a queue: runbook

Operations notes for a running installation. To install, see `docs/install.md`. Paths below are the defaults of
`deploy/axiworker.conf.example`; your `/etc/axiworker/axiworker.conf` may say otherwise.

## What runs

```mermaid
flowchart LR
    C["MCP client<br/>~/.config/localworker"] -->|"http://127.0.0.1:8090"| D["dispatcher.service"]
    D -->|"127.0.0.1:8091, own key"| M["localworker-llm.service<br/>llama-server on the GPU"]
    T["localworker-metrics.timer<br/>every 15 s"] --> X["localworker_exporter.py"]
    D -. "/metrics" .-> X
    M -. "/metrics, /slots" .-> X
    X --> F["TEXTFILE_DIR/localworker.prom"] --> NE["node_exporter"] --> P["Prometheus"] --> G["Grafana"]
```

- **Model:** `localworker-llm.service`: llama.cpp `llama-server` on `127.0.0.1:8091` (`MODEL_PORT`), `MODEL_PARALLEL` slots (`-np`, default 1), 16384 context per slot
  (`MODEL_CONTEXT`), its own API key (read through `LoadCredential=`). **On the GPU for good**: `-ngl 99`, and `ExecStartPre=nvidia-smi -L`
  makes the unit refuse to start (and keep retrying) when the GPU is not usable, instead of running on the CPU unseen. The unit is
  rendered from `deploy/templates/localworker-llm.service.in`.
- **Queue:** `dispatcher.service` (code `dispatcher/`, installed to `DISPATCHER_DIR`, user `SERVICE_USER`, state in `/var/lib/<STATE_NAME>`,
  `127.0.0.1:8090`). LIGHT queue only, audit database off unless `AUDIT=yes` (`deploy/templates/dispatcher.config.json.in`, `deploy/templates/dispatcher.service.in`). At most
  `MODEL_PARALLEL` requests in the model at once (default 1); the order is fair per session (`X-Client-Id` = agent session id, which the MCP client already
  sends), and with 1 slot a session may send a short burst of up to 4 requests (so the prompt cache is reused); with more slots there is no burst hold.
- **Metrics:** `localworker_exporter.py` runs every 15 s (`localworker-metrics.timer`) and writes `TEXTFILE_DIR/localworker.prom`
  with the dispatcher's series (`dispatcher_*`), llama.cpp's (`localworker_llamacpp_*`) and, for every engine, the normalized
  `localworker_engine_*` series. The engine is `ENGINE_KIND` in `axiworker.conf` (`llamacpp` default, `vllm`, `sglang`, `generic`;
  `docs/install.md`, "Other inference engines"). node_exporter serves that folder, so there is no new scrape job, port or firewall rule.
- **Dashboards and rules:** `grafana/` (two dashboard generators and the generated JSON) and `prometheus/rules/localworker.yml` with
  its tests in `prometheus/test/localworker.test.yml`.

## Install, change, roll back
- Install, and every config change that needs a restart: edit `/etc/axiworker/axiworker.conf`, run
  `bash deploy/install-localworker.sh --dry-run`, then `sudo bash deploy/install-localworker.sh`. It backs up what it replaces to
  `BACKUP_DIR/install-<time>/`, probes the model and the queue, and stops with a clear message if a probe fails.
- Undo one run: `sudo bash deploy/install-localworker.sh --rollback <backup dir>`.
- Sessions that were open before the clients step keep calling the model directly on its own port until they restart (the MCP client
  reads its config at start). They are still served (llama.cpp holds them while its slots are busy), just outside the fair queue
  and outside the dispatcher's metrics.

## Daily checks
- `systemctl is-active localworker-llm dispatcher localworker-metrics.timer`
- `curl -s http://127.0.0.1:8090/health` (queue) and the dashboard row "Waiting in the queue" (p50/p95/p99), "model busy %" (above 80%
  the queue keeps growing).
- `journalctl -u dispatcher -n 50`, `journalctl -u localworker-llm -n 50`. Logs, metrics and rows hold ids, times and counts, never
  prompts or answers.
- With another engine (`ENGINE_KIND` not `llamacpp`) the model unit is yours (`systemctl status <your engine unit>`), the exporter reports it as
  `localworker_engine_up` and `localworker_scrape_success{target="engine"}`, and the dashboard is "Axiworker (other engines)". Checked on a live vLLM 0.35.0 and SGLang 1.0.0 (their `/metrics`).
- All alerts are described in `docs/alerts.md`. Alert `LocalWorkerSlowDecode` is the proxy for "the model fell back to the CPU"; set its threshold from the first real GPU measurement.

## Limits (all in `axiworker.conf`)

There is no limit on the number of sessions. What the dispatcher caps is queued requests and connections; beyond a cap a request gets HTTP 429.

| Key in `axiworker.conf` | Default | What it caps |
|---|---|---|
| `CLIENT_MAX_QUEUE` | 32 | queued requests of one `X-Client-Id` (a session) |
| `KEY_MAX_QUEUE` | 150 | queued requests of all callers that use one key file |
| `CLASS3_MAX_QUEUE` | 100 | queued requests of priority class 3 (`batch:` clients) |
| `MAX_QUEUE` | 200 | queued requests of the whole queue |
| `MAX_TOKENS` | 4096 | tokens one request may ask for |
| `MAX_CONNECTIONS` | 1024 | open connections, all callers together |
| `MAX_CONNECTIONS_PER_KEY` | 96 | POST requests of one key file in flight at once |

The installer writes them into `config.json` when it creates it. An existing `config.json` is kept as it is, so after you change a value run
`sudo bash deploy/install-localworker.sh --skip-gpu --skip-clients --skip-metrics --update-limits`: it sets only these keys (after a backup) and restarts the
dispatcher. A key missing from `axiworker.conf` is set to its default. The dispatcher's own check (`dispatcher.py CONFIG --check-config`) rejects values it cannot use.

## Measured (one machine, 2026-12-08)
Setup: NVIDIA RTX PRO 4000 Blackwell (24 GB), Bonsai-8B Q1_0, PrismML llama.cpp b12303, `-np 1 -c 16384` (1 slot, the default). On the GPU: **decode 325 tok/s**
(CPU: 41), **prefill about 4,700-5,100 tok/s** on 2.8-3.4k-token prompts (CPU: 157), **3.7 GB of VRAM** (process on the card, checked
with `nvidia-smi`).

Real model, real dispatcher, prompts of 12,000 characters taken from files (about 3k tokens, like the MCP client's own chunks), one slot
(`MODEL_PARALLEL=1`):

| Clients | Requests each | All answered | Total time | Client-seen latency p50 | p95 | Max |
|---|---|---|---|---|---|---|
| 20 | 1 | 20 of 20 | 15.6 s | 7.9 s | 15.6 s | 15.6 s |
| 40 | 2 | 80 of 80 | 59.5 s | 25.4 s | 33.4 s | 34.3 s |

So one check costs about 0.75 s in the model, and the wait is about 0.75 s times the number of requests ahead. With 20 sessions asking
at once, the last one waits about 15 s; with 40 sessions sending two requests each, about 34 s.

## How long will clients wait? (model of the wait)
With one slot (the default), a request waits about **(requests ahead of it) x (service time)**; with more slots about that divided by the number of slots when the work is long answers (see "Slots" below). Simulated with the real
dispatcher and a fake model that takes 1.0 s per request (`dispatcher/tests/mock_upstream.py`):

| Clients | Requests each | Mean wait | p95 client-seen latency | Last |
|---|---|---|---|---|
| 20 | 1 | 9.5 s | 20.0 s | 20.0 s |
| 40 | 2 | 24.6 s | 37.3 s | 37.3 s |

All answers were 200. On the CPU one check takes about 27 s, which is why the GPU matters: 20 sessions waiting on the CPU would be
9 minutes, past the 300 s deadline of an interactive call (the dispatcher answers 504 and the MCP client reports the items as not
processed).

## Slots (measured 2026-12-09)

`MODEL_PARALLEL` sets the number of slots (`llama-server -np`) and the number of requests the dispatcher keeps in the model; the default is 1. Each slot has its own context (`MODEL_CONTEXT`). With more than 1 slot the dispatcher no longer holds a slot for one session's burst. Changing it needs the installer run without `--skip-gpu` (the model unit's `-np` changes too); `--update-limits` alone changes only the dispatcher.

On the reference GPU (RTX PRO 4000 Blackwell, Bonsai-8B Q1_0): for **yes/no checks** 2, 3 and 4 slots give the same throughput (about 1.8 requests/s) and a slower tail; for **long answers** (summaries) 3 to 4 slots give about 17 to 29% more requests per second once 3 or more clients send work. Keep 1 unless your work is mostly long answers. Tables, setup and how to repeat the tests: [docs/benchmarks](benchmarks/).

## GPU budget (24 GB card, as measured)
The worker takes **3.7 GB** (weights 1.16 GB + 16k KV cache + buffers). Size anything else that shares the card around it (a larger
model with a q8 KV cache, 16k context or a smaller quantization); benchmark runs next to the worker include its 3.7 GB in their VRAM
and speed numbers.

## Known limits and follow-ups
- The dispatcher counts up to 200 distinct session ids since its start; later ones share `client="other"` in the per-session panels.
  Restart the dispatcher weekly or raise the limit if that panel gets crowded.
- The model's API key and the clients' key are the same value on an installation moved from an older layout (the MCP client reads keys
  from `/etc/localworker` or `~/.config/localworker`). A fresh install creates two different keys. Rotate the model's own key once
  every session uses the queue, so nobody can bypass it.
- Audit database: off unless `AUDIT=yes` in `axiworker.conf`. It records every deadline expiry, cancellation, disconnect and upstream
  abort per request, and with `AUDIT_REQUEST_LOG=yes` one row per request (metadata only). Setup: `docs/install.md`, "With the audit
  log". The installer never overwrites an existing dispatcher `config.json`.
- More queues: the LIGHT-only config has one queue, one per model. A second model would be a second block like the LIGHT one in `dispatcher/config.example.json`.
