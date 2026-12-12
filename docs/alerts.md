# Alerts

Seven Prometheus alert rules watch the Axiworker (the small model behind the dispatcher queue). They live in
`prometheus/rules/axiworker.yml` and are tested with `promtool` in `prometheus/test/axiworker.test.yml`.

## How they work

```mermaid
flowchart LR
    D["dispatcher /metrics"] --> X["exporter<br/>every 15 s"]
    M["engine /metrics<br/>(llama.cpp, vLLM, SGLang)"] --> X
    X --> F["axiworker.prom<br/>(node_exporter textfile)"] --> P["Prometheus<br/>rules"] --> A["Alertmanager<br/>or your notifier"]
```

- Every series reaches Prometheus through ONE node_exporter textfile, so there is no extra scrape job.
- The expressions select by metric name only (no `job` or `instance` filter), so they work whatever your host names are.
- A host that is switched off loses its series, so no rule fires for it. A dead exporter on a live host is caught by
  `AxiworkerMetricsStale`.
- The queue is LIGHT only. Class 1 (interactive agent sessions) has a 300 s deadline: a request still queued then is dropped and
  answered with HTTP 504.

## The rules

| Alert | Severity | Fires when | For | What it means and what to do |
|---|---|---|---|---|
| `AxiworkerDown` | critical | `dispatcher_upstream_up == 0` or `axiworker_scrape_success == 0` | 2 m | The dispatcher cannot reach the model, or the exporter cannot read a target. Sessions get 503 or fall back to doing the work themselves. Run `journalctl -u dispatcher` and `journalctl -u axiworker-llm`. |
| `AxiworkerQueueWaitHigh` | warning | p95 of `dispatcher_queue_wait_seconds` over 5 m is above 60 s | 10 m | The model is saturated or stuck. Requests are close to the 300 s deadline. Check the "Axiworker" dashboard and how many sessions send work. |
| `AxiworkerQueueLong` | warning | `sum(dispatcher_queue_length)` is above 20 | 5 m | Too many sessions, or a slow model. Same checks as above. |
| `AxiworkerDeadlineDrops` | warning | any increase of `dispatcher_requests_dropped_total{reason=~"deadline.*"}` in 10 m | none | At least one caller waited past its deadline and got HTTP 504. Find the cause in the queue wait panels. |
| `AxiworkerContextTooSmall` | warning | any increase of `dispatcher_context_exceeded_total` in 15 m | none | The model refused a prompt because it does not fit the context of a slot (HTTP 400, llama.cpp `exceed_context_size_error`), so that chunk got no answer. Raise `MODEL_CONTEXT` or lower `AXIWORKER_CTX_CHARS`: `docs/runbook.md`, "Context size". llama.cpp only. |
| `AxiworkerModelSaturated` | warning | model busy more than 90% of the time (`rate(dispatcher_service_seconds_sum[5m])`) | 15 m | The queue keeps growing (above 80% it already does). Reduce the load or batch work with the `batch:` client prefix. |
| `AxiworkerMetricsStale` | warning | `axiworker.prom` last written more than 120 s ago | 2 m | The exporter stopped, so the dashboard and the other alerts are blind. Run `journalctl -u axiworker-metrics`. |
| `AxiworkerSlowDecode` | warning | tokens per second over 15 m below 25, with traffic present | 15 m | The model may have fallen back to the CPU. The live Ternary-Bonsai-2.5-27B decodes 55 to 67 tok/s on the GPU, so 25 is the threshold; Bonsai-8B did 150+ on the GPU and 41 on the CPU, so use 80 with it. Check `nvidia-smi` and `journalctl -u axiworker-llm`. |

Every HTTP 400 is counted once by its cause: `dispatcher_context_exceeded_total` (the model: the prompt does not fit, the alert above), `dispatcher_upstream_errors_total{kind="bad_request"}` (the model: any other reason) and `dispatcher_bad_requests_total` (the dispatcher refused a malformed request). Together they equal `dispatcher_responses_total{code="400"}`. Only the first has an alert; the other two are on the dashboard ("Upstream errors by kind", "Rejected by reason"). A few 400s can be normal: the MCP client tries a stricter answer format first and falls back when the model refuses it.

`AxiworkerSlowDecode` uses generated tokens divided by seconds spent generating. It does not use the llama.cpp gauge
`predicted_tokens_seconds`: llama.cpp resets that gauge at every `/metrics` read, so sparse traffic would keep it near zero.
Set the threshold from your model's own speed: about 40% of what it normally decodes at (the table above has the numbers of the two models measured here).

**Other engines.** `AxiworkerDown` covers every engine: the exporter reports `axiworker_scrape_success{target="engine"}` (and
`axiworker_engine_up`) for vLLM, SGLang and `generic`, and `target="llama"` for llama.cpp. `AxiworkerSlowDecode` stays llama.cpp only
(`axiworker_llamacpp_tokens_predicted_*`): it needs the time the engine spent generating, which only llama.cpp reports, and the generation
counters of the other engines cannot be divided by a busy time that is not theirs. The dispatcher's service time includes reading the
prompt, so tokens per service second is no decode speed and a threshold on it would fire on prompt-heavy work or stay silent on the CPU. So
there is no engine-independent speed alert; the dashboard "Axiworker (other engines)" shows tokens per service second without a threshold.
The queue alerts (`dispatcher_*`) do not depend on the engine.

## Install

1. Make sure node_exporter serves the exporter's textfile folder (see `docs/install.md`).
2. Copy `prometheus/rules/axiworker.yml` to your rules folder, or run `prometheus/install-axiworker-monitoring.sh`.
3. Check the config: `promtool check config /etc/prometheus/prometheus.yml`.
4. Reload Prometheus.
5. Run the rule tests any time you change a threshold: `promtool test rules prometheus/test/axiworker.test.yml`.

Routing (who gets the page) is yours: the rules only set the `severity` label (`critical` or `warning`).
