# Axiworker on the GPU behind a queue: runbook

Operations notes for a running installation. To install, see `docs/install.md`. Paths below are the defaults of
`deploy/axiworker.conf.example`; your `/etc/axiworker/axiworker.conf` may say otherwise.

## What runs

```mermaid
flowchart LR
    C["MCP client<br/>~/.config/axiworker"] -->|"http://127.0.0.1:8090"| D["dispatcher.service"]
    D -->|"127.0.0.1:8091, own key"| M["axiworker-llm.service<br/>llama-server on the GPU"]
    T["axiworker-metrics.timer<br/>every 15 s"] --> X["axiworker_exporter.py"]
    D -. "/metrics" .-> X
    M -. "/metrics, /slots" .-> X
    X --> F["TEXTFILE_DIR/axiworker.prom"] --> NE["node_exporter"] --> P["Prometheus"] --> G["Grafana"]
```

- **Model:** `axiworker-llm.service`: llama.cpp `llama-server` on `127.0.0.1:8091` (`MODEL_PORT`), `MODEL_PARALLEL` slots (`-np`, default 1), 16384 context per slot
  (`MODEL_CONTEXT`), its own API key (read through `LoadCredential=`). **On the GPU for good**: `-ngl 99`, and `ExecStartPre=nvidia-smi -L`
  makes the unit refuse to start (and keep retrying) when the GPU is not usable, instead of running on the CPU unseen. The unit is
  rendered from `deploy/templates/axiworker-llm.service.in`.
- **Queue:** `dispatcher.service` (code `dispatcher/`, installed to `DISPATCHER_DIR`, user `SERVICE_USER`, state in `/var/lib/<STATE_NAME>`,
  `127.0.0.1:8090`). LIGHT queue only, audit database off unless `AUDIT=yes` (`deploy/templates/dispatcher.config.json.in`, `deploy/templates/dispatcher.service.in`). At most
  `MODEL_PARALLEL` requests in the model at once (default 1); the order is fair per session (`X-Client-Id` = agent session id, which the MCP client already
  sends), and with 1 slot a session may send a short burst of up to 4 requests (so the prompt cache is reused); with more slots there is no burst hold.
- **Metrics:** `axiworker_exporter.py` runs every 15 s (`axiworker-metrics.timer`) and writes `TEXTFILE_DIR/axiworker.prom`
  with the dispatcher's series (`dispatcher_*`), llama.cpp's (`axiworker_llamacpp_*`) and, for every engine, the normalized
  `axiworker_engine_*` series. The engine is `ENGINE_KIND` in `axiworker.conf` (`llamacpp` default, `vllm`, `sglang`, `generic`;
  `docs/install.md`, "Other inference engines"). node_exporter serves that folder, so there is no new scrape job, port or firewall rule.
- **Dashboards and rules:** `grafana/` (two dashboard generators and the generated JSON) and `prometheus/rules/axiworker.yml` with
  its tests in `prometheus/test/axiworker.test.yml`.

## Install, change, roll back
- Install, and every config change that needs a restart: edit `/etc/axiworker/axiworker.conf`, run
  `bash deploy/install-axiworker.sh --dry-run`, then `sudo bash deploy/install-axiworker.sh`. It backs up what it replaces to
  `BACKUP_DIR/install-<time>/`, probes the model and the queue, and stops with a clear message if a probe fails.
- Undo one run: `sudo bash deploy/install-axiworker.sh --rollback <backup dir>`.
- Sessions that were open before the clients step keep calling the model directly on its own port until they restart (the MCP client
  reads its config at start). They are still served (llama.cpp holds them while its slots are busy), just outside the fair queue
  and outside the dispatcher's metrics.

## Daily checks
- `systemctl is-active axiworker-llm dispatcher axiworker-metrics.timer`
- `curl -s http://127.0.0.1:8090/health` (queue) and the dashboard row "Waiting in the queue" (p50/p95/p99), "model busy %" (above 80%
  the queue keeps growing).
- `journalctl -u dispatcher -n 50`, `journalctl -u axiworker-llm -n 50`. Logs, metrics and rows hold ids, times and counts, never
  prompts or answers.
- With another engine (`ENGINE_KIND` not `llamacpp`) the model unit is yours (`systemctl status <your engine unit>`), the exporter reports it as
  `axiworker_engine_up` and `axiworker_scrape_success{target="engine"}`, and the dashboard is "Axiworker (other engines)". Checked on a live vLLM 0.35.0 and SGLang 1.0.0 (their `/metrics`).
- All alerts are described in `docs/alerts.md`. Alert `AxiworkerSlowDecode` is the proxy for "the model fell back to the CPU"; set its threshold from the first real GPU measurement.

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
`sudo bash deploy/install-axiworker.sh --skip-gpu --skip-clients --skip-metrics --update-limits`: it sets only these keys (after a backup) and restarts the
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

`MODEL_PARALLEL` sets the number of slots (`llama-server -np`) and the number of requests the dispatcher keeps in the model; the default is 1. Each slot has its own context (`MODEL_CONTEXT`, see "Context size" below). With more than 1 slot the dispatcher no longer holds a slot for one session's burst. Changing it needs the installer run without `--skip-gpu` (the model unit's `-np` changes too); `--update-limits` alone changes only the dispatcher.

On the reference GPU (RTX PRO 4000 Blackwell, Bonsai-8B Q1_0): for **yes/no checks** 2, 3 and 4 slots give the same throughput (about 1.8 requests/s) and a slower tail; for **long answers** (summaries) 3 to 4 slots give about 17 to 29% more requests per second once 3 or more clients send work. Keep 1 unless your work is mostly long answers. Tables, setup and how to repeat the tests: [docs/benchmarks](benchmarks/).

## Context size (measured 2026-12-12)

`MODEL_CONTEXT` is the context of **each slot**, in tokens (default 16384). The model unit starts `llama-server` with `-c MODEL_CONTEXT x MODEL_PARALLEL`, so two slots of 16384 tokens are `-c 32768`. The client sends one chunk per request. A chunk of `AXIWORKER_CTX_CHARS` characters (default 40000, about 12k tokens), the prompt around it and the answer must fit in one slot; 16384 is enough for the default chunk.

**What it costs.** GPU memory, reserved when the unit starts, whether or not a long prompt ever arrives. The dispatcher does not use the context, and `MAX_TOKENS` caps the answer, not the prompt. The cost of more context is the cost of one more slot of the same size. Measured with `nvidia-smi` on a test server (context 8192 tokens per slot, all layers on the GPU):

| Model | VRAM, one slot of 8192 tokens | Each extra slot of 8192 tokens |
|---|---|---|
| Bonsai-8B Q1_0 (build 12303) | 2,542 MiB | +1,152 MiB |
| Ternary-Bonsai-2-4B | 2,092 MiB | +306 MiB |
| Ternary-Bonsai-2-9B | 3,190 MiB | +306 MiB |
| Ternary-Bonsai-8B | 3,474 MiB | +1,152 MiB |
| Ternary-Bonsai-2.5-27B Q2_0 | 8,166 MiB | +662 MiB |
| Qwen3-4B-Instruct-2507 F16 | 9,274 MiB | +1,152 MiB |

The cost depends on the model: it is the size of the attention cache, which grows with the layers, the KV heads and their size. For the Ternary-Bonsai-2.5-27B (live setup), only 16 of its 64 layers keep an attention cache, so one token costs 64 KiB: 16 layers x 4 KV heads x (256 for the key + 256 for the value) x 2 bytes (the other layers keep a small fixed state per slot). The live worker with 16384 tokens takes 8,678 MiB, 512 MiB more than the 8,166 MiB of the test server at 8192 tokens, which is the same 64 KiB per token. For one slot, from the weights and buffers (about 7.5 GiB) and 64 KiB per token (the rows above 16384 are computed from the model header, not measured):

| Context of one slot | Context memory | Worker in total |
|---|---|---|
| 16,384 (default) | 1 GiB | about 8.5 GiB (measured 8,678 MiB) |
| 32,768 | 2 GiB | about 9.5 GiB |
| 65,536 | 4 GiB | about 11.5 GiB |
| 131,072 | 8 GiB | about 15.5 GiB |
| 262,144 | 16 GiB | about 23.5 GiB: no room left on a 24 GB card |

**The limit of the model** is in its GGUF file (`context_length`): 262,144 tokens for the Ternary-Bonsai-2.5-27B. Do not set `MODEL_CONTEXT` above it. A very long prompt also takes longer to process; how much longer was not measured.

**To change it:**

1. Set `MODEL_CONTEXT` in `/etc/axiworker/axiworker.conf`. Check that the card has the memory for it, counting every other program on the GPU (`nvidia-smi`).
2. Set the chunk size of the clients to fit: `AXIWORKER_CTX_CHARS` (environment) or `ctx_chars` in `~/.config/axiworker/config.json`. Count about 3.3 characters per token and keep about 4,000 tokens for the prompt and the answer, as the default does: for 65,536 tokens, about 200000 characters. Without this the clients keep sending chunks of 40000 characters and the larger context is never used. `local_status` warns when a chunk does not fit the context the server reports.
3. Run `bash deploy/install-axiworker.sh --dry-run`, then `sudo bash deploy/install-axiworker.sh` without `--skip-gpu`: the model unit's `-c` changes, and the unit restarts, so the worker is down for a moment. `--update-limits` is not needed, because the dispatcher does not use the context.
4. Check: `axiworker status` answers, and `nvidia-smi` shows the engine with the memory you expect.

**Watching it.** The dispatcher counts every prompt the model refuses because it does not fit the context of a slot (`dispatcher_context_exceeded_total`, HTTP 400 `exceed_context_size_error` from llama.cpp; the caller still gets the model's answer, and the client tells it to lower `AXIWORKER_CTX_CHARS`). The alert `AxiworkerContextTooSmall` fires on any such refusal in 15 minutes, and the Grafana dashboard Axiworker shows them in the panel "Prompts that did not fit the context". Next to it, "Longest context vs context size" shows the longest request the model has handled since it started (prompt plus answer) against the context of one slot: when the first line reaches the second, requests are cut or refused for length. The count covers the prompt only; an answer cut short by a full context shows in that panel but not in the counter. Every other HTTP 400 is counted too (`dispatcher_upstream_errors_total{kind="bad_request"}` for the model, `dispatcher_bad_requests_total` for a malformed request the dispatcher refused), without an alert: see `docs/alerts.md`.

## GPU budget (24 GB card, as measured)
The live worker (Ternary-Bonsai-2.5-27B Q2_0, 16384 tokens, one slot) takes **8.7 GB**: about 7.5 GB of weights, 1 GB of attention cache and the buffers. The first setup, Bonsai-8B Q1_0, took **3.7 GB** (weights 1.16 GB + 16k KV cache + buffers). Size anything else that shares the card around it (a larger
model with a q8 KV cache, 16k context or a smaller quantization); benchmark runs next to the worker include its memory in their VRAM
and speed numbers. The table in "Context size" gives the memory of each measured model.

## Known limits and follow-ups
- The dispatcher counts up to 200 distinct session ids since its start; later ones share `client="other"` in the per-session panels.
  Restart the dispatcher weekly or raise the limit if that panel gets crowded.
- The model's API key and the clients' key are the same value on an installation moved from an older layout (the MCP client reads keys
  from `/etc/axiworker` or `~/.config/axiworker`). A fresh install creates two different keys. Rotate the model's own key once
  every session uses the queue, so nobody can bypass it.
- Audit database: off unless `AUDIT=yes` in `axiworker.conf`. It records every deadline expiry, cancellation, disconnect and upstream
  abort per request, and with `AUDIT_REQUEST_LOG=yes` one row per request (metadata only). Setup: `docs/install.md`, "With the audit
  log". The installer never overwrites an existing dispatcher `config.json`.
- More queues: the LIGHT-only config has one queue, one per model. A second model would be a second block like the LIGHT one in `dispatcher/config.example.json`.
