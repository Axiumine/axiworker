#!/usr/bin/env python3
"""Run the real dispatcher in front of an engine you started (vLLM, SGLang, TensorRT-LLM, llama.cpp, any OpenAI-compatible server) with
`parallel` N and check that the queue behaves. Exit status 0 when every check holds, 1 otherwise.

What it checks:
  limit       K concurrent requests from several client ids: the engine never runs more than N at once (sampled from the engine's own
              gauge when it has one) and the dispatcher's in_flight reaches N and never goes above it.
  answered    every request is HTTP 200 with a non-empty answer and usage numbers.
  fairness    one client sends a flood at once, a second client sends one request a little later: the late one is served before the flood ends.
  health      /health of the dispatcher says the upstream is up while the engine runs.
  counters    dispatcher_*tokens_total grow by what the engine reported in `usage`.

Usage (the engine runs already, with prefix caching off if you want the prompt counters to equal `usage`):
  python3 -I dispatcher/tools/engine_check.py --engine vllm --upstream http://127.0.0.1:8000 --model NAME_THE_ENGINE_SERVES --parallel 4 \
    --engine-metrics http://127.0.0.1:8000/metrics --running-regex 'vllm:num_requests_running' --out result.json
Engines without a running gauge (TensorRT-LLM 1.3.0): pass --busy-sum-metric with a *_seconds_sum histogram of the time inside the engine
(trtllm_request_inference_time_seconds_sum): its growth over the wall time is the average number of requests in the engine.
It starts dispatcher/dispatcher.py of this repository on a spare port (--port) with a throwaway key and config; nothing is written outside
a temporary folder. Standard library only.
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

PROMPTS = [
    "List twelve short facts about {t}, one per line, numbered.",
    "Explain in about eight sentences how {t} works.",
    "Write a short story of about eight sentences that features {t}.",
]
TOPICS = ["the moon", "rivers", "bread", "trains", "volcanoes", "bees", "glass", "bridges", "tea", "clocks", "deserts", "paper",
          "salt", "mirrors", "kites", "coral", "iron", "snow", "maps", "silk"]


def http(method, url, body=None, headers=None, timeout=300):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def metrics_text(url):
    try:
        status, body = http("GET", url, timeout=5)
        return body.decode("utf-8", "replace") if status == 200 else ""
    except Exception:
        return ""


def gauge(text, regex):
    """Sum of the samples whose name matches regex (labels ignored)."""
    total, seen = 0.0, False
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        m = re.match(r"^([A-Za-z_:][A-Za-z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+|NaN|Inf|\+Inf)\s*$", line)
        if m and re.fullmatch(regex, m.group(1)):
            try:
                total += float(m.group(3))
                seen = True
            except ValueError:
                pass
    return total if seen else None


class Sampler(threading.Thread):
    def __init__(self, disp_url, key, engine_url, regex):
        super().__init__(daemon=True)
        self.disp_url, self.key, self.engine_url, self.regex = disp_url, key, engine_url, regex
        self.stop_flag = threading.Event()
        self.engine_running, self.disp_in_flight = [], []

    def run(self):
        while not self.stop_flag.is_set():
            if self.regex and self.engine_url:
                v = gauge(metrics_text(self.engine_url), self.regex)
                if v is not None:
                    self.engine_running.append(v)
            try:
                _, body = http("GET", self.disp_url + "/health", headers={"Authorization": "Bearer " + self.key}, timeout=3)
                h = json.loads(body)
                self.disp_in_flight.append(h["queues"]["LIGHT"].get("in_flight", 0))
            except Exception:
                pass
            time.sleep(0.15)


def chat(disp_url, key, client_id, model, i, max_tokens):
    body = {"model": model, "max_tokens": max_tokens, "temperature": 0.7,
            "messages": [{"role": "user", "content": PROMPTS[i % len(PROMPTS)].format(t=TOPICS[i % len(TOPICS)])}]}
    t0 = time.time()
    status, raw = http("POST", disp_url + "/v1/chat/completions", body,
                       {"Authorization": "Bearer " + key, "X-Client-Id": client_id})
    dt = time.time() - t0
    out = {"client": client_id, "i": i, "status": status, "seconds": round(dt, 2), "finished_at": time.time()}
    try:
        j = json.loads(raw)
        out["content_chars"] = len((j.get("choices") or [{}])[0].get("message", {}).get("content") or "")
        u = j.get("usage") or {}
        out["prompt_tokens"], out["completion_tokens"] = u.get("prompt_tokens"), u.get("completion_tokens")
    except Exception:
        out["error"] = raw[:200].decode("utf-8", "replace")
    return out


def evaluate(result, slack=0.6):
    """The list of failed checks (empty = all good). `slack` is the room allowed above `parallel` for the average-concurrency proxy."""
    failed = []
    c = result.get("checks", {})
    if c.get("health_upstream") not in ("ok", "up"):
        failed.append("the dispatcher does not see the engine as up (health_upstream=%r)" % c.get("health_upstream"))
    ans = c.get("answered", {})
    if ans.get("ok") != ans.get("total") or not ans.get("total"):
        failed.append("not every request was answered: %s of %s" % (ans.get("ok"), ans.get("total")))
    lim = c.get("limit", {})
    n = lim.get("parallel", 1)
    if lim.get("dispatcher_in_flight_max") is None or lim["dispatcher_in_flight_max"] > n:
        failed.append("dispatcher in_flight went above parallel: %r > %d" % (lim.get("dispatcher_in_flight_max"), n))
    if lim.get("engine_running_max") is not None and lim["engine_running_max"] > n:
        failed.append("the engine ran more than parallel requests at once: %r > %d" % (lim["engine_running_max"], n))
    if lim.get("engine_avg_concurrency") is not None and lim["engine_avg_concurrency"] > n + slack:
        failed.append("average requests in the engine above parallel: %r > %d" % (lim["engine_avg_concurrency"], n))
    fair = c.get("fairness", {})
    if not fair.get("flood_running_when_late_sent", True):
        failed.append("fairness was not exercised: the flood had already ended when the late request was sent (raise --max-tokens or lower --late-after)")
    elif not fair.get("late_finished_before_flood_end"):
        failed.append("a late client waited behind another client's whole flood")
    k = c.get("counters", {})
    if k.get("usage_prompt") is not None and abs(k.get("dispatcher_prompt", 0) + k.get("dispatcher_prompt_cached", 0) - k["usage_prompt"]) > 0.5:
        failed.append("dispatcher prompt tokens (plus cached) differ from the engine's usage: %r + %r vs %r"
                      % (k.get("dispatcher_prompt"), k.get("dispatcher_prompt_cached"), k["usage_prompt"]))
    if k.get("usage_completion") is not None and abs(k.get("dispatcher_completion", 0) - k["usage_completion"]) > 0.5:
        failed.append("dispatcher completion tokens differ from the engine's usage: %r vs %r" % (k.get("dispatcher_completion"), k["usage_completion"]))
    return failed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--upstream", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--parallel", type=int, default=1)
    ap.add_argument("--engine-metrics", default="")
    ap.add_argument("--running-regex", default="")
    ap.add_argument("--busy-sum-metric", default="", help="a *_seconds_sum histogram of time spent inside the engine; its growth divided by the wall time is the average number of requests in the engine")
    ap.add_argument("--repo", default=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), help="the repository that holds dispatcher/dispatcher.py")
    ap.add_argument("--port", type=int, default=8120)
    ap.add_argument("--clients", type=int, default=6)
    ap.add_argument("--per-client", type=int, default=3)
    ap.add_argument("--max-tokens", type=int, default=160)
    ap.add_argument("--late-after", type=float, default=1.0, help="seconds between the flood and the late client's request; the flood must still be running then")
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-assert", action="store_true", help="write the result and exit 0 even when a check fails")
    a = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="engine-check-")
    client_key, up_key = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    for name, val in (("client.key", client_key), ("up.key", up_key)):
        fd = os.open(os.path.join(tmp, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, (val + "\n").encode())
        os.close(fd)
    cfg = {"listen": {"host": "127.0.0.1", "port": a.port}, "auth": {"key_files": [os.path.join(tmp, "client.key")]},
           "queues": {"LIGHT": {"upstream": a.upstream, "upstream_key_file": os.path.join(tmp, "up.key"), "upstream_model": a.model,
                                "models": ["light"], "parallel": a.parallel, "max_tokens": 4096, "initial_service_s": 2,
                                "upstream_timeout_s": 300}},
           "poll_interval_s": 1, "audit": {"enabled": False}}
    cfg_path = os.path.join(tmp, "config.json")
    with open(cfg_path, "w") as f:
        json.dump(cfg, f)
    log = open(os.path.join(tmp, "dispatcher.log"), "w")
    proc = subprocess.Popen([sys.executable, "-B", os.path.join(a.repo, "dispatcher", "dispatcher.py"), cfg_path],
                            stdout=log, stderr=subprocess.STDOUT)
    disp = f"http://127.0.0.1:{a.port}"
    result = {"engine": a.engine, "parallel": a.parallel, "model": a.model, "checks": {}}
    try:
        for _ in range(60):
            try:
                if http("GET", disp + "/health", timeout=2)[0] in (200, 503):
                    break
            except Exception:
                time.sleep(0.5)
        # health: the upstream must read as up (the dispatcher polls the engine every second)
        up = None
        for _ in range(20):
            try:
                _, body = http("GET", disp + "/health")
                up = json.loads(body)["queues"]["LIGHT"]["upstream"]
                if up in ("ok", "up"):
                    break
            except Exception:
                pass
            time.sleep(0.5)
        result["checks"]["health_upstream"] = up
        # warm-up: one request, outside the measurement (first request pays graph capture or compile time on some engines)
        chat(disp, client_key, "warmup", "light", 0, 16)

        status, body = http("GET", disp + "/metrics", headers={"Authorization": "Bearer " + client_key})
        before = body.decode("utf-8", "replace") if status == 200 else ""
        p0 = gauge(before, r"dispatcher_prompt_tokens_total") or 0.0
        c0 = gauge(before, r"dispatcher_completion_tokens_total") or 0.0
        k0 = gauge(before, r"dispatcher_prompt_cached_tokens_total") or 0.0

        busy0 = gauge(metrics_text(a.engine_metrics), a.busy_sum_metric) if a.busy_sum_metric else None
        t_start = time.time()
        sampler = Sampler(disp, client_key, a.engine_metrics, a.running_regex)
        sampler.start()
        jobs = []
        with cf.ThreadPoolExecutor(max_workers=64) as pool:
            # limit + answered: clients x per-client requests, all at once
            for c in range(a.clients):
                for k in range(a.per_client):
                    jobs.append(pool.submit(chat, disp, client_key, f"client-{c}", "light", c * a.per_client + k, a.max_tokens))
            res = [j.result() for j in jobs]
            # fairness: a flood from one client, then one request from another a moment later
            flood = [pool.submit(chat, disp, client_key, "flood", "light", 100 + k, a.max_tokens) for k in range(12)]
            time.sleep(a.late_after)
            late_sent_at = time.time()
            late = pool.submit(chat, disp, client_key, "late", "light", 200, a.max_tokens)
            flood_res = [f.result() for f in flood]
            late_res = late.result()
        t_end = time.time()
        busy1 = gauge(metrics_text(a.engine_metrics), a.busy_sum_metric) if a.busy_sum_metric else None
        sampler.stop_flag.set()
        sampler.join(timeout=5)

        ok = [r for r in res + flood_res + [late_res] if r["status"] == 200 and r.get("content_chars", 0) > 0]
        total = len(res) + len(flood_res) + 1
        result["checks"]["answered"] = {"ok": len(ok), "total": total, "failed": [r for r in res + flood_res + [late_res] if r not in ok][:3]}
        result["checks"]["limit"] = {
            "parallel": a.parallel,
            "dispatcher_in_flight_max": max(sampler.disp_in_flight or [None]),
            "engine_running_max": max(sampler.engine_running) if sampler.engine_running else None,
            "engine_gauge_samples": len(sampler.engine_running),
            "engine_avg_concurrency": (round((busy1 - busy0) / (t_end - t_start), 2) if busy0 is not None and busy1 is not None else None),
        }
        flood_last = max(r["finished_at"] for r in flood_res)
        order_rank = sorted(r["finished_at"] for r in flood_res + [late_res]).index(late_res["finished_at"]) + 1
        result["checks"]["fairness"] = {
            "late_seconds": late_res["seconds"], "flood_total_seconds": round(flood_last - min(r["finished_at"] - r["seconds"] for r in flood_res), 2),
            "late_finished_before_flood_end": late_res["finished_at"] < flood_last, "late_rank_of_13": order_rank,
            "flood_running_when_late_sent": late_sent_at < flood_last,
        }
        status, body = http("GET", disp + "/metrics", headers={"Authorization": "Bearer " + client_key})
        after = body.decode("utf-8", "replace") if status == 200 else ""
        dp = (gauge(after, r"dispatcher_prompt_tokens_total") or 0.0) - p0
        dc = (gauge(after, r"dispatcher_completion_tokens_total") or 0.0) - c0
        dk = (gauge(after, r"dispatcher_prompt_cached_tokens_total") or 0.0) - k0
        used_p = sum(r.get("prompt_tokens") or 0 for r in res + flood_res + [late_res])
        used_c = sum(r.get("completion_tokens") or 0 for r in res + flood_res + [late_res])
        result["checks"]["counters"] = {"dispatcher_prompt": dp, "dispatcher_prompt_cached": dk, "usage_prompt": used_p, "dispatcher_completion": dc, "usage_completion": used_c}
        result["seconds_per_request_median"] = sorted(r["seconds"] for r in res)[len(res) // 2]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        result["dispatcher_log_tail"] = open(os.path.join(tmp, "dispatcher.log")).read()[-600:]
    with open(a.out, "w") as f:
        json.dump(result, f, indent=1)
    print(json.dumps(result["checks"], indent=1))
    failed = evaluate(result)
    result["failed"] = failed
    with open(a.out, "w") as f:
        json.dump(result, f, indent=1)
    for line in failed:
        print("FAIL:", line, file=sys.stderr)
    print("PASS" if not failed else "FAILED: %d check(s)" % len(failed), file=sys.stderr)
    return 0 if (not failed or a.no_assert) else 1


if __name__ == "__main__":
    sys.exit(main())
