#!/usr/bin/python3
"""Prometheus textfile exporter for the local worker.

One run fetches GET /metrics (and GET /slots) of the llama.cpp server and GET /metrics of the
queue dispatcher, and writes ONE node_exporter textfile (default
/var/lib/node_exporter/textfile/localworker.prom). A systemd timer runs it every 15 seconds.

Output contract:
  * dispatcher: every HELP / TYPE / sample line is copied verbatim (names stay `dispatcher_*`).
  * llama.cpp: the prefix `llamacpp:` becomes `localworker_llamacpp_` (no colon in the output).
    A llama.cpp metric typed `counter` whose name does not end in `_total` (n_tokens_max) is
    really a gauge; it is retyped to `gauge` so `promtool check metrics` passes.
  * /slots: `localworker_llama_slot_processing{slot}` (1/0) and
    `localworker_llama_slot_context_tokens{slot}` (n_ctx).
  * extras: `localworker_scrape_success{target}` (llama, dispatcher), and for the targets that
    worked `localworker_scrape_duration_seconds{target}`, plus
    `localworker_exporter_run_timestamp_seconds`.
  * A target that fails (connect error, HTTP error, timeout, bad body, bad key file) gets
    success 0 and no other series; the other target is still written. The llama target covers
    /metrics and /slots: if either fails the whole target fails.
  * The dispatcher is skipped (no series) unless --dispatcher-key-file or --dispatcher-url is
    given.

Exit status: 0, unless the output file cannot be written (then 1). Key files are read at every
run; a key is never printed, logged or written to the output.

Python 3 standard library only.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_LLAMA_URL = "http://127.0.0.1:8091"
DEFAULT_DISPATCHER_URL = "http://127.0.0.1:8090"
DEFAULT_OUT = "/var/lib/node_exporter/textfile/localworker.prom"
DEFAULT_TIMEOUT = 4.0

MAX_BODY_BYTES = 8 * 1024 * 1024
LLAMA_PREFIX = "llamacpp:"
LLAMA_NEW_PREFIX = "localworker_llamacpp_"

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
            "localworker_llama_slot_processing",
            "1 while the llama.cpp slot is processing a request (is_processing of GET /slots).",
            processing))
        out.append(gauge_family(
            "localworker_llama_slot_context_tokens",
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
    headers = {"Accept": "text/plain, application/json", "User-Agent": "localworker-exporter"}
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


def scrape_llama(base_url, key_file, timeout):
    deadline = time.monotonic() + timeout
    key = read_key(key_file)
    base = base_url.rstrip("/")
    families = convert_llama_families(parse_exposition(_decode(http_get(base + "/metrics", key, deadline))))
    try:
        slots = json.loads(_decode(http_get(base + "/slots", key, deadline)))
    except ValueError:
        raise ParseError("bad body: /slots is not JSON") from None
    return families + slot_families(slots)


def scrape_dispatcher(base_url, key_file, timeout):
    deadline = time.monotonic() + timeout
    key = read_key(key_file) if key_file else None
    body = http_get(base_url.rstrip("/") + "/metrics", key, deadline)
    return parse_exposition(_decode(body))


# ---------------------------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------------------------

def run_target(name, func, *args):
    """Returns (families or None, duration seconds). Never raises."""
    started = time.monotonic()
    try:
        families = func(*args)
    except ScrapeError as err:
        sys.stderr.write(f"localworker_exporter: {name}: {err}\n")
        return None, 0.0
    except Exception as err:  # noqa: BLE001
        sys.stderr.write(f"localworker_exporter: {name}: error {type(err).__name__}\n")
        return None, 0.0
    return families, time.monotonic() - started


def build_text(args, now):
    targets = [("llama", scrape_llama, (args.llama_url, args.llama_key_file, args.timeout))]
    if args.dispatcher_enabled:
        targets.append(("dispatcher", scrape_dispatcher,
                        (args.dispatcher_url, args.dispatcher_key_file, args.timeout)))
    results = [(name, *run_target(name, func, *fargs)) for name, func, fargs in targets]

    success = [(f'{{target="{name}"}}', "1" if fams is not None else "0") for name, fams, _ in results]
    durations = [(f'{{target="{name}"}}', f"{dur:.6f}") for name, fams, dur in results if fams is not None]

    out = Output()
    out.add_family(gauge_family(
        "localworker_scrape_success",
        "1 when the last scrape of the target worked, 0 when it failed.", success))
    if durations:
        out.add_family(gauge_family(
            "localworker_scrape_duration_seconds",
            "Seconds the last successful scrape of the target took.", durations))
    out.add_family(gauge_family(
        "localworker_exporter_run_timestamp_seconds",
        "Unix time of the last run of the local worker exporter.", [("", str(int(now)))]))
    for _name, fams, _dur in results:
        for fam in fams or []:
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
    parser = argparse.ArgumentParser(description="Write the local worker metrics as a node_exporter textfile.")
    parser.add_argument("--llama-url", type=_url, default=DEFAULT_LLAMA_URL,
                        help="llama.cpp server (default %(default)s)")
    parser.add_argument("--llama-key-file", required=True,
                        help="file with the llama.cpp API key on one line")
    parser.add_argument("--dispatcher-url", type=_url, default=None,
                        help=f"dispatcher (default {DEFAULT_DISPATCHER_URL}); the dispatcher is skipped "
                             "unless this or --dispatcher-key-file is given")
    parser.add_argument("--dispatcher-key-file", default=None,
                        help="file with the dispatcher API key on one line")
    parser.add_argument("--out", default=DEFAULT_OUT, help="output file (default %(default)s)")
    parser.add_argument("--timeout", type=_positive, default=DEFAULT_TIMEOUT,
                        help="seconds allowed per target (default %(default)s)")
    args = parser.parse_args(argv)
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
        sys.stderr.write(f"localworker_exporter: cannot write {args.out}: {err.strerror or type(err).__name__}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
