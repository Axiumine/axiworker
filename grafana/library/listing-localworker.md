# Listing text: Local worker (Prometheus)

Files: `grafana/dashboards/library/localworker.json` (Classic dashboard JSON with `__inputs` and `__requires`).
Screenshots to upload, in this order (real data, 1920x1080, five minutes of gentle load from `dispatcher/tools/repo_audit_load.py`): `screenshots/local-worker/1.png` to `5.png` in the repository root.

## Title

Axiworker: Local worker (a local LLM behind a fair queue)

## Short description (one line)

Queue wait, load, errors, model speed, GPU and health of a local small model that many coding-agent sessions share through the Axiworker dispatcher queue.

## Tags and categories

Axiumine, axiworker, llm, llama.cpp, queue, dispatcher, prometheus, node_exporter, gpu. Data source: Prometheus.

## Description (README, Markdown)

A small local model (one request at a time; reference engine llama.cpp) does the cheap, high-volume work of many coding-agent sessions. [Axiworker](https://github.com/Axiumine/axiworker) puts a fair queue, the dispatcher, in front of it. This dashboard answers the first question an operator has: **how long do sessions wait?** It also shows whether the model is saturated, what goes wrong, how fast the model is, and whether the exporter is alive.

**What it shows** (52 panels, seven rows)

- **Waiting in the queue**: waiting now, oldest waiter, wait p50 / p95 / p99 and average, wait over time, queue length by priority, a heatmap of the wait distribution, wait against service time.
- **Load**: model busy share, requests in the system, active sessions, served per minute, the ten busiest sessions.
- **Problems**: requests dropped (by reason), rejected, upstream errors, authentication failures, responses by HTTP code, burst continued or cut.
- **Model (inference engine)**: tokens per second, prompt-cache reuse, decode and prefill speed, requests inside the engine, slot busy, longest context against context size.
- **GPU**: worker decode speed (must stay on the GPU) and, when the NVIDIA DCGM exporter is present, card memory, utilisation, power and temperature.
- **Health**: dispatcher and engine scrape status, model up or down, exporter freshness, text file errors.
- **Speed per request**: prefill and decode speed p50 / p95 per request, tokens in and out, end-to-end time, cache hit ratio, requests without timings.

An `Instance` variable (All by default) selects the node_exporter instance that carries the worker's metrics. Every query selects by metric name (`dispatcher_*`, `localworker_*`), so no job or instance name has to match.

**What it needs**

- A Prometheus data source (you pick it on import).
- The Axiworker dispatcher (`/metrics`) and the Axiworker exporter, which writes the dispatcher and llama.cpp metrics to a node_exporter textfile every 15 s, scraped by your node_exporter job.
- Optional: the NVIDIA DCGM exporter, for the GPU memory, utilisation, power and temperature panels and the GPU memory stat in the Health row (no other panel needs it; those show "no data yet" without it).
- Optional: the seven alert rules of the repository (`prometheus/rules/localworker.yml`), which this dashboard refers to in its panel help texts.

**Import**: Dashboards, New, Import, enter the ID of this page or upload the JSON, choose your Prometheus data source for the input `DS_PROMETHEUS`. Needs Grafana 12 or newer. Tested on Grafana 12.2, 13.0 and 13.2 against synthetic data (every panel returns data without an error); see `docs/grafana-com.md` in the repository.

**Companion dashboard**: "Local worker: every request" shows the exact wait, delivery time and speed of each single request from the dispatcher's PostgreSQL log.

Source, installer, exporter, dispatcher and alert rules: https://github.com/Axiumine/axiworker. License: AGPL-3.0.

## Revision note (first upload)

First public release of the dashboard.
