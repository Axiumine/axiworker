#!/usr/bin/python3
"""Prometheus textfile exporter for the Axiworker.

One run fetches the metrics of the inference engine and GET /metrics of the queue dispatcher, and writes ONE node_exporter
textfile (default /var/lib/node_exporter/textfile/axiworker.prom). A systemd timer runs it every 15 seconds.

Engines (--engine, or the environment variable AXIWORKER_ENGINE; default llamacpp):
  llamacpp  GET /metrics and GET /slots of llama-server (the reference engine; needs --engine-key-file).
  vllm      GET /metrics of vLLM's OpenAI server.
  sglang    GET /metrics of SGLang (started with --enable-metrics).
  generic   no engine metrics: only whether a tiny GET probe (default /v1/models) works, and how long it took.
Another engine is one more class in ENGINE_ADAPTERS below (the mapping of its metric names, a few lines).

Output contract:
  * dispatcher: every HELP / TYPE / sample line is copied verbatim (names stay `dispatcher_*`).
  * llama.cpp: the prefix `llamacpp:` becomes `axiworker_llamacpp_` (no colon in the output).
    A llama.cpp metric typed `counter` whose name does not end in `_total` (n_tokens_max) is
    really a gauge; it is retyped to `gauge` so `promtool check metrics` passes.
  * /slots: `axiworker_llama_slot_processing{slot}` (1/0) and
    `axiworker_llama_slot_context_tokens{slot}` (n_ctx).
  * extras: `axiworker_scrape_success{target}` (target `llama` for the llamacpp engine, `engine` for the others, and
    `dispatcher`), and for the targets that worked `axiworker_scrape_duration_seconds{target}`, plus
    `axiworker_exporter_run_timestamp_seconds`.
  * normalized engine series, written AFTER everything above (so the output of the llamacpp engine is the output it had before
    these series existed, plus lines at the end): `axiworker_engine_info{engine}`, `axiworker_engine_up` (1 or 0, also
    written when the scrape failed), and, for what the engine has and the adapter maps (nothing is guessed or made up):
    `axiworker_engine_requests_running`, `axiworker_engine_requests_waiting`, `axiworker_engine_prompt_tokens_total`,
    `axiworker_engine_generation_tokens_total`, `axiworker_engine_kv_cache_usage_ratio` (0 to 1),
    `axiworker_engine_request_e2e_seconds` (summary: _sum and _count only), and for the generic engine
    `axiworker_engine_probe_seconds`. Labels of the engine's own series are summed (counters, requests) or maximised (gauges
    that every rank repeats) into one series without labels.
  * A target that fails (connect error, HTTP error, timeout, bad body, bad key file) gets
    success 0 and no other series (apart from the engine_info / engine_up pair); the other target is still written. The llama
    target covers /metrics and /slots: if either fails the whole target fails.
  * The dispatcher is skipped (no series) unless --dispatcher-key-file or --dispatcher-url is
    given.

Exit status: 0, unless the output file cannot be written (then 1). Key files are read at every
run; a key is never printed, logged or written to the output.

Python 3 standard library only.
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_LLAMA_URL = "http://127.0.0.1:8091"
DEFAULT_DISPATCHER_URL = "http://127.0.0.1:8090"
DEFAULT_OUT = "/var/lib/node_exporter/textfile/axiworker.prom"
DEFAULT_TIMEOUT = 4.0

MAX_BODY_BYTES = 8 * 1024 * 1024
LLAMA_PREFIX = "llamacpp:"
LLAMA_NEW_PREFIX = "axiworker_llamacpp_"

_NAME = r"[a-zA-Z_:][a-zA-Z0-9_:]*"
_HELP_RE = re.compile(rf"^# HELP ({_NAME})(?: (.*))?$")
_TYPE_RE = re.compile(rf"^# TYPE ({_NAME})[ \t]+(counter|gauge|histogram|summary|untyped)[ \t]*$")
_SAMPLE_RE = re.compile(rf"^({_NAME})(\{{.*\}})?([ \t]+(\S+)(?:[ \t]+-?[0-9]+)?[ \t]*)$")
_VALUE_RE = re.compile(r"^[+-]?(?:(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|Inf|NaN)$", re.IGNORECASE)
_SUFFIXES = ("_bucket", "_sum", "_count")


class ScrapeError(Exception):
    """A target failed. The message is safe to log (it never holds a key or a body)."""


class ParseError(ScrapeError):
    pass


# ---------------------------------------------------------------------------------------------
# Prometheus text exposition: parse into families, merge into one output
# ---------------------------------------------------------------------------------------------

class Family:
    """One metric family: optional HELP, optional TYPE, and its samples in source order."""

    def __init__(self, name):
        self.name = name
        self.help = None  # text after the name, or "" when the line had no text; None = no HELP
        self.type = None
        self.samples = []  # (sample name, label block or "", rest of the line from the value on)

    def lines(self):
        out = []
        if self.help is not None:
            out.append(f"# HELP {self.name} {self.help}" if self.help else f"# HELP {self.name}")
        if self.type is not None:
            out.append(f"# TYPE {self.name} {self.type}")
        for sname, labels, rest in self.samples:
            out.append(f"{sname}{labels}{rest}")
        return out


def _family_of(sample_name, types):
    if sample_name in types:
        return sample_name
    for suffix in _SUFFIXES:
        if sample_name.endswith(suffix):
            base = sample_name[: -len(suffix)]
            if types.get(base) in ("histogram", "summary"):
                return base
    return sample_name


def parse_exposition(text):
    """Parse a Prometheus text body into a list of Family. Raises ParseError on anything else."""
    if "\x00" in text:
        raise ParseError("bad body: NUL byte")
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    types = {}
    for number, line in enumerate(lines, 1):
        m = _TYPE_RE.match(line)
        if m:
            types.setdefault(m.group(1), m.group(2))
        elif line.startswith("# TYPE"):
            raise ParseError(f"bad body: invalid TYPE line {number}")
    families = {}

    def family(name):
        fam = families.get(name)
        if fam is None:
            fam = families[name] = Family(name)
        return fam

    n_samples = 0
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        if line.startswith("#"):
            m = _HELP_RE.match(line)
            if m:
                fam = family(m.group(1))
                if fam.help is None:
                    fam.help = m.group(2) or ""
                continue
            m = _TYPE_RE.match(line)
            if m:
                fam = family(m.group(1))
                if fam.type is None:
                    fam.type = types[m.group(1)]
                continue
            if line.startswith("# HELP"):
                raise ParseError(f"bad body: invalid HELP line {number}")
            continue  # any other comment is dropped
        m = _SAMPLE_RE.match(line)
        if not m or not _VALUE_RE.match(m.group(4)):
            raise ParseError(f"bad body: invalid sample line {number}")
        sname, labels, rest = m.group(1), m.group(2) or "", m.group(3)
        family(_family_of(sname, types)).samples.append((sname, labels, rest))
        n_samples += 1
    if n_samples == 0:
        raise ParseError("bad body: no samples")
    return list(families.values())


class Output:
    """Collects families; refuses a name or a series that is already taken."""

    def __init__(self):
        self.lines = []
        self._taken = set()
        self._series = set()

    def add_family(self, fam):
        names = {fam.name} | {s[0] for s in fam.samples}
        if names & self._taken:
            return False
        self._taken |= names
        kept = Family(fam.name)
        kept.help, kept.type = fam.help, fam.type
        for sample in fam.samples:
            key = sample[0] + sample[1]
            if key not in self._series:
                self._series.add(key)
                kept.samples.append(sample)
        if not kept.samples:
            return False
        self.lines.extend(kept.lines())
        return True

    def text(self):
        return "\n".join(self.lines) + "\n"


def gauge_family(name, help_text, samples):
    """samples: list of (label block like '{a="b"}' or '', value as text)."""
    fam = Family(name)
    fam.help = help_text
    fam.type = "gauge"
    fam.samples = [(name, labels, f" {value}") for labels, value in samples]
    return fam


def label_value(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


# ---------------------------------------------------------------------------------------------
# llama.cpp conversion
# ---------------------------------------------------------------------------------------------

def _llama_name(name):
    return LLAMA_NEW_PREFIX + name[len(LLAMA_PREFIX):].replace(":", "_")


def convert_llama_families(families):
    out = []
    for fam in families:
        if not fam.name.startswith(LLAMA_PREFIX):
            continue
        new = Family(_llama_name(fam.name))
        new.help = fam.help
        new.type = fam.type
        if new.type == "counter" and not new.name.endswith("_total"):
            new.type = "gauge"
        for sname, labels, rest in fam.samples:
            if not sname.startswith(LLAMA_PREFIX):
                raise ParseError("bad body: sample outside llamacpp: prefix")
            new.samples.append((_llama_name(sname), labels, rest))
        out.append(new)
    if not out:
        raise ParseError("bad body: no llamacpp: metrics")
    return out


def slot_families(slots):
    """Gauges from the JSON list of GET /slots."""
    if not isinstance(slots, list):
        raise ParseError("bad body: /slots is not a list")
    processing, context = [], []
    seen = set()
    for item in slots:
        if not isinstance(item, dict):
            raise ParseError("bad body: /slots item is not an object")
        slot_id, busy, n_ctx = item.get("id"), item.get("is_processing"), item.get("n_ctx")
        if (
            isinstance(slot_id, bool) or not isinstance(slot_id, int)
            or not isinstance(busy, bool)
            or isinstance(n_ctx, bool) or not isinstance(n_ctx, int)
        ):
            raise ParseError("bad body: /slots item lacks id, is_processing or n_ctx")
        if slot_id in seen:
            continue
        seen.add(slot_id)
        labels = '{slot="%s"}' % label_value(slot_id)
        processing.append((labels, "1" if busy else "0"))
        context.append((labels, str(n_ctx)))
    out = []
    if processing:
        out.append(gauge_family(
            "axiworker_llama_slot_processing",
            "1 while the llama.cpp slot is processing a request (is_processing of GET /slots).",
            processing))
        out.append(gauge_family(
            "axiworker_llama_slot_context_tokens",
            "Context size in tokens of the llama.cpp slot (n_ctx of GET /slots).",
            context))
    return out


# ---------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the Authorization header would go along with it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# No proxy from the environment, no redirects: the key only goes to the URL we were given.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def read_key(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            key = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        raise ScrapeError("key file unreadable") from None
    if not key:
        raise ScrapeError("key file empty")
    return key


def http_get(url, key, deadline):
    """GET url with an optional Bearer key. Returns the body as bytes. Raises ScrapeError."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ScrapeError("timeout")
    headers = {"Accept": "text/plain, application/json", "User-Agent": "axiworker-exporter"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        request = urllib.request.Request(url, headers=headers, method="GET")
        with _OPENER.open(request, timeout=remaining) as response:
            if response.status != 200:
                raise ScrapeError(f"HTTP {response.status}")
            chunks, size = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise ScrapeError("timeout")
                chunk = response.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    raise ScrapeError("bad body: too large")
                chunks.append(chunk)
            return b"".join(chunks)
    except ScrapeError:
        raise
    except urllib.error.HTTPError as err:
        err.close()
        raise ScrapeError(f"HTTP {err.code}") from None
    except TimeoutError:
        raise ScrapeError("timeout") from None
    except urllib.error.URLError as err:
        if isinstance(err.reason, TimeoutError):
            raise ScrapeError("timeout") from None
        raise ScrapeError("connect error") from None
    except Exception as err:  # noqa: BLE001 - a bad target must never crash the run
        raise ScrapeError(f"error {type(err).__name__}") from None


def _decode(body):
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        raise ParseError("bad body: not UTF-8") from None


def scrape_text(base_url, path, key, deadline):
    return _decode(http_get(base_url.rstrip("/") + path, key, deadline))


def scrape_dispatcher(base_url, key_file, timeout):
    deadline = time.monotonic() + timeout
    key = read_key(key_file) if key_file else None
    body = http_get(base_url.rstrip("/") + "/metrics", key, deadline)
    return parse_exposition(_decode(body))


# ---------------------------------------------------------------------------------------------
# Engine adapters: the engine's own /metrics -> the normalized axiworker_engine_* series
# ---------------------------------------------------------------------------------------------

# The normalized series. key -> (full metric name, type, help). A key is only written when the adapter maps it AND the engine
# exposed it in this run; the dashboard "Axiworker (other engines)" reads exactly these names.
NORMALIZED = {
    "requests_running": ("axiworker_engine_requests_running", "gauge",
                         "Requests the engine is working on now."),
    "requests_waiting": ("axiworker_engine_requests_waiting", "gauge",
                         "Requests waiting inside the engine itself."),
    "prompt_tokens": ("axiworker_engine_prompt_tokens_total", "counter",
                      "Prompt tokens the engine processed (what the engine counts; a prefix cache may or may not be included)."),
    "generation_tokens": ("axiworker_engine_generation_tokens_total", "counter",
                          "Tokens the engine generated."),
    "kv_cache_usage": ("axiworker_engine_kv_cache_usage_ratio", "gauge",
                       "Share of the engine's KV cache (token pool) in use, 0 to 1."),
}
E2E_NAME = "axiworker_engine_request_e2e_seconds"
PROBE_NAME = "axiworker_engine_probe_seconds"
INFO_NAME = "axiworker_engine_info"
UP_NAME = "axiworker_engine_up"

# How a normalized value is built from several labelled series of one engine metric: "sum" adds them (counters, requests of
# several engines of a data-parallel server), "max" takes the largest (a gauge that every tensor-parallel rank repeats).
AGGREGATE = {"sum": sum, "max": max}


def sample_values(families, sample_name):
    """The finite float values of every sample called sample_name, whatever its labels."""
    values = []
    for fam in families:
        for sname, _labels, rest in fam.samples:
            if sname == sample_name:
                try:
                    value = float(rest.split()[0])
                except ValueError:
                    continue
                if math.isfinite(value):
                    values.append(value)
    return values


def map_engine_metrics(families, mapping):
    """mapping: normalized key -> (engine sample name, "sum" | "max"); key "e2e" -> (histogram base name, "sum").
    Returns {key: float} for what the body has. Nothing the engine did not expose is invented."""
    norm = {}
    for key, (source, how) in mapping.items():
        if key == "e2e":
            sums = sample_values(families, source + "_sum")
            counts = sample_values(families, source + "_count")
            if sums and counts:
                norm["e2e_sum"], norm["e2e_count"] = sum(sums), sum(counts)
            continue
        values = sample_values(families, source)
        if values:
            norm[key] = AGGREGATE[how](values)
    return norm


def _number(value):
    return str(int(value)) if float(value).is_integer() and abs(value) < 1e15 else repr(float(value))


def engine_families(engine, norm, up):
    """The normalized axiworker_engine_* families of one run (norm is None or {} when the scrape failed)."""
    out = [gauge_family(INFO_NAME, "The inference engine the exporter reads (label engine); value always 1.",
                        [('{engine="%s"}' % label_value(engine), "1")]),
           gauge_family(UP_NAME, "1 when the last scrape of the engine worked, 0 when it failed.",
                        [("", "1" if up else "0")])]
    norm = norm or {}
    for key, (name, kind, help_text) in NORMALIZED.items():
        if key in norm:
            fam = Family(name)
            fam.help, fam.type = help_text, kind
            fam.samples = [(name, "", " " + _number(norm[key]))]
            out.append(fam)
    if "e2e_sum" in norm and "e2e_count" in norm:
        fam = Family(E2E_NAME)
        fam.help = "End-to-end latency of the requests the engine finished, in seconds (sum and count of the engine's histogram)."
        fam.type = "summary"
        fam.samples = [(E2E_NAME + "_sum", "", " " + _number(norm["e2e_sum"])),
                       (E2E_NAME + "_count", "", " " + _number(norm["e2e_count"]))]
        out.append(fam)
    if "probe_seconds" in norm:
        out.append(gauge_family(PROBE_NAME, "Seconds the last probe request to the engine took.",
                                [("", "%.6f" % norm["probe_seconds"])]))
    return out


class EngineAdapter:
    """One inference engine. scrape() returns (families written under the engine's own names, normalized values) or raises
    ScrapeError. To support another engine (TensorRT-LLM, ...): subclass this, fill `mapping` from the engine's documentation,
    put the class in ENGINE_ADAPTERS, add a recorded sample under testdata/ and a test."""

    name = ""
    target = "engine"          # label `target` of axiworker_scrape_success
    default_url = ""
    key_required = False
    prefix = ""                # every engine metric starts with this (checked: a body without it is not this engine)
    metrics_path = "/metrics"  # where the engine serves its Prometheus text
    mapping = {}

    def scrape(self, base_url, key_file, timeout):
        deadline = time.monotonic() + timeout
        key = read_key(key_file) if key_file else None
        families = parse_exposition(scrape_text(base_url, self.metrics_path, key, deadline))
        if not any(s[0].startswith(self.prefix) for fam in families for s in fam.samples):
            raise ParseError("bad body: no %s metrics" % self.prefix)
        return [], map_engine_metrics(families, self.mapping)


class LlamaCppAdapter(EngineAdapter):
    name = "llamacpp"
    target = "llama"
    default_url = DEFAULT_LLAMA_URL
    key_required = True
    prefix = LLAMA_PREFIX
    # Names are those of the recorded sample testdata/llama_metrics_sample.txt (captured from llama-server).
    # llama.cpp has no end-to-end latency histogram and, in this build, no KV cache gauge: those two stay empty.
    # `requests_deferred` are requests a busy slot holds back, the nearest llama.cpp has to "waiting".
    mapping = {
        "requests_running": ("llamacpp:requests_processing", "sum"),
        "requests_waiting": ("llamacpp:requests_deferred", "sum"),
        "prompt_tokens": ("llamacpp:prompt_tokens_total", "sum"),
        "generation_tokens": ("llamacpp:tokens_predicted_total", "sum"),
    }

    def scrape(self, base_url, key_file, timeout):
        deadline = time.monotonic() + timeout
        key = read_key(key_file)
        base = base_url.rstrip("/")
        raw = parse_exposition(scrape_text(base, "/metrics", key, deadline))
        families = convert_llama_families(raw)
        try:
            slots = json.loads(scrape_text(base, "/slots", key, deadline))
        except ValueError:
            raise ParseError("bad body: /slots is not JSON") from None
        return families + slot_families(slots), map_engine_metrics(raw, self.mapping)


class VllmAdapter(EngineAdapter):
    name = "vllm"
    default_url = "http://127.0.0.1:8000"
    prefix = "vllm:"
    # Names verified in the vLLM sources and docs (checked on a live vLLM 0.35.0, 2026-12-09):
    #   https://github.com/vllm-project/vllm/blob/main/vllm/v1/metrics/loggers.py  (PrometheusStatLogger: name= strings, labels
    #     model_name and engine; kv_cache_usage_perc is set from a 0..1 fraction, doc string "1 means 100 percent usage")
    #   https://docs.vllm.ai/en/latest/design/metrics.html  (vllm:prompt_tokens_total, vllm:generation_tokens_total as exposed;
    #     the counters are defined as vllm:prompt_tokens / vllm:generation_tokens and Prometheus appends _total)
    mapping = {
        "requests_running": ("vllm:num_requests_running", "sum"),
        "requests_waiting": ("vllm:num_requests_waiting", "sum"),
        "prompt_tokens": ("vllm:prompt_tokens_total", "sum"),
        "generation_tokens": ("vllm:generation_tokens_total", "sum"),
        "kv_cache_usage": ("vllm:kv_cache_usage_perc", "max"),
        "e2e": ("vllm:e2e_request_latency_seconds", "sum"),
    }


class SglangAdapter(EngineAdapter):
    name = "sglang"
    default_url = "http://127.0.0.1:30000"
    prefix = "sglang:"
    # Names verified in SGLang's documentation (checked on a live SGLang 1.0.0, 2026-12-09; the server must run with --enable-metrics):
    #   https://docs.sglang.io/references/production_metrics.html  (example output: sglang:num_running_reqs, sglang:num_queue_reqs,
    #     sglang:token_usage, sglang:prompt_tokens_total, sglang:generation_tokens_total, sglang:e2e_request_latency_seconds)
    #   https://docs.nvidia.com/aiperf/latest/server-metrics/ai-perf-server-metrics-reference.md  (sglang:token_usage is a ratio
    #     of the token pool, sglang:num_queue_reqs = requests in the waiting queue, sglang:num_running_reqs = requests executing)
    # The gauges carry the labels tp_rank / pp_rank / moe_ep_rank: every rank repeats them, so the largest is taken.
    mapping = {
        "requests_running": ("sglang:num_running_reqs", "max"),
        "requests_waiting": ("sglang:num_queue_reqs", "max"),
        "prompt_tokens": ("sglang:prompt_tokens_total", "sum"),
        "generation_tokens": ("sglang:generation_tokens_total", "sum"),
        "kv_cache_usage": ("sglang:token_usage", "max"),
        "e2e": ("sglang:e2e_request_latency_seconds", "sum"),
    }


class TrtllmAdapter(EngineAdapter):
    name = "trtllm"
    default_url = "http://127.0.0.1:8000"
    prefix = "trtllm_"
    metrics_path = "/prometheus/metrics"
    # Names from a live TensorRT-LLM 1.3.0 (trtllm-serve, PyTorch backend, started with `return_perf_metrics: true` in the extra options
    # file, which is what mounts this route; checked 2026-12-11, testdata/trtllm_metrics_live.txt). 1.3.0 exposes counters and histograms
    # only: no running, waiting or KV cache gauge, so those three normalized series stay empty. The token counters exist since 1.3.0
    # (1.1 and 1.2 have the histograms only). The route is /prometheus/metrics; /metrics of trtllm-serve is a JSON list of iteration stats.
    mapping = {
        "prompt_tokens": ("trtllm_prompt_tokens_total", "sum"),
        "generation_tokens": ("trtllm_generation_tokens_total", "sum"),
        "e2e": ("trtllm_e2e_request_latency_seconds", "sum"),
    }


class GenericAdapter(EngineAdapter):
    """Any OpenAI-compatible server: no engine series, only up and the latency of one GET (default /v1/models)."""

    name = "generic"
    default_url = "http://127.0.0.1:8000"
    probe_path = "/v1/models"

    def scrape(self, base_url, key_file, timeout):
        started = time.monotonic()
        deadline = started + timeout
        key = read_key(key_file) if key_file else None
        http_get(base_url.rstrip("/") + self.probe_path, key, deadline)
        return [], {"probe_seconds": time.monotonic() - started}


ENGINE_ADAPTERS = {a.name: a() for a in (LlamaCppAdapter, VllmAdapter, SglangAdapter, TrtllmAdapter, GenericAdapter)}
DEFAULT_ENGINE = "llamacpp"


# ---------------------------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------------------------

def run_target(name, func, *args):
    """Returns (families or None, duration seconds). Never raises."""
    started = time.monotonic()
    try:
        families = func(*args)
    except ScrapeError as err:
        sys.stderr.write(f"axiworker_exporter: {name}: {err}\n")
        return None, 0.0
    except Exception as err:  # noqa: BLE001
        sys.stderr.write(f"axiworker_exporter: {name}: error {type(err).__name__}\n")
        return None, 0.0
    return families, time.monotonic() - started


def build_text(args, now):
    adapter = ENGINE_ADAPTERS[args.engine]
    engine_url = args.engine_url or adapter.default_url
    targets = [(adapter.target, adapter.scrape, (engine_url, args.engine_key_file, args.timeout))]
    if args.dispatcher_enabled:
        targets.append(("dispatcher", scrape_dispatcher,
                        (args.dispatcher_url, args.dispatcher_key_file, args.timeout)))
    results = [(name, *run_target(name, func, *fargs)) for name, func, fargs in targets]

    # the engine target returns (families, normalized values); the dispatcher returns families
    norm = None
    shaped = []
    for name, res, dur in results:
        if name == adapter.target and res is not None:
            res, norm = res
        shaped.append((name, res, dur))
    results = shaped

    success = [(f'{{target="{name}"}}', "1" if fams is not None else "0") for name, fams, _ in results]
    durations = [(f'{{target="{name}"}}', f"{dur:.6f}") for name, fams, dur in results if fams is not None]

    out = Output()
    out.add_family(gauge_family(
        "axiworker_scrape_success",
        "1 when the last scrape of the target worked, 0 when it failed.", success))
    if durations:
        out.add_family(gauge_family(
            "axiworker_scrape_duration_seconds",
            "Seconds the last successful scrape of the target took.", durations))
    out.add_family(gauge_family(
        "axiworker_exporter_run_timestamp_seconds",
        "Unix time of the last run of the Axiworker exporter.", [("", str(int(now)))]))
    for _name, fams, _dur in results:
        for fam in fams or []:
            out.add_family(fam)
    for fam in engine_families(adapter.name, norm, norm is not None):
        out.add_family(fam)
    return out.text()


def write_atomic(path, text):
    """<path>.tmp in the same directory, fsync, os.replace; mode 0644."""
    tmp = path + ".tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o644)
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _url(value):
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise argparse.ArgumentTypeError("must be an http:// or https:// URL")
    return value


def _positive(value):
    number = float(value)
    if not number > 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return number


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Write the Axiworker metrics as a node_exporter textfile.")
    parser.add_argument("--engine", choices=sorted(ENGINE_ADAPTERS),
                        default=os.environ.get("AXIWORKER_ENGINE", DEFAULT_ENGINE),
                        help="inference engine to read (default $AXIWORKER_ENGINE or %(default)s)")
    parser.add_argument("--engine-url", "--llama-url", dest="engine_url", type=_url, default=None,
                        help="the engine's HTTP server (default: llamacpp %s, vllm %s, sglang %s, generic %s)"
                             % tuple(ENGINE_ADAPTERS[n].default_url for n in ("llamacpp", "vllm", "sglang", "generic")))
    parser.add_argument("--engine-key-file", "--llama-key-file", dest="engine_key_file", default=None,
                        help="file with the engine's API key on one line (required for llamacpp; for the others "
                             "without it no Authorization header is sent)")
    parser.add_argument("--dispatcher-url", type=_url, default=None,
                        help=f"dispatcher (default {DEFAULT_DISPATCHER_URL}); the dispatcher is skipped "
                             "unless this or --dispatcher-key-file is given")
    parser.add_argument("--dispatcher-key-file", default=None,
                        help="file with the dispatcher API key on one line")
    parser.add_argument("--out", default=DEFAULT_OUT, help="output file (default %(default)s)")
    parser.add_argument("--timeout", type=_positive, default=DEFAULT_TIMEOUT,
                        help="seconds allowed per target (default %(default)s)")
    args = parser.parse_args(argv)
    if args.engine not in ENGINE_ADAPTERS:  # a bad $AXIWORKER_ENGINE (the default is not checked against choices)
        parser.error("argument --engine: invalid choice: %r (choose from %s)" % (args.engine, ", ".join(sorted(ENGINE_ADAPTERS))))
    if ENGINE_ADAPTERS[args.engine].key_required and not args.engine_key_file:
        parser.error("the following arguments are required: --engine-key-file (--llama-key-file) for engine %s" % args.engine)
    args.dispatcher_enabled = bool(args.dispatcher_key_file or args.dispatcher_url)
    if args.dispatcher_url is None:
        args.dispatcher_url = DEFAULT_DISPATCHER_URL
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    text = build_text(args, time.time())
    try:
        write_atomic(args.out, text)
    except OSError as err:
        sys.stderr.write(f"axiworker_exporter: cannot write {args.out}: {err.strerror or type(err).__name__}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
