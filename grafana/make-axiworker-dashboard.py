#!/usr/bin/env python3
"""Generate dashboards/axiworker.json: the local LLM worker (dashboard "Axiworker"), or with --engine normalized
dashboards/axiworker-engine.json (dashboard "Axiworker (other engines)").

Many coding-agent sessions share one small model (llama.cpp, by default one request at a time) through a queue, the dispatcher.
The question this dashboard answers first: how long do clients wait in the queue?
Sources. Everything of the worker arrives through ONE node_exporter textfile (axiworker.prom, written by the exporter
timer axiworker-metrics), so Prometheus sees it under the instance of that node_exporter. Every selector is the metric
name plus the optional dashboard variable `instance` (All by default); there is no job or instance filter in the queries:
- dispatcher_*: the dispatcher's own /metrics (only queue="LIGHT"; client = one agent session, more than 200 share "other");
  the row "Speed per request" uses its per-request token counters and speed histograms (dispatcher_prompt_tokens_total,
  dispatcher_prompt_cached_tokens_total, dispatcher_completion_tokens_total, dispatcher_prefill_tokens_per_second,
  dispatcher_decode_tokens_per_second, dispatcher_request_total_seconds, dispatcher_timings_missing_total);
  the exact value of each single request is in the PostgreSQL log, dashboard `Axiworker: every request` (uid axiworker-requests,
  make-axiworker-requests-dashboard.py);
- axiworker_llamacpp_*, axiworker_llama_slot_*: llama.cpp /metrics and /slots, renamed by the exporter (form "Axiworker");
- axiworker_engine_*: the engine-independent series the exporter builds for every engine (llama.cpp, vLLM, SGLang, generic): the
  form "Axiworker (other engines)" (--engine normalized, uid axiworker-engine) reads these instead, in the row "Model (inference
  engine)", the first GPU stat and the health stat of the engine; every other row is the same;
- axiworker_scrape_*, axiworker_exporter_run_timestamp_seconds, node_textfile_*: the exporter itself;
- DCGM_FI_DEV_*: the NVIDIA DCGM exporter, the whole card, for scale. Optional: --no-gpu leaves those panels out. They are not
  filtered by `instance`, because the DCGM exporter is a different target (another instance label) than node_exporter.
Run:  python3 make-axiworker-dashboard.py [--prom-uid UID] [--no-gpu]      provisioning form (default uid axiworker-prometheus)
      python3 make-axiworker-dashboard.py --library [--no-gpu]             grafana.com / import form (dashboards/library/)
      python3 make-axiworker-dashboard.py --engine normalized [...]        the form for vLLM, SGLang and other engines
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dashlib  # noqa: E402

O = dashlib.options(__doc__, "axiworker", "--prom-uid", "axiworker-prometheus", "prometheus", "DS_PROMETHEUS", with_gpu=True,
                    engine_file="axiworker-engine")
ENG = O.engine == "normalized"   # the form for engines other than llama.cpp
DS = O.ds
NOVALUE = "no data yet"  # shown before the dispatcher is installed (no series at all)
INSTANCE = 'instance=~"$instance"'  # the only label filter on a series: the dashboard variable, All = every instance
TEXTFILE = f'{{{INSTANCE},file=~".*/axiworker.prom"}}'
YOFF = 0  # rows that follow a shorter GPU section move up by this much
panels = []


def sel(*extra):
    """Label selector of a worker series: the `instance` variable plus the labels given."""
    return "{" + ",".join((INSTANCE,) + extra) + "}"


S = sel()


def nid():
    return len(panels) + 1


def tgt(expr, legend="", ref="A", instant=False):
    t = {"datasource": DS, "expr": expr, "refId": ref, "legendFormat": legend}
    if instant:
        t.update({"instant": True, "range": False})
    return t


def row(title, y):
    panels.append({"type": "row", "title": title, "id": nid(), "collapsed": False, "gridPos": {"h": 1, "w": 24, "x": 0, "y": y - YOFF}, "panels": []})


def vmap(*pairs):
    return [{"type": "value", "options": {str(v): {"text": t, "color": c, "index": i} for i, (v, t, c) in enumerate(pairs)}}]


def nan_map(text="idle"):
    """NaN (0 / 0 when nothing happened in the window) reads as text instead of 'NaN'."""
    return {"type": "special", "options": {"match": "nan", "result": {"text": text, "color": "text", "index": 9}}}


def steps(*pairs):
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for v, c in pairs]}


def colors(*pairs):
    return [{"matcher": {"id": "byName", "options": n}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]} for n, c in pairs]


def stat(title, targets, x, y, w=4, h=4, unit="none", mappings=None, th=None, text="auto", color="background", desc="",
         decimals=None, graph="none", novalue=NOVALUE, minv=None, maxv=None):
    d = {"unit": unit, "mappings": mappings or [], "thresholds": th or steps((None, "green")), "noValue": novalue}
    if decimals is not None:
        d["decimals"] = decimals
    if minv is not None:
        d["min"] = minv
    if maxv is not None:
        d["max"] = maxv
    panels.append({"type": "stat", "title": title, "id": nid(), "datasource": DS, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y - YOFF}, "targets": targets,
                   "options": {"colorMode": color, "graphMode": graph, "textMode": text, "justifyMode": "center",
                               "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}},
                   "fieldConfig": {"defaults": d, "overrides": []}})


def ts(title, targets, x, y, w=8, h=8, unit="short", desc="", stack=False, overrides=None, minv=0, maxv=None, bars=False,
       novalue=NOVALUE, th=None, step=False, fill=10):
    custom = {"lineWidth": 2, "fillOpacity": fill, "showPoints": "never", "spanNulls": True}
    if stack:
        custom["stacking"] = {"mode": "normal", "group": "A"}
    if bars:
        custom.update({"drawStyle": "bars", "fillOpacity": 60, "lineWidth": 1})
    if step:
        custom["lineInterpolation"] = "stepAfter"
    d = {"unit": unit, "custom": custom, "noValue": novalue}
    if th:
        d["thresholds"] = th
        custom["thresholdsStyle"] = {"mode": "line+area"}
    if minv is not None:
        d["min"] = minv
    if maxv is not None:
        d["max"] = maxv
    panels.append({"type": "timeseries", "title": title, "id": nid(), "datasource": DS, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y - YOFF}, "targets": targets,
                   "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                               "tooltip": {"mode": "multi", "sort": "desc"}},
                   "fieldConfig": {"defaults": d, "overrides": overrides or []}})


def heatmap(title, targets, x, y, w=12, h=9, desc=""):
    panels.append({"type": "heatmap", "title": title, "id": nid(), "datasource": DS, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y - YOFF}, "targets": targets,
                   "options": {"calculate": False, "cellGap": 1, "showValue": "never", "rowsFrame": {"layout": "le"},
                               "color": {"mode": "scheme", "scheme": "Oranges", "fill": "dark-orange", "scale": "exponential",
                                         "exponent": 0.5, "steps": 64, "reverse": False},
                               "yAxis": {"axisPlacement": "left", "unit": "s", "reverse": False},
                               "tooltip": {"mode": "single", "yHistogram": False, "showColorScale": False},
                               "legend": {"show": True}, "filterValues": {"le": 1e-9}},
                   "fieldConfig": {"defaults": {"custom": {"scaleDistribution": {"type": "log", "log": 2}}, "noValue": NOVALUE}, "overrides": []}})


def bargauge(title, targets, x, y, w=12, h=9, unit="short", desc=""):
    panels.append({"type": "bargauge", "title": title, "id": nid(), "datasource": DS, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y - YOFF}, "targets": targets,
                   "options": {"orientation": "horizontal", "displayMode": "gradient", "showUnfilled": True, "valueMode": "color",
                               "namePlacement": "left", "minVizHeight": 12, "sizing": "auto",
                               "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}},
                   "fieldConfig": {"defaults": {"unit": unit, "min": 0, "decimals": 0, "noValue": NOVALUE,
                                                "color": {"mode": "fixed", "fixedColor": "#2563eb"},
                                                "thresholds": steps((None, "#2563eb"))}, "overrides": []}})


def note(title, content, x, y, w=24, h=3):
    """Text panel (markdown)."""
    panels.append({"type": "text", "title": title, "id": nid(), "gridPos": {"h": h, "w": w, "x": x, "y": y - YOFF},
                   "options": {"mode": "markdown", "content": content}})


def hq(p, extra=()):
    """Queue wait quantile over 5 minutes (all priorities together unless `extra` selects some)."""
    return f"histogram_quantile({p}, sum by (le) (rate(dispatcher_queue_wait_seconds_bucket{sel(*extra)}[5m])))"


def hist(metric, p):
    """Quantile of any dispatcher histogram over 5 minutes, all queues together."""
    return f"histogram_quantile({p}, sum by (le) (rate({metric}_bucket{S}[5m])))"


UPDOWN = vmap((1, "UP", "green"), (0, "DOWN", "red"))
OKFAIL = vmap((1, "OK", "green"), (0, "FAILED", "red"))
WAIT_SUM = f"sum(rate(dispatcher_queue_wait_seconds_sum{S}[5m]))"
WAIT_COUNT = f"sum(rate(dispatcher_queue_wait_seconds_count{S}[5m]))"
SERVICE_SUM = f"sum(rate(dispatcher_service_seconds_sum{S}[5m]))"
SERVICE_COUNT = f"sum(rate(dispatcher_service_seconds_count{S}[5m]))"
BUSY_SECS = f"sum by (queue) (rate(dispatcher_service_seconds_sum{S}[5m]))"
# busy share of the slots of a queue: service seconds per second divided by `parallel` (1 when the dispatcher does not export it)
BUSY = f"{BUSY_SECS} / on (queue) (max by (queue) (dispatcher_queue_parallel{S}) or (0 * {BUSY_SECS} + 1))"
DECODE_RATE = f"sum(rate(axiworker_llamacpp_tokens_predicted_total{S}[%s]))"
DECODE_SECS = f"sum(rate(axiworker_llamacpp_tokens_predicted_seconds_total{S}[%s]))"
PROMPT_RATE = f"sum(rate(axiworker_llamacpp_prompt_tokens_total{S}[%s]))"
PROMPT_SECS = f"sum(rate(axiworker_llamacpp_prompt_seconds_total{S}[%s]))"
CACHED_RATE = f"sum(rate(axiworker_llamacpp_prompt_tokens_cached_total{S}[%s]))"
# per-request speeds come from the `timings` object of llama.cpp; other engines send none, the dispatcher then counts only tokens (from `usage`)
NOTE_TIMINGS = (" The speeds come from the `timings` object that llama.cpp adds to its answers: other engines send none, so this stays empty "
                "(the dispatcher then counts only tokens, from `usage`, and every request counts as 'without timings').") if ENG else ""
NOTE_RESET = ("The engine (llama.cpp) resets this gauge at every /metrics read, so it is the average since the exporter's previous read "
              "and 0 whenever nothing was decoded in between; zeros are hidden here.")

# ---------------------------------------------------------------- a. waiting in the queue
row("Waiting in the queue", 0)
stat("Waiting now", [tgt(f"sum(dispatcher_queue_length{S})")], 0, 1, graph="area",
     th=steps((None, "green"), (1, "yellow"), (10, "orange"), (20, "red")), decimals=0,
     desc="Requests waiting in the queue right now, all priority classes together. 0 is the goal; the model takes one request per slot (one slot by default). "
          "Alert AxiworkerQueueLong above 20 for 5 minutes.")
stat("Oldest waiter now", [tgt(f"max(dispatcher_queue_oldest_wait_seconds{S})")], 4, 1, unit="s", graph="area",
     th=steps((None, "green"), (60, "orange"), (240, "red")),
     desc="How long the request that has waited longest has been waiting. A class 1 request (an interactive session) is dropped and answered "
          "HTTP 504 after 300 s, so red (240 s) means drops are close.")
stat("Queue wait p50 (5 min)", [tgt(hq(0.5))], 8, 1, unit="s", mappings=[nan_map("no requests")],
     th=steps((None, "green"), (15, "orange"), (30, "red")),
     desc="Half of the requests that started in the last 5 minutes waited less than this. 'no requests': none started in the window. "
          "Time from arrival to getting the slot, from the histogram dispatcher_queue_wait_seconds.")
stat("Queue wait p95 (5 min)", [tgt(hq(0.95))], 12, 1, unit="s", mappings=[nan_map("no requests")],
     th=steps((None, "green"), (30, "orange"), (60, "red")),
     desc="19 requests in 20 waited less than this (last 5 minutes). This is the number to watch: alert AxiworkerQueueWaitHigh fires "
          "above 60 s for 10 minutes. Bucket interpolation, so it is exact only to the bucket width.")
stat("Queue wait p99 (5 min)", [tgt(hq(0.99))], 16, 1, unit="s", mappings=[nan_map("no requests")],
     th=steps((None, "green"), (120, "orange"), (300, "red")),
     desc="The unluckiest 1 request in 100 waited more than this (last 5 minutes). Approaches 300 s (the class 1 deadline) when sessions start to be dropped.")
stat("Average wait (5 min)", [tgt(f"{WAIT_SUM} / {WAIT_COUNT}")], 20, 1, unit="s", mappings=[nan_map("no requests")],
     th=steps((None, "green"), (15, "orange"), (30, "red")),
     desc="Mean wait of the requests that started in the last 5 minutes (sum / count of the histogram). A few very long waits pull it up, so compare with p50 and p95.")
ts("Wait time over time", [tgt(hq(0.5), "p50", "A"), tgt(hq(0.95), "p95", "B"), tgt(hq(0.99), "p99", "C"),
                           tgt(f"max(dispatcher_queue_oldest_wait_seconds{S})", "oldest waiter now", "D")], 0, 5, w=12, h=9, unit="s",
   overrides=colors(("p50", "green"), ("p95", "orange"), ("p99", "red"), ("oldest waiter now", "purple")),
   desc="Wait before the model took the request: percentiles over a 5 minute window, plus the age of the oldest request still waiting "
        "(that one is live, the percentiles only count requests that already started). Lines near 300 s mean class 1 drops.")
ts("Queue length by priority", [tgt(f"sum by (priority) (dispatcher_queue_length{S})", "class {{priority}}")], 12, 5, w=12, h=9, stack=True,
   desc="Requests waiting, by priority class: 1 = interactive agent sessions, 2 = automated jobs, 3 = batch (only when 1 and 2 are empty). Stacked, so the top is the total.")
heatmap("Queue wait distribution", [{**tgt(f"sum by (le) (rate(dispatcher_queue_wait_seconds_bucket{S}[$__rate_interval]))", "{{le}}"), "format": "heatmap"}],
        0, 14, desc="Each column is a moment, each row a wait time (log scale, seconds), the colour is how many requests per second waited that long. "
                    "A dark band that moves up means waits are growing; a band at the bottom means the queue is empty.")
ts("Wait vs service", [tgt(f"{WAIT_SUM} / {WAIT_COUNT}", "average wait in the queue", "A"),
                       tgt(f"{SERVICE_SUM} / {SERVICE_COUNT}", "average service at the model", "B")], 12, 14, w=12, h=9, unit="s",
   desc="Average time a request waits (queue) against the average time the model works on it (service), 5 minute window. "
        "Wait much larger than service means the model is the bottleneck: each request in front of you costs one service time.")

# ---------------------------------------------------------------- b. load
row("Load", 23)
stat("Model busy (5 min)", [tgt(f"max({BUSY})")], 0, 24, w=6, unit="percentunit", graph="area",
     th=steps((None, "green"), (0.8, "orange"), (0.9, "red")), minv=0, maxv=1, decimals=0,
     desc="Share of its slots the model keeps busy: the rate of dispatcher_service_seconds_sum divided by the number of slots "
          "(dispatcher_queue_parallel, 1 with one slot); the busiest queue. Above 80% the queue grows, because requests "
          "arrive in bursts; at 100% it never drains. Alert AxiworkerModelSaturated above 90% for 15 minutes.")
stat("Requests in the system now", [tgt(f"sum(dispatcher_in_flight{S}) + sum(dispatcher_queue_length{S})")], 6, 24, w=6, graph="area", decimals=0,
     desc="Requests the dispatcher holds right now: the ones at the model (in flight, at most one per slot) plus the ones waiting.")
stat("Active sessions (15 min)",
     [tgt(f'count(sum by (client) (increase(dispatcher_client_requests_total{sel('outcome="served"', 'client!="other"')}[15m])) > 0) '
          f"or (0 * count(dispatcher_client_requests_total{S}))")], 12, 24, w=6, color="none", decimals=0,
     desc="Agent sessions (clients) that got at least one answer in the last 15 minutes. The first answer of a brand-new session only shows "
          "from its second one (a counter has to start before it can grow). Clients over the 200 limit share the name 'other' and are not counted.")
stat("Served per minute (5 min)", [tgt(f"sum(rate(dispatcher_requests_served_total{S}[5m])) * 60")], 18, 24, w=6, unit="suffix:req/min", color="none",
     graph="area", decimals=1, desc="Requests answered by the model per minute, last 5 minutes. A drop while the queue is long means the model is slow or stuck.")
ts("Model busy over time", [tgt(BUSY, "{{queue}}")], 0, 28, unit="percentunit", maxv=1,
   th=steps((None, "green"), (0.8, "orange"), (0.9, "red")),
   desc="Share of its slots the model keeps busy (service seconds per second divided by the number of slots), 5 minute window. Orange from 80%: the queue starts to grow; red from 90%: the alert AxiworkerModelSaturated is close.")
ts("Requests in the system", [tgt(f"sum(dispatcher_in_flight{S})", "in flight (at the model)", "A"),
                              tgt(f"sum(dispatcher_queue_length{S})", "waiting in the queue", "B")], 8, 28, stack=True,
   desc="Requests the dispatcher holds: at most one per slot at the model (in flight), the rest waiting. The top of the stack is how many sessions are blocked on the model.")
ts("Served per minute", [tgt(f"sum by (priority) (rate(dispatcher_requests_served_total{S}[5m])) * 60", "class {{priority}}")], 16, 28, stack=True,
   unit="suffix:req/min", desc="Requests answered by the model per minute (5 minute rate), by priority class. This is the throughput; compare it with how many sessions are active.")
ts("Top 10 sessions, requests per minute",
   [tgt(f'topk(10, sum by (client) (rate(dispatcher_client_requests_total{sel('outcome="served"', 'client!="other"')}[5m])) * 60 > 0)', "{{client}}")],
   0, 36, w=12, h=9, unit="suffix:req/min",
   desc="The 10 sessions with the most answered requests per minute at each moment (5 minute rate). One line is one agent session. "
        "The set changes over time, so more than 10 names can appear in the legend.")
bargauge("Requests per session, selected time range",
         [tgt(f'sort_desc(topk(20, sum by (client) (increase(dispatcher_client_requests_total{sel('outcome="served"', 'client!="other"')}[$__range])) > 0))',
              "{{client}}", instant=True)], 12, 36, w=12, h=9,
         desc="Answered requests of each session over the time range picked at the top right (the 20 busiest). Shows who uses the model most; "
              "sessions beyond the 200 limit share 'other' and are left out.")

# ---------------------------------------------------------------- c. problems
row("Problems", 45)
ts("Dropped by reason", [tgt(f"sum by (reason) (increase(dispatcher_requests_dropped_total{S}[$__rate_interval]))", "{{reason}}")], 0, 46, bars=True, stack=True,
   desc="Requests that left without an answer. In the queue: deadline (waited too long, HTTP 504), disconnected (the client hung up), cancelled. "
        "At the model: deadline_running, aborted, cancelled_running. shutdown: the service stopped. Any deadline is a bad sign.")
ts("Rejected by reason", [tgt(f"sum by (reason) (increase(dispatcher_requests_rejected_total{S}[$__rate_interval]))", "{{reason}}", "A"),
                          tgt(f"sum(increase(dispatcher_bad_requests_total{S}[$__rate_interval]))", "bad_request", "B")], 8, 46, bars=True, stack=True,
   desc="Requests refused at the door: queue_full and class_limit (too many waiting, HTTP 429), client_limit (one session has too many waiting), "
        "key_limit (too many connections of one key), upstream_down (the model is down, HTTP 503), bad_request (the request was malformed, HTTP 400: "
        "the dispatcher itself refused it). No alert watches this panel.")
ts("Upstream errors by kind", [tgt(f"sum by (kind) (increase(dispatcher_upstream_errors_total{S}[$__rate_interval]))", "{{kind}}")], 16, 46, bars=True, stack=True,
   desc="Failures talking to the inference engine: connect (cannot connect), timeout, bad_response, auth (key refused), http_5xx (the model itself answered 5xx), "
        "bad_request (the model answered HTTP 400 for a reason other than the context size; those are in 'Prompts that did not fit the context'). No alert watches bad_request.")
ts("Authentication failures", [tgt(f"increase(dispatcher_auth_failures_total{S}[$__rate_interval])", "401")], 0, 54, w=6, bars=True,
   desc="Requests refused with HTTP 401 (missing or wrong key). Normally 0; a steady count is a client with an old key.")
ts("Responses by HTTP code", [tgt(f"sum by (code) (increase(dispatcher_responses_total{S}[$__rate_interval]))", "{{code}}")], 6, 54, w=10, bars=True, stack=True,
   overrides=colors(("200", "green"), ("401", "yellow"), ("429", "orange"), ("503", "red"), ("504", "purple")),
   desc="Answers sent to the clients, by status code. 200 is fine. 429 queue full (orange), 503 model down or shutting down (red), "
        "504 deadline passed (purple) are the ones to look at.")
ts("Burst continued vs cut", [tgt(f"sum(increase(dispatcher_burst_continued_total{S}[$__rate_interval]))", "continued", "A"),
                              tgt(f"sum by (reason) (increase(dispatcher_burst_cut_total{S}[$__rate_interval]))", "cut: {{reason}}", "B")],
   16, 54, w=8, bars=True,
   desc="With one slot (the default), a session that holds the slot keeps it for up to 4 requests or 10 s, so its requests share the engine's prompt cache. "
        "continued: the slot stayed with the same session. cut no_followup: it sent nothing more. cut overdue: another session waited too long and took over.")

# ---------------------------------------------------------------- d. model
row("Model (inference engine)", 62)
if ENG:
    # the series every engine gets from the exporter (exporter/axiworker_exporter.py, NORMALIZED): the same names for llama.cpp, vLLM, SGLang
    ts("Tokens per second", [tgt(f"sum(rate(axiworker_engine_prompt_tokens_total{S}[5m]))", "prompt tokens/s", "A"),
                             tgt(f"sum(rate(axiworker_engine_generation_tokens_total{S}[5m]))", "generated tokens/s", "B")],
       0, 63, w=12, unit="short",
       desc="Work done by the engine, averaged over 5 minutes, from the engine's own counters: prompt tokens processed and tokens generated. "
            "Both are counted over wall time, so idle time lowers them. What 'prompt tokens' counts is the engine's own definition "
            "(llama.cpp leaves out the tokens it took from its cache; for vLLM and SGLang see their documentation).")
    ts("Requests inside the engine", [tgt(f"sum(axiworker_engine_requests_running{S})", "running", "A"),
                                      tgt(f"sum(axiworker_engine_requests_waiting{S})", "waiting in the engine", "B")], 12, 63, w=12, step=True,
       desc="running: requests the engine works on now. waiting: requests the engine holds back in its own queue (llama.cpp: deferred). "
            "The dispatcher lets no more requests through than the engine has slots, so waiting should stay near 0.")
    ts("KV cache usage", [tgt(f"max(axiworker_engine_kv_cache_usage_ratio{S})", "share in use")], 0, 71, w=10, unit="percentunit", maxv=1,
       th=steps((None, "green"), (0.8, "orange"), (0.95, "red")),
       desc="Share of the engine's KV cache in use (vLLM: kv_cache_usage_perc; SGLang: token_usage, the share of its token pool). "
            "Near 100% new requests wait or old ones are evicted. No line: the engine does not expose it (llama.cpp does not in this setup).")
    ts("End-to-end time in the engine (average)",
       [tgt(f"sum(rate(axiworker_engine_request_e2e_seconds_sum{S}[5m])) / sum(rate(axiworker_engine_request_e2e_seconds_count{S}[5m]))",
            "average, last 5 minutes")], 10, 71, w=10, unit="s",
       desc="Mean time the engine took per finished request (from its histogram: sum divided by count, 5 minute window), without the wait in the "
            "dispatcher queue. No line: no request finished in the window, or the engine has no such metric (llama.cpp has none).")
    stat("Engine metrics now", [tgt(f"min(axiworker_engine_up{S})")], 20, 71, w=4, h=8, mappings=OKFAIL,
         desc="The exporter could read the engine's metrics on its last run (the same as 'Engine metrics' in the row Health). "
              "The engine's name is the label of axiworker_engine_info.")
else:
    ts("Tokens per second", [tgt(f"{PROMPT_RATE % '5m'}", "prompt tokens processed/s", "A"), tgt(f"{DECODE_RATE % '5m'}", "generated tokens/s", "B")],
       0, 63, w=12, unit="short",
       desc="Work done by the model, averaged over 5 minutes: prompt tokens processed (prefill, not counting the ones reused from the cache) "
            "and tokens generated (decode). Both are counted over wall time, so idle time lowers them; the speed panels below are per busy second.")
    ts("Prompt-cache reuse", [tgt(f"{CACHED_RATE % '5m'} / ({CACHED_RATE % '5m'} + {PROMPT_RATE % '5m'})", "last 5 minutes", "A"),
                              tgt(f"sum(axiworker_llamacpp_prompt_tokens_cached_total{S}) / "
                                  f"(sum(axiworker_llamacpp_prompt_tokens_cached_total{S}) + sum(axiworker_llamacpp_prompt_tokens_total{S}))",
                                  "since the server started", "B")], 12, 63, w=12, unit="percentunit", maxv=1,
       desc="Share of the prompt tokens that were found in the engine's cache instead of being processed again: cached / (cached + processed). "
            "High is good: requests over the same file chunk share a prefix, which is why a session keeps the slot for a burst.")
    ts("Decode speed", [tgt(f"{DECODE_RATE % '5m'} / {DECODE_SECS % '5m'}", "last 5 minutes, per busy second", "A"),
                        tgt(f"axiworker_llamacpp_predicted_tokens_seconds{S} > 0", "engine gauge (since the last read)", "B")],
       0, 71, desc="Generation speed in tokens per second while the model is decoding. The first line is generated tokens over time spent generating "
                   "(5 minute window), the second is the engine gauge. " + NOTE_RESET + " It must stay on the GPU: on the reference setup the CPU does about 41 tok/s.")
    ts("Prefill speed", [tgt(f"{PROMPT_RATE % '5m'} / {PROMPT_SECS % '5m'}", "last 5 minutes, per busy second", "A"),
                         tgt(f"axiworker_llamacpp_prompt_tokens_seconds{S} > 0", "engine gauge (since the last read)", "B")],
       8, 71, desc="Speed at which the model reads the prompt, tokens per second (cached tokens not counted). Long prompts make a request slow before the first "
                   "token. " + NOTE_RESET)
    ts("Requests inside the engine", [tgt(f"sum(axiworker_llamacpp_requests_processing{S})", "processing", "A"),
                                     tgt(f"sum(axiworker_llamacpp_requests_deferred{S})", "deferred", "B")], 16, 71, step=True,
       desc="processing: requests the model works on now (0 to the number of slots; 0 or 1 with one slot). deferred: requests the engine holds back because all slots are busy; "
            "it should stay 0, because the dispatcher never lets more requests through than there are slots.")
    ts("Slot busy", [tgt(f"axiworker_llama_slot_processing{S}", "slot {{slot}}")], 0, 79, w=8, step=True, maxv=1, fill=40,
       desc="1 while the slot is generating or reading a prompt, 0 when idle, one line per slot (one line with the default of one slot). "
            "Time at 1 is the model busy; the panel 'Model busy' says the same from the dispatcher side.")
    ts("Longest context vs context size",
       [tgt(f"max(axiworker_llamacpp_n_tokens_max{S})", "longest sequence seen (prompt + answer)", "A"),
        tgt(f"max(axiworker_llama_slot_context_tokens{S})", "context size of a slot", "B")], 8, 79, w=8, unit="short",
       desc="The longest request the model has handled since it started (prompt plus answer tokens) against the context size of one slot. "
            "When the first line reaches the second, requests are cut or refused for length.")
    ts("Prompts that did not fit the context", [tgt(f"sum by (queue) (increase(dispatcher_context_exceeded_total{S}[$__rate_interval]))", "{{queue}}")],
       16, 79, w=8, bars=True,
       desc="Requests the model refused because the prompt does not fit the context of a slot (HTTP 400, exceed_context_size_error). The caller gets that error and no "
            "answer for the chunk. It should stay 0: raise MODEL_CONTEXT or lower AXIWORKER_CTX_CHARS (docs/runbook.md, 'Context size'). The alert AxiworkerContextTooSmall fires on it.")


# ---------------------------------------------------------------- e. GPU
GPU_H = 8 if O.gpu else 4
if ENG:
    YOFF = 8   # the engine row has two lines of panels, not three
row("GPU" if O.gpu else "Output speed", 87)
if ENG:
    # no honest decode speed here: the engines do not report the time they spent generating the way llama.cpp does. The dispatcher knows how
    # long each request was at the model (service time, prefill included) and how many tokens the engine reported for it.
    stat("Generated tokens per service second",
         [tgt(f"sum(rate(dispatcher_completion_tokens_total{S}[15m])) / sum(rate(dispatcher_service_seconds_sum{S}[15m]))")], 0, 88,
         w=4 if O.gpu else 6, h=GPU_H, unit="suffix:tok/s", graph="area", decimals=0, color="none", mappings=[nan_map("idle")],
         desc="Tokens generated per second the requests spent at the model, last 15 minutes, from the dispatcher's counters. The service time "
              "includes reading the prompt, so this is lower than the engine's pure decode speed, and it counts only what the engine reports in "
              "`usage` (a streamed answer needs stream_options.include_usage). No threshold and no alert: there is no engine-independent "
              "decode speed (the alert AxiworkerSlowDecode is llama.cpp only). 'idle': nothing was generated in 15 minutes.")
else:
    stat("Worker decode speed",
       [tgt(f"{DECODE_RATE % '15m'} / {DECODE_SECS % '15m'}")], 0, 88, w=4 if O.gpu else 6, h=GPU_H, unit="suffix:tok/s", graph="area", decimals=0,
       th=steps((None, "red"), (80, "orange"), (120, "green")), mappings=[nan_map("idle")],
       desc="Must stay on the GPU: a CPU decodes about 41 tok/s on the reference setup. Generated tokens over time spent generating, last 15 minutes. "
            "Red below 80, orange below 120, green from 120 (the GPU is expected at 150+). 'idle': nothing was decoded in 15 minutes. "
            "Alert AxiworkerSlowDecode below 80 for 15 minutes.")
if O.gpu:
    ts("GPU memory", [tgt("max(DCGM_FI_DEV_FB_USED) * 1048576", "in use", "A"),
                      tgt("max(DCGM_FI_DEV_FB_USED + DCGM_FI_DEV_FB_FREE) * 1048576", "card total", "B")], 4, 88, w=5, h=8, unit="bytes",
       desc="Memory of the whole card (NVIDIA DCGM exporter), for scale. It holds everything on the card: the Axiworker (about 2.5 to 3 GB "
            "expected for the reference model) and any other GPU user. Not filtered by the instance variable.")
    ts("GPU utilisation", [tgt("max(DCGM_FI_DEV_GPU_UTIL)", "util")], 9, 88, w=5, h=8, unit="percent", maxv=100,
       desc="How busy the whole card is (share of the time a kernel runs), not only the worker. Compare with 'Model busy'.")
    ts("GPU power", [tgt("max(DCGM_FI_DEV_POWER_USAGE)", "power")], 14, 88, w=5, h=8, unit="watt",
       desc="Power drawn by the whole card. A decoding worker shows as a rise above the idle level.")
    ts("GPU temperature", [tgt("max(DCGM_FI_DEV_GPU_TEMP)", "temperature")], 19, 88, w=5, h=8, unit="celsius", minv=None,
       desc="Temperature of the whole card. Sustained values near the card's limit make it slow down.")
YOFF = (16 if ENG else 8) - GPU_H   # (the engine form has no third line of panels in the engine row)

# ---------------------------------------------------------------- f. health
row("Health", 96)
stat("Dispatcher", [tgt(f'axiworker_scrape_success{sel('target="dispatcher"')}')], 0, 97, mappings=OKFAIL,
     desc="The exporter could read /metrics of the dispatcher on its last run. FAILED: the dispatcher is stopped or does not answer (journalctl -u dispatcher).")
stat("Model server", [tgt(f"min(dispatcher_upstream_up{S})")], 4, 97, mappings=UPDOWN,
     desc="The dispatcher's own health check of the inference engine (dispatcher_upstream_up). DOWN: new requests get HTTP 503 at once instead of waiting. Alert AxiworkerDown after 2 minutes.")
if ENG:
    stat("Engine metrics", [tgt(f"min(axiworker_engine_up{S})")], 8, 97, mappings=OKFAIL,
         desc="The exporter could read the metrics of the engine (vLLM, SGLang, or the probe of a generic engine) on its last run. FAILED: the engine is stopped, "
              "does not answer, has no metrics endpoint switched on (SGLang needs --enable-metrics) or the key is refused (journalctl -u axiworker-metrics). "
              "Alert AxiworkerDown.")
else:
    stat("Engine metrics", [tgt(f'axiworker_scrape_success{sel('target="llama"')}')], 8, 97, mappings=OKFAIL,
         desc="The exporter could read /metrics and /slots of the engine (llama.cpp format) on its last run. FAILED: the model service is stopped (journalctl -u axiworker-llm).")
stat("Exporter freshness", [tgt(f"time() - node_textfile_mtime_seconds{TEXTFILE}")], 12, 97, unit="s",
     th=steps((None, "green"), (60, "orange"), (120, "red")),
     desc="Age of axiworker.prom, the file the exporter rewrites on every run. Red above 120 s: the exporter stopped and every other panel here is stale. "
          "Alert AxiworkerMetricsStale.")
stat("Text file read errors", [tgt(f"max(node_textfile_scrape_error{sel()})")], 16, 97,
     mappings=vmap((0, "none", "green"), (1, "ERROR", "red")),
     desc="node_exporter could not parse one of its textfiles (any file in the folder, not only axiworker.prom). ERROR: the file is half written or malformed.")
if O.gpu:
    stat("GPU memory in use", [tgt("max(DCGM_FI_DEV_FB_USED) * 1048576")], 20, 97, unit="bytes", color="none",
         desc="DCGM FB used is the whole card and includes the worker: about 2.5 to 3 GB of it is expected to be the reference model (llama.cpp with a 1-bit model "
              "and its cache). A value far below that while the model is UP means it runs on the CPU. Not filtered by the instance variable.")
ts("Exporter scrape time, by target", [tgt(f"axiworker_scrape_duration_seconds{S}", "{{target}}")], 0, 101, w=12, unit="s",
   desc="How long the exporter took to read each target on its last run. Seconds here mean the model or dispatcher answers slowly (a busy engine still answers /metrics).")
ts("Exporter freshness over time", [tgt(f"time() - node_textfile_mtime_seconds{TEXTFILE}", "age of axiworker.prom", "A"),
                                    tgt(f"time() - axiworker_exporter_run_timestamp_seconds{S}", "age of the last exporter run", "B")], 12, 101, w=12, unit="s",
   desc="Seconds since the exporter last wrote its file (and since the run it reports). A sawtooth below the exporter interval is healthy; a line that only climbs means it stopped.")

# ---------------------------------------------------------------- g. speed per request (dispatcher counters and histograms)
row("Speed per request (from the dispatcher)", 109)
SPEED_NOTE = ("One observation per request that reported timings (the engine's own measurement of that request), histogram over 5 minutes, "
              "interpolated inside the buckets, so exact only to the bucket width. The speed panels in the row 'Model (inference engine)' divide total tokens by total busy time "
              "(big requests weigh more); these show how the speed of single requests is spread. ")
ts("Prefill speed per request, p50 / p95", [tgt(hist("dispatcher_prefill_tokens_per_second", 0.5), "p50", "A"),
                                            tgt(hist("dispatcher_prefill_tokens_per_second", 0.95), "p95", "B")], 0, 110, unit="suffix:tok/s", minv=0,
   overrides=colors(("p50", "green"), ("p95", "#2563eb")),
   desc="How fast the model read the prompt of a request, tokens per second (tokens taken from the cache not counted). " + SPEED_NOTE +
        "p50: the typical request; p95: 19 requests in 20 were slower. About 4,700 to 5,100 tok/s was normal on the reference GPU (a recent NVIDIA card). No line: no request in the window." + NOTE_TIMINGS)
ts("Decode speed per request, p50 / p95", [tgt(hist("dispatcher_decode_tokens_per_second", 0.5), "p50", "A"),
                                           tgt(hist("dispatcher_decode_tokens_per_second", 0.95), "p95", "B")], 8, 110, unit="suffix:tok/s", minv=0,
   overrides=colors(("p50", "green"), ("p95", "#2563eb")),
   desc="How fast the model generated the answer of a request, tokens per second. " + SPEED_NOTE +
        "300+ was normal on the reference GPU, about 41 on its CPU; the alert AxiworkerSlowDecode fires when it stays under 80." + NOTE_TIMINGS)
ts("Tokens per second, in and out",
   [tgt(f"sum(rate(dispatcher_prompt_tokens_total{S}[5m]))", "prompt tokens processed", "A"),
    tgt(f"sum(rate(dispatcher_prompt_cached_tokens_total{S}[5m]))", "prompt tokens from the cache", "B"),
    tgt(f"sum(rate(dispatcher_completion_tokens_total{S}[5m]))", "tokens generated", "C")], 16, 110, unit="short", minv=0,
   desc="Tokens per second of wall time, averaged over 5 minutes, summed over the requests the dispatcher saw: in = prompt tokens the model had to read, "
        "in (cache) = prompt tokens it already had, out = tokens generated. Idle time lowers all three; the speed panels next to it are per request.")
ts("End to end time, p50 / p95 / p99", [tgt(hist("dispatcher_request_total_seconds", 0.5), "p50", "A"), tgt(hist("dispatcher_request_total_seconds", 0.95), "p95", "B"),
                                        tgt(hist("dispatcher_request_total_seconds", 0.99), "p99", "C")], 0, 118, unit="s", minv=0,
   overrides=colors(("p50", "green"), ("p95", "orange"), ("p99", "red")),
   desc="Wait in the queue plus time at the model: what the caller saw from sending the request to the last byte (histogram dispatcher_request_total_seconds, "
        "5 minute window, bucket interpolation). Compare with 'Wait time over time' above: the gap between the two is the delivery time.")
ts("Cache hit ratio (per-request counters)",
   [tgt(f"sum(rate(dispatcher_prompt_cached_tokens_total{S}[5m])) / (sum(rate(dispatcher_prompt_cached_tokens_total{S}[5m])) "
        f"+ sum(rate(dispatcher_prompt_tokens_total{S}[5m])))", "cached / (cached + processed)", "A")], 8, 118, unit="percentunit", minv=0, maxv=1,
   desc="Share of the prompt tokens that came from the engine's cache instead of being read again, from the per-request counters of the dispatcher, last 5 minutes. "
        "Same idea as 'Prompt-cache reuse' in the row 'Model', but counted request by request. High is good: a session that keeps the slot for a burst reuses its prefix.")
ts("Requests without timings", [tgt(f"sum(increase(dispatcher_timings_missing_total{S}[$__rate_interval]))", "no timings")], 16, 118, bars=True,
   desc="Requests for which the engine returned no timings (for example a cut stream or an error), so no speed could be measured and they are missing from the "
        "speed histograms; their tokens may be missing from the counters too. Normally 0." + NOTE_TIMINGS)
note("Exact values per request",
     "The exact **wait, delivery time and speed of every single request**, per session, are on the dashboard "
     + ("**Axiworker: every request** (import it from the same package; the dispatcher writes one row per request to PostgreSQL). "
        if O.library else "[Axiworker: every request](/d/axiworker-requests) (the dispatcher writes one row per request to PostgreSQL). ")
     + "The panels in this row come from the dispatcher's own counters and histograms, one observation per request: they show how the speed is spread "
     "and how it moves, but not which session or which request.", 0, 126)

INSTANCES = "label_values(axiworker_scrape_success, instance)"
templating = [{"type": "query", "name": "instance", "label": "Instance", "datasource": DS,
               "description": "The node_exporter instance that carries the worker's metrics (the textfile of the exporter). All = every instance.",
               "query": {"query": INSTANCES, "refId": "instance"}, "definition": INSTANCES, "refresh": 2, "multi": True, "includeAll": True,
               "allValue": ".*", "sort": 1, "hide": 0, "regex": "", "skipUrlSync": False,
               "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "options": []}]

d = {"uid": "axiworker-engine" if ENG else "axiworker", "title": "Axiworker (other engines)" if ENG else "Axiworker",
     "tags": ["Axiumine", "axiworker", "llm"], "editable": False,
     "description": ("The local LLM worker on an inference engine other than llama.cpp (vLLM, SGLang, or any OpenAI-compatible server) behind the dispatcher queue: "
                     "how long sessions wait, load, problems, engine, GPU, health. Reads the engine-independent series axiworker_engine_* of the Axiworker exporter "
                     "(ENGINE_KIND) and the dispatcher metrics in Prometheus; for llama.cpp use the dashboard Axiworker."
                     if ENG else
                     "The local LLM worker (small quantised model on any inference engine that exposes llama.cpp-style metrics; the reference setup is llama.cpp) behind the dispatcher queue: how long sessions wait, load, problems, "
                     "model speed, GPU, health. Needs the Axiworker exporter and dispatcher metrics in Prometheus."),
     "timezone": "browser", "refresh": "15s", "time": {"from": "now-6h", "to": "now"}, "graphTooltip": 1, "schemaVersion": 41, "version": 1,
     "links": [{"title": "Axiworker: every request", "type": "link", "url": "/d/axiworker-requests", "keepTime": True}],
     "templating": {"list": templating}, "annotations": {"list": []}, "panels": panels}
dashlib.finish(d, O, panels, "Prometheus")
