"""Synthetic series for the clean-room test of the library dashboards (not real measurements, no real hosts).

Every series is a pure function of the time `t` (seconds since the epoch), so the same functions serve two jobs: the history that
is written into a throwaway Prometheus (OpenMetrics file for `promtool tsdb create-blocks-from`) and the live values that a tiny HTTP
server answers on every scrape. Counters are integrals of a rate that swings between 50% and 150% of its mean, histograms are built
from per-bucket counters, so every series is monotonic and rate(), increase() and histogram_quantile() behave as on a real worker.
The label sets follow dispatcher/metrics.py and exporter/axiworker_exporter.py; hosts are example.com names.
"""
import math

T0 = 1_700_000_000.0  # counters start here; any fixed epoch
INSTANCE = "worker.example.com:9100"
JOB = "node_exporter"
DCGM = {"job": "dcgm", "instance": "worker.example.com:9400"}
TEXTFILE = "/var/lib/node_exporter/textfile/axiworker.prom"
CLIENTS = [f"agent-session-{i:02d}" for i in range(1, 13)]
WAIT_LE = (0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800)
PREFILL_LE = (50, 100, 250, 500, 1000, 2000, 3000, 4000, 5000, 6000, 8000, 12000, 20000)
DECODE_LE = (5, 10, 20, 40, 80, 120, 160, 200, 250, 300, 350, 400, 500, 750, 1000)
TAU = 2 * math.pi


def integ(t, rate, amp=0.5, period=3600.0, phase=0.0):
    """Integral from T0 to t of rate * (1 + amp * sin(2 pi s / period + phase)): a monotonic counter."""
    w = TAU / period
    return rate * ((t - T0) - amp / w * (math.cos(w * t + phase) - math.cos(w * T0 + phase)))


def wave(t, lo, hi, period, phase=0.0):
    return lo + (hi - lo) * (0.5 + 0.5 * math.sin(TAU * t / period + phase))


def fmt_le(v):
    return "+Inf" if v == math.inf else ("%g" % v)


def histogram(name, base, t, labels, les, shares, amp=0.6, period=2400.0):
    """Bucket, sum and count series from per-bucket counters. `shares` has len(les) + 1 entries (the last one is above the last le)."""
    assert len(shares) == len(les) + 1, name
    out, running, total_sum = [], 0.0, 0.0
    uppers = list(les) + [math.inf]
    lows = [0.0] + list(les)
    for i, (share, up) in enumerate(zip(shares, uppers)):
        c = integ(t, base * share, amp, period, phase=i * 0.9)
        running += c
        mid = (lows[i] + (lows[i] * 1.5 if up == math.inf else up)) / 2
        total_sum += c * mid
        out.append((f"{name}_bucket", {**labels, "le": fmt_le(up)}, running))
    out.append((f"{name}_sum", dict(labels), total_sum))
    out.append((f"{name}_count", dict(labels), running))
    return out


def samples(t):
    """All series at time t: a list of (metric name, labels, value). The labels job and instance are part of the output."""
    ne = {"job": JOB, "instance": INSTANCE}
    s = []

    def add(name, value, **labels):
        s.append((name, {**ne, **labels}, float(value)))

    q = {"queue": "LIGHT"}
    busy = wave(t, 0.55, 0.97, 5400)
    arrivals = 0.40  # requests per second at the mean
    # ---- dispatcher gauges
    ql = {1: max(0.0, wave(t, -3, 16, 1800) + 5 * math.sin(TAU * t / 420)), 2: max(0.0, wave(t, -2, 4, 2600, 1.0)), 3: 0.0}
    for p, v in ql.items():
        add("dispatcher_queue_length", round(v), **q, priority=str(p))
        add("dispatcher_queue_oldest_wait_seconds", round(v) * 2.6 if v >= 1 else 0, **q, priority=str(p))
    add("dispatcher_in_flight", 1 if busy > 0.6 or ql[1] >= 1 else 0, **q)
    add("dispatcher_service_estimate_seconds", wave(t, 0.8, 1.3, 3000), **q)
    add("dispatcher_upstream_up", 1, **q)
    add("dispatcher_queue_parallel", 1, **q)
    add("dispatcher_connections", round(wave(t, 8, 22, 1500)))
    # ---- dispatcher counters
    for p, share in ((1, 0.93), (2, 0.07), (3, 0.0)):
        add("dispatcher_requests_served_total", integ(t, arrivals * share), **q, priority=str(p))
    for reason, r in (("deadline", 0.00002), ("disconnected", 0.0004), ("cancelled", 0.0001), ("aborted", 0.00003),
                      ("deadline_running", 0.0), ("cancelled_running", 0.00004), ("shutdown", 0.0)):
        add("dispatcher_requests_dropped_total", integ(t, r, 0.9, 5000), **q, reason=reason)
    for reason, r in (("queue_full", 0.00001), ("class_limit", 0.00005), ("client_limit", 0.0002), ("key_limit", 0.0), ("upstream_down", 0.00001)):
        add("dispatcher_requests_rejected_total", integ(t, r, 0.9, 4300), **q, reason=reason)
    for kind, r in (("connect", 0.00001), ("timeout", 0.00003), ("bad_response", 0.00001), ("auth", 0.0), ("http_5xx", 0.00002), ("bad_request", 0.00001)):
        add("dispatcher_upstream_errors_total", integ(t, r, 0.9, 3900), **q, kind=kind)
    add("dispatcher_context_exceeded_total", integ(t, 0.00001, 0.9, 3700), **q)
    for code, r in (("200", arrivals * 0.99), ("429", 0.0003), ("503", 0.00004), ("504", 0.00003), ("401", 0.00002)):
        add("dispatcher_responses_total", integ(t, r), code=code)
    add("dispatcher_auth_failures_total", integ(t, 0.00002))
    add("dispatcher_bad_requests_total", integ(t, 0.00001))
    add("dispatcher_burst_continued_total", integ(t, 0.12), **q)
    add("dispatcher_burst_cut_total", integ(t, 0.05), **q, reason="no_followup")
    add("dispatcher_burst_cut_total", integ(t, 0.012), **q, reason="overdue")
    for i, c in enumerate(CLIENTS):
        add("dispatcher_client_requests_total", integ(t, arrivals * 0.93 * (0.2 + 0.8 / (i + 1)) / 2.2, 0.7, 2000 + 311 * i, i), **q, client=c, outcome="served")
    add("dispatcher_client_requests_total", integ(t, 0.004), **q, client="other", outcome="served")
    add("dispatcher_service_seconds_sum", integ(t, 0.76, 0.276, 5400), **q)  # same swing as `busy`, 55% to 97%
    add("dispatcher_service_seconds_count", integ(t, arrivals * 0.99, 0.0), **q)
    # ---- per-request counters of the dispatcher
    prompt_rate, cached_rate, out_rate = 900.0, 1400.0, 95.0
    add("dispatcher_prompt_tokens_total", integ(t, prompt_rate), **q)
    add("dispatcher_prompt_cached_tokens_total", integ(t, cached_rate, 0.4, 3000), **q)
    add("dispatcher_completion_tokens_total", integ(t, out_rate), **q)
    add("dispatcher_timings_missing_total", integ(t, 0.0003, 0.9, 6000), **q)
    # ---- histograms
    wait_shares = (0.30, 0.18, 0.08, 0.09, 0.12, 0.09, 0.08, 0.04, 0.015, 0.004, 0.001, 0.0, 0.0)
    for p, share in ((1, 0.93), (2, 0.07)):
        s += histogram("dispatcher_queue_wait_seconds", arrivals * share, t, {**ne, **q, "priority": str(p)}, WAIT_LE, wait_shares)
    total_shares = (0.05, 0.25, 0.20, 0.12, 0.13, 0.10, 0.08, 0.04, 0.02, 0.008, 0.002, 0.0, 0.0)
    s += histogram("dispatcher_request_total_seconds", arrivals, t, {**ne, **q}, WAIT_LE, total_shares)
    prefill_shares = (0.0, 0.01, 0.03, 0.05, 0.08, 0.12, 0.15, 0.20, 0.25, 0.08, 0.02, 0.01, 0.0, 0.0)
    s += histogram("dispatcher_prefill_tokens_per_second", arrivals * 0.9, t, {**ne, **q}, PREFILL_LE, prefill_shares, 0.3, 3100)
    decode_shares = (0.0, 0.0, 0.01, 0.02, 0.02, 0.02, 0.02, 0.03, 0.05, 0.30, 0.35, 0.12, 0.05, 0.01, 0.0, 0.0)
    s += histogram("dispatcher_decode_tokens_per_second", arrivals * 0.9, t, {**ne, **q}, DECODE_LE, decode_shares, 0.3, 3500)
    # ---- llama.cpp, renamed by the exporter
    add("axiworker_llamacpp_prompt_tokens_total", integ(t, prompt_rate))
    add("axiworker_llamacpp_prompt_tokens_cached_total", integ(t, cached_rate, 0.4, 3000))
    add("axiworker_llamacpp_prompt_seconds_total", integ(t, prompt_rate / 4800.0))
    add("axiworker_llamacpp_tokens_predicted_total", integ(t, out_rate))
    add("axiworker_llamacpp_tokens_predicted_seconds_total", integ(t, out_rate / 320.0))
    add("axiworker_llamacpp_n_tokens_max", min(8192, 900 + int((t - T0) / 600) % 3000))
    add("axiworker_llamacpp_predicted_tokens_seconds", 0 if int(t / 15) % 3 else wave(t, 280, 340, 700))
    add("axiworker_llamacpp_prompt_tokens_seconds", 0 if int(t / 15) % 3 else wave(t, 4300, 5100, 900))
    add("axiworker_llamacpp_requests_processing", 1 if busy > 0.6 or ql[1] >= 1 else 0)
    add("axiworker_llamacpp_requests_deferred", 0)
    add("axiworker_llama_slot_processing", 1 if busy > 0.6 or ql[1] >= 1 else 0, slot="0")
    add("axiworker_llama_slot_context_tokens", 8192, slot="0")
    # ---- a vLLM server seen through the engine-independent series of the exporter (dashboard "Axiworker (other engines)")
    add("axiworker_engine_info", 1, engine="vllm")
    add("axiworker_engine_up", 1)
    add("axiworker_engine_requests_running", min(6, round(busy * 3 + ql[1] * 0.3)))
    add("axiworker_engine_requests_waiting", round(max(0.0, ql[1] - 4) * 0.5))
    add("axiworker_engine_prompt_tokens_total", integ(t, prompt_rate))
    add("axiworker_engine_generation_tokens_total", integ(t, out_rate))
    add("axiworker_engine_kv_cache_usage_ratio", wave(t, 0.03, 0.38, 1800))
    add("axiworker_engine_request_e2e_seconds_sum", integ(t, arrivals * 0.99 * 1.6))
    add("axiworker_engine_request_e2e_seconds_count", integ(t, arrivals * 0.99, 0.0))
    # ---- the exporter itself
    run = math.floor(t / 15) * 15
    for target in ("llama", "engine", "dispatcher"):
        add("axiworker_scrape_success", 1, target=target)
        add("axiworker_scrape_duration_seconds", wave(t, 0.004, 0.02, 600, 0 if target == "llama" else 2), target=target)
    add("axiworker_exporter_run_timestamp_seconds", run)
    add("node_textfile_mtime_seconds", run, file=TEXTFILE)
    add("node_textfile_scrape_error", 0)
    # ---- the NVIDIA DCGM exporter (another job and instance)
    d = {**DCGM, "gpu": "0"}
    used = wave(t, 3300, 3900, 4000)
    s += [("DCGM_FI_DEV_FB_USED", d, used), ("DCGM_FI_DEV_FB_FREE", d, 24000 - used), ("DCGM_FI_DEV_GPU_UTIL", d, wave(t, 5, 85, 1500) * busy),
          ("DCGM_FI_DEV_POWER_USAGE", d, wave(t, 30, 140, 1500) * busy + 20), ("DCGM_FI_DEV_GPU_TEMP", d, wave(t, 38, 62, 1800))]
    return s


def openmetrics(t_from, t_to, step=15):
    """OpenMetrics text of the history for promtool: every series at every step, with timestamps; all families untyped."""
    names = {}
    rows = []
    t = t_from
    while t <= t_to:
        for name, labels, value in samples(t):
            names.setdefault(name, True)
            lab = ",".join('%s="%s"' % (k, str(v).replace("\\", "\\\\").replace('"', '\\"')) for k, v in sorted(labels.items()))
            rows.append((name, lab, value, t))
        t += step
    # promtool wants the samples of one family together and ascending in time
    rows.sort(key=lambda r: (r[0], r[1], r[3]))
    out, cur = [], None
    for name, lab, value, ts in rows:
        if name != cur:
            out.append(f"# TYPE {name} unknown")
            cur = name
        out.append("%s{%s} %.9g %.3f" % (name, lab, value, ts))
    out.append("# EOF")
    return "\n".join(out) + "\n"


def exposition(t):
    """Prometheus text format of the live values (what the scrape sees)."""
    lines = []
    for name, labels, value in samples(t):
        lab = ",".join('%s="%s"' % (k, str(v).replace("\\", "\\\\").replace('"', '\\"')) for k, v in sorted(labels.items()))
        lines.append("%s{%s} %.9g" % (name, lab, value))
    return "\n".join(lines) + "\n"
