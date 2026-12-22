<p align="center">
  <img src="docs/logo/axiworker.svg" alt="Axiworker logo" width="96" height="96">
</p>

# Axiworker

[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/Axiumine/axiworker/badge)](https://scorecard.dev/viewer/?uri=github.com/Axiumine/axiworker)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/17793/badge)](https://www.bestpractices.dev/projects/17793)
[![CodeQL](https://github.com/Axiumine/axiworker/actions/workflows/codeql.yml/badge.svg)](https://github.com/Axiumine/axiworker/actions/workflows/codeql.yml)
[![CI](https://github.com/Axiumine/axiworker/actions/workflows/ci.yml/badge.svg)](https://github.com/Axiumine/axiworker/actions/workflows/ci.yml)
[![Grafana Dashboard: Axiworker](https://img.shields.io/badge/Grafana-26189-orange?logo=grafana)](https://grafana.com/grafana/dashboards/26189)
[![Grafana Dashboard: every request](https://img.shields.io/badge/Grafana-26190-orange?logo=grafana)](https://grafana.com/grafana/dashboards/26190)
[![Grafana Dashboard: other engines](https://img.shields.io/badge/Grafana-26192-orange?logo=grafana)](https://grafana.com/grafana/dashboards/26192)
[![npm](https://img.shields.io/npm/v/@axiumine/axiworker)](https://www.npmjs.com/package/@axiumine/axiworker)
[![License: AGPL v3](https://img.shields.io/badge/license-AGPL--3.0-2563eb.svg)](LICENSE)

![The Axiworker dashboard: queue wait (demo data)](screenshots/axiworker/1.png)

**A small local LLM that does the cheap, high-volume work of your coding agents, behind a fair queue, with every request visible in Grafana.**

[Install](docs/install.md) · [Runbook](docs/runbook.md) · [Alerts](docs/alerts.md) · [Dashboards](#dashboards) · [Audit log](docs/audit.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

> **Status: early releases (0.x).** Every release is on the [releases page](https://github.com/Axiumine/axiworker/releases) and on npm as `@axiumine/axiworker`; until 1.0, read the [changelog](CHANGELOG.md) before you upgrade. Everything site-specific is configuration: the installer reads `/etc/axiworker/axiworker.conf`, the dashboards take generator options.

## The idea

The expensive agent plans and judges; the local model (free, private, on your GPU) does the repetitive reading. The agent writes precise yes/no checks, the worker runs them over many files, and only the flagged or uncertain results come back to be verified by the agent. The dispatcher speaks plain OpenAI-style HTTP, so any agent or tool can send requests to it, and the client is a command line, `axiworker`, with an MCP server as an alternative (Claude Code is the tested agent). The engine behind the queue is meant to be replaceable; llama.cpp is the tested reference setup (see the "Engines" note in [dispatcher/README.md](dispatcher/README.md)).

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent (any agent that runs commands)
    participant M as axiworker CLI (or MCP)
    participant D as Dispatcher (fair queue)
    participant E as Inference engine (GPU)
    A->>M: axiworker checklist: files + yes/no questions
    M->>D: requests, X-Client-Id = session
    D->>E: up to N requests at once (default 1), fair per session
    E-->>D: YES / NO per check
    D-->>M: answers
    M-->>A: only the flagged and unsure items
    Note over A: verifies every hit itself
```

## How it fits together

```mermaid
flowchart TD
    A["Agent sessions, scripts, CI"] -->|"axiworker CLI or MCP tools, X-Client-Id = session"| M["Client (mcp/)"]
    M -->|"HTTP"| D["Dispatcher :8090<br/>at most N requests in the model (default 1),<br/>fair per session, priorities, deadlines"]
    D -->|"N slots (default 1)"| E["Inference engine :8091<br/>the model stays on the GPU"]
    D -. "/metrics" .-> X["Exporter, every 15 s<br/>node_exporter textfile"]
    E -. "/metrics, /slots" .-> X
    X --> P[("Prometheus")]
    P --> G["Grafana dashboard<br/>Axiworker"]
    D -. "one row per request (optional)" .-> PG[("PostgreSQL")]
    PG --> G2["Grafana dashboard<br/>every request"]
```

## What is in it

| Part | Folder | What it does |
|---|---|---|
| Client | [`mcp/`](mcp/) | The `axiworker` command line (`checklist`, `classify`, `summarize`, `status`) and an MCP server with the same four jobs. Plain Node, no dependencies, one shared library. One `X-Client-Id` per session. |
| Dispatcher | [`dispatcher/`](dispatcher/) | The queue in front of the model: N requests at once (default 1), fair per session, priorities, deadlines, Prometheus metrics, optional PostgreSQL log. Python. |
| Model unit and installer | [`deploy/`](deploy/) | systemd units kept on the GPU (no silent CPU fallback), a config file, and an installer with probe and rollback. |
| Exporter | [`exporter/`](exporter/) | Writes engine and dispatcher metrics to a node_exporter textfile every 15 s: no extra port, no extra scrape job. |
| Dashboards | [`grafana/`](grafana/) | Three dashboards (JSON in [`grafana/dashboards/`](grafana/dashboards/), import forms in [`grafana/dashboards/library/`](grafana/dashboards/library/)) and their generators, a clean-room test, deploy script. |
| Alerts | [`prometheus/`](prometheus/), [`docs/alerts.md`](docs/alerts.md) | Seven alert rules with promtool tests, and a page that explains each one. |
| Docs | [`docs/`](docs/) | Install, runbook, alerts, [the prompt for your CLAUDE.md](docs/install.md#8-connect-your-agent-claude-code-shown) and [its variants](docs/claude-md.md), [benchmarks](docs/benchmarks/), audit log, quality gates, grafana.com publishing. |

## Command line first, MCP as the alternative

Your agent talks to Axiworker with the `axiworker` command (a normal Bash call); the MCP server does the same four jobs and stays supported for people and clients that prefer tools. Both run the same library, so the limits are identical: private endpoint only, files only inside your roots, secret files refused, model text fenced as untrusted.

Install it from npm (the package is signed with npm provenance, check it with `npm audit signatures`):

```bash
npm install -g @axiumine/axiworker
```


```bash
axiworker summarize --instruction "List the failing tests and why" --file build.log
axiworker checklist --check "Does this diff build SQL by string concatenation?" --file 'src/**/*.js'
axiworker classify --label bug --label feature --instruction "Which one is this issue?" --items-file issues.json
axiworker status
```

Why the command line is the default:

- **Fewer tokens in every session.** An MCP server puts its tool descriptions and schemas into the agent's context (or costs a tool-search round trip to load them). A CLI call is one short line; the help text is read only when needed.
- **Works everywhere.** Shell scripts, git hooks, cron, CI and any agent that can run a command, not only MCP clients. Pipe data in with `--items-file -` or `--text -`, get machine-readable output with `--json`, branch on the exit status (0 done, 1 worker could not do it, 2 wrong usage).
- **The priority classes get a use.** `--priority 3` (bulk and nightly jobs, six hours of patience) or `--priority 2` (CI and hooks, fifteen minutes) let jobs wait behind interactive sessions (class 1, the default), with no code change.
- **Fair per session without a process per session.** The CLI takes the session id from the environment, so the fair queue still sees one client per session. MCP starts a Node server for each session and keeps it running.
- **One permission rule.** `Bash(axiworker:*)` in the agent's settings instead of a prompt or an allow entry per MCP tool.
- **Easy to debug.** Run the exact command in a terminal and see the answer, the same text the agent saw.

Set up: after the `npm install` above, allow `Bash(axiworker:*)` in your agent's settings and put the prompt block of [docs/install.md, step 8](docs/install.md#8-connect-your-agent-claude-code-shown) in your `CLAUDE.md`. The few lines to change for "command line with MCP as the fallback", "MCP only" or a yes/no gating tool such as Jev are in [docs/claude-md.md](docs/claude-md.md). Details: [mcp/README.md](mcp/README.md).

## Supported inference engines and models

The dispatcher speaks the OpenAI chat-completions API, so any engine that offers it can sit behind the queue. What is tested, on the reference machine (NVIDIA RTX PRO 4000 Blackwell, 24 GB):

| Engine | Tested version | Status |
|---|---|---|
| [llama.cpp](https://github.com/ggml-org/llama.cpp), also the [PrismML build](https://github.com/PrismML-Eng/llama.cpp) for 1-bit and ternary models | PrismML builds 12303 and 12335 | Reference engine: installer and systemd unit, slots (`MODEL_PARALLEL` = `llama-server -np`), all metrics, per-request speeds, dashboard "Axiworker", all alerts, benchmarks. |
| [vLLM](https://github.com/vllm-project/vllm) | 0.35.0 | Metrics through the exporter (`ENGINE_KIND=vllm`), dashboard "Axiworker (other engines)", benchmarks in attach mode. The dispatcher in front of it was tested (`parallel` 1 and 4). You start the engine yourself. No per-request speed panels, no slow-decode alert. |
| [SGLang](https://github.com/sgl-project/sglang) | 1.0.0 | Same as vLLM (`ENGINE_KIND=sglang`; start it with `--enable-metrics`). |
| [bitnet.cpp](https://github.com/microsoft/BitNet) (Microsoft's llama.cpp fork for 1.58-bit models) | build 9918 (390c30775) | Benchmarks only, on the CPU (`slot_bench.py --cpu`, `quality_bench.py`): about 0.36 yes/no checks per second with 8 threads of a Ryzen 9 9950X3D. Not run behind the queue, and not supported by the installer, which starts llama.cpp on the GPU. The model tested, BitNet b1.58 2B4T, scores too low to use ([known issues](docs/known-issues.md)). |
| Any OpenAI-compatible server | - | `ENGINE_KIND=generic`: queue, dispatcher metrics and an up/down probe only. |
| [TensorRT-LLM](https://github.com/NVIDIA/TensorRT-LLM) | 1.3.0 (NGC container, `trtllm-serve`) | Metrics through the exporter (`ENGINE_KIND=trtllm`; start the server with `return_perf_metrics: true` in its extra options file): token counters and end-to-end latency only, no running, waiting or KV cache series. The dispatcher in front of it was tested. Benchmarks in attach mode: Qwen3-4B-Instruct-2507 in BF16, [page](docs/benchmarks/qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#bf16-tensorrt-llm). |

Models with a measured result (one page per model, GPU, quantization and engine in [docs/benchmarks](docs/benchmarks/)): [Bonsai-8B](docs/benchmarks/bonsai-8b/README.md) (Q1_0), [Ternary-Bonsai-8B](docs/benchmarks/ternary-bonsai-8b/README.md), [2-4B](docs/benchmarks/ternary-bonsai-2-4b/README.md) and [2-9B](docs/benchmarks/ternary-bonsai-2-9b/README.md) (PQ2_0), [2.5-27B](docs/benchmarks/ternary-bonsai-2-5-27b/README.md) (Q2_0) [Qwen3-4B-Instruct-2507](docs/benchmarks/qwen3-4b-instruct-2507/README.md) (BF16 on vLLM and SGLang, F16 on llama.cpp) and [BitNet b1.58 2B4T](docs/benchmarks/bitnet-b1-58-2b-4t/README.md) (I2_S, CPU only, bitnet.cpp). Other models work the same way; the benchmark script measures yours. The ternary models need the PrismML build 12335 or newer; `Ternary-Bonsai-8B-Q2_0.gguf` does not load on either build tested, its `PQ2_0` file does.

## Benchmarks

The 1-bit and ternary Bonsai models on the reference machine, with the most clients tested. **Every result, every model, every engine and GPU is in [docs/benchmarks](docs/benchmarks/)**: Qwen3-4B on vLLM, SGLang and llama.cpp, VRAM per slot, latency tables and how each test works.

<!-- bench-table:start -->
Measured on NVIDIA RTX PRO 4000 Blackwell (24467 MiB) with llama.cpp (PrismML builds: 12303 for Bonsai-8B, 12335 for the other models), 8 clients at once. Requests per second, higher is better; a dash is a slot count that was not run.

**Yes/no checks**

| Model | Quantization | 1 slot | 4 slots |
|---|---|---|---|
| Bonsai-8B | Q1_0 | 1.80 | 1.79 |
| Ternary-Bonsai-2-4B | PQ2_0 | 2.50 | 2.15 |
| Ternary-Bonsai-2.5-27B | Q2_0 | 0.49 | - |
| Ternary-Bonsai-2-9B | PQ2_0 | 1.76 | 1.66 |
| Ternary-Bonsai-8B | PQ2_0 | 1.59 | 1.74 |

**Summaries**

| Model | Quantization | 1 slot | 4 slots |
|---|---|---|---|
| Bonsai-8B | Q1_0 | 0.84 | 1.03 |
| Ternary-Bonsai-2-4B | PQ2_0 | 0.73 | 1.12 |
| Ternary-Bonsai-2.5-27B | Q2_0 | 0.14 | - |
| Ternary-Bonsai-2-9B | PQ2_0 | 0.45 | 0.79 |
| Ternary-Bonsai-8B | PQ2_0 | 0.56 | 0.97 |
<!-- bench-table:end -->

Slots are optional (`MODEL_PARALLEL`, default 1): they help long answers a little and not yes/no checks. The tests and the method are in [docs/benchmarks](docs/benchmarks/).

### Help us fill the table

Every number above comes from one machine. **Your GPU, your model or your engine would make this table useful for everyone**, and the speed tests take about half an hour of a quiet machine (three runs of about 10 minutes for a model of 8B or less; a 27B model takes about four times longer). The optional quality runs come on top: two runs of 8 to 13 minutes each for a model of 4B to 9B on the reference GPU, two of 31 minutes for the 27B, and 65 to 90 minutes per run on a CPU. We most want: other NVIDIA cards (RTX 3090, 4090, 5090, laptop GPUs, data-center cards), other quantizations of the models above, and vLLM, SGLang or other engines on any model they can run.

Send it as a pull request, with these rules (the full steps are in [docs/benchmarks](docs/benchmarks/README.md#send-your-result)):

1. Run `dispatcher/tools/slot_bench.py` as described there and keep the JSON files exactly as the script wrote them. We never edit numbers; we may ask you to run again if a value looks off.
2. Branch from `main`. Add only the data files under `docs/benchmarks/<model>/data/<gpu>/<quantization>/`, run `python3 -I dispatcher/tools/bench_page.py docs/benchmarks --readme README.md` and commit the pages it rewrites.
3. Add one line to the credits below: your GitHub name (or "anonymous"), GPU, model, quantization and engine.
4. Follow [CONTRIBUTING.md](CONTRIBUTING.md): signed commits, a message like `docs(benchmarks): <model> on <GPU>`, no host names, user names, paths or IPs (the JSON holds none; check anyway). CI checks the pages against the data.

No time for a pull request? Open the [Benchmark result](../../issues/new?template=benchmark.yml) form and paste the files; a maintainer will do the rest.

### Benchmark credits

Thank you to everyone whose result is in the tables. Each accepted result adds a line here.

- The maintainers: RTX PRO 4000 Blackwell (24 GB), the reference machine (all results so far).

## Which model to use

The speed tables above say how fast a model answers, not whether the answers are good. The quality scores ([docs/benchmarks/scoring.md](docs/benchmarks/scoring.md), dataset v2: two runs for each model, answers reviewed by a person) say that. For the Axiworker, with a big model such as Claude Sonnet 5.5 or Opus 5.5 in charge, the best choice is **Ternary-Bonsai-2.5-27B with thinking off** (`MODEL_REASONING=off`).

| Model | Recall of yes | Precision of yes | Right label | Facts kept | Invented | Yes/no checks per second |
|---|---|---|---|---|---|---|
| Ternary-Bonsai-2.5-27B, thinking off | 98.6% | 96.5% | 95.8% | 94.8% | 9.2% | 0.49 |
| Ternary-Bonsai-2-9B, thinking off | 88.7% | 78.7% | 84.1% | 85.7% | 3.0% | 1.76 |
| Ternary-Bonsai-8B | 75.6% | 74.6% | 83.4% | 80.5% | 1.3% | 1.59 |
| Bonsai-8B (Q1_0) | 69.2% | 65.4% | 65.1% | 74.5% | 2.9% | 1.80 |

The full table, with every model and the dataset counts, is in [docs/benchmarks](docs/benchmarks/#quality-of-the-answers). The score of a model is the mean of two runs; the model pages in that folder give the 95% interval of each score, and two models whose intervals overlap are not told apart. The smaller dataset v1 (provisional: a person has not reviewed its answers) gives the same order.

### Why this one

- **A missed `yes` is the costly error.** The big model opens every `yes` and `unsure` and never looks at a `no`, which only means "not flagged". A false `yes` costs one read; a missed one costs a problem nobody looks at. So recall of `yes` decides, and the 27B misses about 1% of the real ones where Bonsai-8B misses about 31%.
- **Thinking off is required for the Ternary models.** A model that thinks first spends the answer tokens of a check on its thoughts and returns an empty answer; on the test the 27B with thinking on gets 3.7% of the labels right. Set `MODEL_REASONING=off` in `axiworker.conf` (the unit then starts `llama-server --reasoning off`).
- **The price is speed.** About 3.7 times slower than Bonsai-8B on yes/no checks (0.49 against 1.80 per second with 8 clients), and 0.14 summaries per second. A session that sends many questions over many files waits longer; the queue's limit for a waiting session (5 minutes) is the number to watch. If the speed or the GPU memory is a problem, Ternary-Bonsai-2-9B with thinking off is as fast as Bonsai-8B with 19 points more recall.
- **It invents some summary content** (9.2% on the test). The big model must open the source for anything it acts on, as for every worker answer.

### With Sonnet 5.5 or Opus 5.5

The worker does the same job for both: it reads many files, logs or items and returns hints, and the big model checks what is flagged. The pairing itself has not been measured; this is reasoning from the scores above.

- **Opus 5.5:** the saving is larger, because every token kept out of its context costs more, and it is better at writing the narrow one-property questions this worker answers best and at seeing that a hint does not hold up.
- **Sonnet 5.5:** it still makes sense, with the same discipline: precise questions, and every `yes` or `unsure` opened before acting.
- **Either way:** reasoning, design, debugging, security verdicts and single items stay with the big model.

## Numbers

Measured on an RTX PRO 4000 Blackwell with Bonsai-8B Q1_0 and prompts of about 3k tokens. The CPU column is an AMD Ryzen 9 9950X3D (16 cores) limited to 8 threads only, so it shows the gap to the GPU, not the best this CPU can do.

| | GPU | CPU, 8 threads only |
|---|---|---|
| Decode | 325 tok/s | 41 tok/s |
| Prefill | about 5,000 tok/s | 157 tok/s |
| VRAM | 3.7 GB | none |

One check takes about 0.75 s in the model. These waits come from a simulation with the real scheduler, not from a limit of the software: with 20 sessions asking at once the last one waits 15.6 s; with 40 sessions sending two requests each, p95 is 33 s and every request is answered.

## Quick start

```bash
cp deploy/axiworker.conf.example /etc/axiworker/axiworker.conf   # set MODEL_FILE, ENGINE_BIN, ENGINE_KEY_FILE
sudo deploy/install-axiworker.sh --dry-run                      # read every step first
sudo deploy/install-axiworker.sh                                # GPU probe, dispatcher, exporter; rolls back if the probe fails
```

Step by step on a clean machine (NVIDIA driver, llama.cpp built with CUDA, a GGUF model, node, python3, a node_exporter textfile directory): [docs/install.md](docs/install.md). Operation: [docs/runbook.md](docs/runbook.md).

## Dashboards

Import by ID in Grafana (Dashboards, New, Import), import the JSON from [`grafana/dashboards/library/`](grafana/dashboards/library/), or deploy from this repository with [`grafana/deploy/deploy-grafana.sh`](grafana/deploy/).

| Dashboard | Source | Import | Screenshots |
|---|---|---|---|
| **Axiworker**: queue wait, load, problems, model, GPU, health | Prometheus | [26189](https://grafana.com/grafana/dashboards/26189), [JSON](grafana/dashboards/library/axiworker.json) | [screenshots/axiworker](screenshots/axiworker/) |
| **Axiworker: every request**: wait, delivery and speed of each request | PostgreSQL | [26190](https://grafana.com/grafana/dashboards/26190), [JSON](grafana/dashboards/library/axiworker-requests.json) | [screenshots/every-request](screenshots/every-request/) |
| **Axiworker (other engines)**: the same board for vLLM, SGLang and other engines | Prometheus | [26192](https://grafana.com/grafana/dashboards/26192), [JSON](grafana/dashboards/library/axiworker-engine.json) | [screenshots/other-engines](screenshots/other-engines/) (demo data) |

The audit log behind the second dashboard is described end to end in [docs/audit.md](docs/audit.md). Publishing notes: [docs/grafana-com.md](docs/grafana-com.md).

## Development

All work lands on `main` by pull request, which runs no CI; nobody pushes to it directly, and the full CI runs on the release tag. Tests, branch flow and the invariants that must not break (the dispatcher keeps as many requests in the model as it has slots, the model stays on the GPU, metadata only in logs and rows, secrets never printed) are in [AGENTS.md](AGENTS.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

## Security

Report vulnerabilities privately: [SECURITY.md](SECURITY.md). Secrets are read from files or Infisical at run time and never printed ([docs/quality.md](docs/quality.md)).

## License

[AGPL-3.0](LICENSE).
