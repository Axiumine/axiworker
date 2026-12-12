"""Prometheus text exposition (version 0.0.4) for the dispatcher: counters, histograms, and gauges read at scrape time."""

from __future__ import annotations

WAIT_BUCKETS = (0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800)
SERVICE_BUCKETS = (0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600)
TOTAL_BUCKETS = WAIT_BUCKETS                                      # wait + service: what the caller saw
PREFILL_TPS_BUCKETS = (50, 100, 250, 500, 1000, 2000, 3000, 4000, 5000, 6000, 8000, 12000, 20000)
DECODE_TPS_BUCKETS = (5, 10, 20, 40, 80, 120, 160, 200, 250, 300, 350, 400, 500, 750, 1000)
MAX_CLIENT_LABELS = 200

FAMILIES = {
    "dispatcher_requests_served_total": ("counter", "Requests answered from the upstream model, by queue and priority class."),
    "dispatcher_requests_dropped_total": ("counter", "Requests dropped before or during service, by queue and reason: deadline, disconnected, cancelled (queued); deadline_running, aborted, cancelled_running (running); shutdown."),
    "dispatcher_requests_rejected_total": ("counter", "Requests refused at admission, by reason: queue_full, class_limit, client_limit, key_limit (HTTP 429), upstream_down (503)."),
    "dispatcher_upstream_errors_total": ("counter", "Upstream failures seen while serving a request (connect, timeout, bad_response, http_5xx, auth, bad_request: the model answered HTTP 400 for a reason other than the context size)."),
    "dispatcher_context_exceeded_total": ("counter", "Requests the model refused because the prompt does not fit the context of a slot (HTTP 400, llama.cpp exceed_context_size_error), by queue."),
    "dispatcher_bad_requests_total": ("counter", "Requests the dispatcher itself refused as malformed (HTTP 400: request line, headers, body, X-Priority, X-Deadline-S, X-Request-Id)."),
    "dispatcher_responses_total": ("counter", "HTTP responses sent, by status code."),
    "dispatcher_auth_failures_total": ("counter", "Requests refused with HTTP 401."),
    "dispatcher_burst_continued_total": ("counter", "Requests dispatched as the continuation of a client's burst."),
    "dispatcher_burst_cut_total": ("counter", "Bursts that ended, by reason."),
    "dispatcher_client_requests_total": ("counter", "Requests per client and outcome (served, dropped, rejected, error)."),
    "dispatcher_cancel_requests_total": ("counter", "DELETE /v1/requests/<id> calls, by result (accepted, not_found)."),
    "dispatcher_audit_events_logged_total": ("counter", "Audit rows committed to PostgreSQL (replays from the spool included)."),
    "dispatcher_audit_events_spooled_total": ("counter", "Audit rows written to the local spool because the database was unavailable."),
    "dispatcher_audit_events_dropped_total": ("counter", "Audit rows lost: buffer_full (in-memory buffer), spool_full or spool_error (local spool)."),
    "dispatcher_audit_events_rate_limited_total": ("counter", "Audit rows not written because the callers of one key file produced more than audit.key_rate_per_min of them in a minute."),
    "dispatcher_max_tokens_clamped_total": ("counter", "Requests whose max_tokens (or max_completion_tokens, n_predict) was above the queue's limit and was lowered to it."),
    "dispatcher_n_clamped_total": ("counter", "Requests that asked for n other than 1 answers; n was set to 1."),
    "dispatcher_key_connection_limit_total": ("counter", "POST requests refused (429) because their key file already had limits.max_connections_per_key requests in flight."),
    "dispatcher_connections_evicted_total": ("counter", "Idle connections closed to make room, by reason (idle_limit, connection_limit)."),
    "dispatcher_audit_events_rejected_total": ("counter", "Audit rows the database refused for good (constraint or data error; for request-log rows also a missing table or privilege)."),
    "dispatcher_request_log_rate_limited_total": ("counter", "Request-log rows not written because the callers of one key file produced more than audit.request_log_rate_per_min of them in a minute."),
    "dispatcher_prompt_tokens_total": ("counter", "Prompt tokens the model processed for finished requests (llama-server timings.prompt_n, cached tokens not included; usage as fallback), by queue."),
    "dispatcher_prompt_cached_tokens_total": ("counter", "Prompt tokens served from the model's prompt cache (timings.cache_n), by queue."),
    "dispatcher_completion_tokens_total": ("counter", "Tokens the model generated for finished requests (timings.predicted_n; usage as fallback), by queue."),
    "dispatcher_timings_missing_total": ("counter", "Answers (HTTP 200, complete) without a usable llama-server `timings` object: tokens come from `usage` if present, the speeds are unknown, by queue."),
    "dispatcher_audit_events_spooled": ("gauge", "Audit rows waiting in the local spool for the database."),
    "dispatcher_audit_buffer_length": ("gauge", "Audit rows in the in-memory buffer."),
    "dispatcher_audit_db_up": ("gauge", "1 when the last write or probe of the audit database succeeded."),
    "dispatcher_queue_wait_seconds": ("histogram", "Time from arrival to being given the slot, by queue and priority class."),
    "dispatcher_service_seconds": ("histogram", "Time a request held the slot (upstream processing), by queue."),
    "dispatcher_request_total_seconds": ("histogram", "Queue wait plus time at the model (what the caller saw) of requests that were given the slot, by queue."),
    "dispatcher_prefill_tokens_per_second": ("histogram", "Prompt processing speed of finished requests (llama-server timings.prompt_per_second), by queue."),
    "dispatcher_decode_tokens_per_second": ("histogram", "Generation speed of finished requests (llama-server timings.predicted_per_second), by queue."),
    "dispatcher_queue_length": ("gauge", "Requests waiting, by queue and priority class."),
    "dispatcher_queue_oldest_wait_seconds": ("gauge", "Age of the oldest waiting request, by queue and priority class."),
    "dispatcher_in_flight": ("gauge", "Requests being processed by the upstream (0 to `parallel` per queue)."),
    "dispatcher_queue_parallel": ("gauge", "Configured number of requests in flight at once to the model of the queue (queues.<name>.parallel, = llama-server -np)."),
    "dispatcher_service_estimate_seconds": ("gauge", "Moving average of the upstream service time."),
    "dispatcher_upstream_up": ("gauge", "1 when the upstream answered its last health poll."),
    "dispatcher_connections": ("gauge", "Open client connections."),
    "dispatcher_start_time_seconds": ("gauge", "Unix time the dispatcher started."),
}


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def fmt_labels(labels):
    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in labels) + "}" if labels else ""


def fmt_num(x):
    if isinstance(x, float):
        if x == int(x) and abs(x) < 1e15:
            return str(int(x))
        return repr(round(x, 6))
    return str(x)


class Metrics:
    def __init__(self):
        self.counters = {}      # (name, labels) -> value
        self.hists = {}         # (name, labels) -> [bucket_edges, counts, sum, count]
        self.clients = set()

    def client_label(self, client):
        """Client ids come from the callers: past MAX_CLIENT_LABELS distinct ones they share the label "other"."""
        if client in self.clients:
            return client
        if len(self.clients) < MAX_CLIENT_LABELS:
            self.clients.add(client)
            return client
        return "other"

    def touch(self, name, **labels):
        self.counters.setdefault((name, tuple(labels.items())), 0)

    def inc(self, name, n=1, **labels):
        k = (name, tuple(labels.items()))
        self.counters[k] = self.counters.get(k, 0) + n

    def observe(self, name, value, buckets, **labels):
        k = (name, tuple(labels.items()))
        h = self.hists.get(k)
        if h is None:
            h = self.hists[k] = [buckets, [0] * len(buckets), 0.0, 0]
        for i, edge in enumerate(buckets):
            if value <= edge:
                h[1][i] += 1
        h[2] += value
        h[3] += 1

    def value(self, name, **labels):
        return self.counters.get((name, tuple(labels.items())), 0)

    def render(self, gauges):
        """gauges: {name: [(labels_tuple, value), ...]} read from live state by the caller."""
        out = []
        by_name = {}
        for (name, labels), v in self.counters.items():
            by_name.setdefault(name, []).append((labels, v))
        hist_by_name = {}
        for (name, labels), h in self.hists.items():
            hist_by_name.setdefault(name, []).append((labels, h))
        for name, (typ, help_) in FAMILIES.items():
            if typ == "gauge":
                series = gauges.get(name, [])
            elif typ == "counter":
                series = sorted(by_name.get(name, []))
            else:
                series = sorted(hist_by_name.get(name, []), key=lambda x: x[0])
            if not series:
                continue
            out.append(f"# HELP {name} {help_}")
            out.append(f"# TYPE {name} {typ}")
            if typ == "histogram":
                for labels, (edges, counts, total, n) in series:
                    for edge, c in zip(edges, counts):
                        out.append(f"{name}_bucket{fmt_labels(labels + (('le', fmt_num(float(edge))),))} {c}")
                    out.append(f"{name}_bucket{fmt_labels(labels + (('le', '+Inf'),))} {n}")
                    out.append(f"{name}_sum{fmt_labels(labels)} {fmt_num(total)}")
                    out.append(f"{name}_count{fmt_labels(labels)} {n}")
            else:
                for labels, v in series:
                    out.append(f"{name}{fmt_labels(labels)} {fmt_num(v)}")
        return "\n".join(out) + "\n"
