"""Tests for axiworker_exporter.py (standard library only).

Run (from this directory; -I keeps the current directory off sys.path):

    /usr/bin/python3 -I test_axiworker_exporter.py -v
    /usr/bin/python3 -I -m unittest discover -v -s . -p 'test_axiworker_exporter.py'

(`-m unittest test_axiworker_exporter` does not work under -I: it needs the current directory on
sys.path, which -I removes on purpose. `discover -s .` adds the start directory explicitly.)

The exporter is run as a real subprocess against fake llama.cpp and dispatcher HTTP servers
(threads, Bearer check), so stdout, stderr, the exit status and the output file are the real ones.
The single `promtool check metrics` assertion is skipped when /usr/local/bin/promtool is absent.
The vLLM and SGLang tests come in two kinds:
- testdata/vllm_metrics_live.txt and sglang_metrics_live.txt: CAPTURED from a live vLLM 0.35.0 and SGLang 1.0.0 (2026-12-09, under load, not edited);
- testdata/trtllm_metrics_live.txt: CAPTURED from a live TensorRT-LLM 1.3.0 (trtllm-serve, container, 2026-12-11, taken 1.5 s into a load of ten requests, not edited);
- testdata/*_constructed.txt: text written from the documented names with several engine indexes / ranks, only to test the
  summing across them (one GPU cannot produce that). They are not captures.
"""

import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.dont_write_bytecode = True  # keep __pycache__ out of the source directory

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "axiworker_exporter.py")
TESTDATA = os.path.join(HERE, "testdata")
PROMTOOL = "/usr/local/bin/promtool"

LLAMA_KEY = "llama-secret-KEY-7f3a91c0d2"
DISPATCHER_KEY = "disp-secret-KEY-c5d2e8b417"


def read_testdata(name):
    with open(os.path.join(TESTDATA, name), "r", encoding="utf-8") as handle:
        return handle.read()


VLLM_BODY = read_testdata("vllm_metrics_constructed.txt")
VLLM_LIVE = read_testdata("vllm_metrics_live.txt")
SGLANG_LIVE = read_testdata("sglang_metrics_live.txt")
TRTLLM_LIVE = read_testdata("trtllm_metrics_live.txt")
SGLANG_BODY = read_testdata("sglang_metrics_constructed.txt")
LEGACY_OUTPUT = read_testdata("llamacpp_legacy_output.prom")
DISPATCHER_BODY = read_testdata("dispatcher_metrics_sample.txt")
LLAMA_BODY = read_testdata("llama_metrics_sample.txt")
SLOTS = [
    {"id": 0, "n_ctx": 16384, "is_processing": True, "params": {"seed": 1}},
    {"id": 1, "n_ctx": 8192, "is_processing": False},
]


def load_module():
    spec = importlib.util.spec_from_file_location("axiworker_exporter_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeServer:
    """HTTP server in a thread. routes: path -> bytes | str | (status, content_type, body) | callable(handler)."""

    def __init__(self, routes, key=None):
        self.routes = routes
        self.key = key
        self.requests = []  # (path, authorization header or None)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                auth = self.headers.get("Authorization")
                outer.requests.append((self.path, auth))
                route = outer.routes.get(self.path)
                if route is None:
                    return self._send(404, "text/plain", b"not found")
                if outer.key is not None and auth != "Bearer " + outer.key:
                    # a careless server that echoes what it received
                    return self._send(401, "text/plain", ("unauthorized: " + str(auth)).encode())
                if callable(route):
                    return route(self)
                if isinstance(route, tuple):
                    status, ctype, body = route
                else:
                    status, ctype, body = 200, "text/plain; version=0.0.4", route
                if isinstance(body, str):
                    body = body.encode()
                return self._send(status, ctype, body)

            def _send(self, status, ctype, body, extra=None):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for name, value in (extra or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            block_on_close = False

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def llama_routes(metrics=LLAMA_BODY, slots=SLOTS):
    return {"/metrics": metrics, "/slots": (200, "application/json", json.dumps(slots))}


def closed_port_url():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return "http://127.0.0.1:%d" % port


NAME_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)")


def parse_prom(text):
    """Returns (series: {'name{labels}': value}, help names, type names). Fails on a duplicate."""
    series, helps, types = {}, [], []
    for line in text.splitlines():
        if not line:
            continue
        if line.startswith("# HELP "):
            helps.append(line.split()[2])
        elif line.startswith("# TYPE "):
            types.append(line.split()[2])
        elif line.startswith("#"):
            continue
        else:
            key, _, value = line.rpartition(" ")
            if key in series:
                raise AssertionError("duplicate series " + key)
            series[key] = value
    return series, helps, types


class ExporterCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lwexp-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.textfile_dir = os.path.join(self.tmp, "textfile")
        os.mkdir(self.textfile_dir)
        self.out = os.path.join(self.textfile_dir, "axiworker.prom")
        self.llama_key_file = self.write_key("llama.key", LLAMA_KEY)
        self.dispatcher_key_file = self.write_key("dispatcher.key", DISPATCHER_KEY)
        self.servers = []

    def write_key(self, name, key):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(key + "\n")
        os.chmod(path, 0o600)
        return path

    def server(self, routes, key=None):
        srv = FakeServer(routes, key)
        self.servers.append(srv)
        self.addCleanup(srv.close)
        return srv

    def run_exporter(self, *extra, llama=None, dispatcher=None, dispatcher_key_file=None, out=None, timeout="4"):
        cmd = [sys.executable, "-I", SCRIPT, "--out", out or self.out, "--timeout", timeout,
               "--llama-key-file", self.llama_key_file]
        if llama is not None:
            cmd += ["--llama-url", llama]
        if dispatcher is not None:
            cmd += ["--dispatcher-url", dispatcher]
        if dispatcher_key_file is not None:
            cmd += ["--dispatcher-key-file", dispatcher_key_file]
        cmd += list(extra)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)

    def read_out(self):
        with open(self.out, "r", encoding="utf-8") as handle:
            return handle.read()

    def assert_clean(self, proc, *secrets):
        text = self.read_out() if os.path.exists(self.out) else ""
        for secret in secrets or (LLAMA_KEY, DISPATCHER_KEY):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, proc.stdout)
            self.assertNotIn(secret, proc.stderr)

    def assert_valid_exposition(self, text):
        series, helps, types = parse_prom(text)  # fails on a duplicate series
        self.assertEqual(len(helps), len(set(helps)), "duplicate HELP")
        self.assertEqual(len(types), len(set(types)), "duplicate TYPE")
        for line in text.splitlines():
            if line and not line.startswith("#"):
                self.assertNotIn(":", NAME_RE.match(line).group(1), line)
            m = re.match(r"^# (?:HELP|TYPE) (\S+)", line)
            if m:
                self.assertNotIn(":", m.group(1), line)
        self.assertTrue(text.endswith("\n"))
        return series

    def promtool(self, path):
        if not os.path.exists(PROMTOOL):
            self.skipTest("promtool not installed")
        with open(path, "rb") as handle:
            return subprocess.run([PROMTOOL, "check", "metrics"], stdin=handle, capture_output=True,
                                  text=True, timeout=60, check=False)


class TestBothOk(ExporterCase):
    def setUp(self):
        super().setUp()
        self.llama = self.server(llama_routes(), key=LLAMA_KEY)
        self.dispatcher = self.server({"/metrics": DISPATCHER_BODY}, key=DISPATCHER_KEY)

    def run_both(self):
        before = time.time()
        proc = self.run_exporter(llama=self.llama.url, dispatcher=self.dispatcher.url,
                                 dispatcher_key_file=self.dispatcher_key_file)
        return proc, before, time.time()

    def test_both_ok(self):
        proc, before, after = self.run_both()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        text = self.read_out()
        series = self.assert_valid_exposition(text)

        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "1")
        self.assertEqual(series['axiworker_scrape_success{target="dispatcher"}'], "1")
        self.assertGreaterEqual(float(series['axiworker_scrape_duration_seconds{target="llama"}']), 0)
        self.assertGreaterEqual(float(series['axiworker_scrape_duration_seconds{target="dispatcher"}']), 0)
        stamp = int(series["axiworker_exporter_run_timestamp_seconds"])
        self.assertTrue(int(before) <= stamp <= int(after) + 1, stamp)
        for family in ("axiworker_scrape_success", "axiworker_scrape_duration_seconds",
                       "axiworker_exporter_run_timestamp_seconds"):
            self.assertIn(f"# TYPE {family} gauge", text)
            self.assertIn(f"# HELP {family} ", text)

        # dispatcher: every line verbatim
        lines = set(text.splitlines())
        for line in DISPATCHER_BODY.splitlines():
            if line.strip():
                self.assertIn(line, lines)

        # llama.cpp renamed
        self.assertEqual(series["axiworker_llamacpp_prompt_tokens_total"], "3585")
        self.assertEqual(series["axiworker_llamacpp_requests_processing"], "0")
        self.assertIn("# HELP axiworker_llamacpp_prompt_tokens_total Number of prompt tokens processed, "
                      "excluding cached tokens", lines)
        self.assertIn("# TYPE axiworker_llamacpp_prompt_tokens_total counter", lines)
        self.assertNotIn("llamacpp:", text)
        for name in ("prompt_tokens_cached_total", "prompt_seconds_total", "tokens_predicted_total",
                     "tokens_predicted_seconds_total", "n_decode_total", "n_tokens_max",
                     "spec_decode_num_draft_tokens_total", "prompt_tokens_seconds",
                     "predicted_tokens_seconds", "requests_deferred", "n_busy_slots_per_decode"):
            self.assertIn("axiworker_llamacpp_" + name, series)
        # a counter without _total is really a gauge
        self.assertIn("# TYPE axiworker_llamacpp_n_tokens_max gauge", lines)

        # slots
        self.assertEqual(series['axiworker_llama_slot_processing{slot="0"}'], "1")
        self.assertEqual(series['axiworker_llama_slot_processing{slot="1"}'], "0")
        self.assertEqual(series['axiworker_llama_slot_context_tokens{slot="0"}'], "16384")
        self.assertEqual(series['axiworker_llama_slot_context_tokens{slot="1"}'], "8192")
        self.assertIn("# TYPE axiworker_llama_slot_processing gauge", lines)
        self.assertIn("# TYPE axiworker_llama_slot_context_tokens gauge", lines)

        # the keys were used, as Bearer
        self.assertIn(("/metrics", "Bearer " + LLAMA_KEY), self.llama.requests)
        self.assertIn(("/slots", "Bearer " + LLAMA_KEY), self.llama.requests)
        self.assertIn(("/metrics", "Bearer " + DISPATCHER_KEY), self.dispatcher.requests)
        self.assert_clean(proc)

    def test_no_colon_anywhere_and_family_rules(self):
        proc, _, _ = self.run_both()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.read_out()
        for line in text.splitlines():
            if line.startswith("# HELP") or line.startswith("# TYPE"):
                self.assertNotIn(":", line.split()[2])
            elif line:
                self.assertNotIn(":", NAME_RE.match(line).group(1))
        self.assertNotRegex(text, r"(?m)^(?:# (?:HELP|TYPE) )?llamacpp:")

    def test_promtool_check_metrics(self):
        proc, _, _ = self.run_both()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = self.promtool(self.out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_file_mode_and_no_tmp_left(self):
        proc, _, _ = self.run_both()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.stat(self.out).st_mode & 0o7777, 0o644)
        self.assertEqual(os.listdir(self.textfile_dir), ["axiworker.prom"])

    def test_atomic_replace_of_existing_file_and_stale_tmp(self):
        with open(self.out, "w", encoding="utf-8") as handle:
            handle.write("old_metric 1\n")
        with open(self.out + ".tmp", "w", encoding="utf-8") as handle:
            handle.write("junk")
        inode_before = os.stat(self.out).st_ino
        proc, _, _ = self.run_both()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("old_metric", self.read_out())
        self.assertEqual(os.listdir(self.textfile_dir), ["axiworker.prom"])
        self.assertNotEqual(os.stat(self.out).st_ino, inode_before)  # replaced, not rewritten in place

    def test_dispatcher_url_alone_sends_no_key(self):
        open_dispatcher = self.server({"/metrics": DISPATCHER_BODY}, key=None)
        proc = self.run_exporter(llama=self.llama.url, dispatcher=open_dispatcher.url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['axiworker_scrape_success{target="dispatcher"}'], "1")
        self.assertEqual(open_dispatcher.requests, [("/metrics", None)])


class TestFailures(ExporterCase):
    def test_dispatcher_down_connection_refused(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url, dispatcher=closed_port_url(),
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['axiworker_scrape_success{target="dispatcher"}'], "0")
        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "1")
        self.assertNotIn('axiworker_scrape_duration_seconds{target="dispatcher"}', series)
        self.assertFalse([k for k in series if k.startswith("dispatcher_")])
        self.assertEqual(series["axiworker_llamacpp_prompt_tokens_total"], "3585")
        self.assertIn('axiworker_llama_slot_processing{slot="0"}', series)
        self.assert_clean(proc)

    def test_dispatcher_bad_answers(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        cases = {
            "http 500": (500, "text/plain", "boom"),
            "html body": (200, "text/html", "<html><body>hello</body></html>"),
            "json body": (200, "application/json", '{"error": "x"}'),
            "empty body": (200, "text/plain", ""),
            "bad sample": (200, "text/plain", "# TYPE x gauge\nx notanumber\n"),
        }
        for label, route in cases.items():
            with self.subTest(label):
                dispatcher = self.server({"/metrics": route}, key=DISPATCHER_KEY)
                proc = self.run_exporter(llama=llama.url, dispatcher=dispatcher.url,
                                         dispatcher_key_file=self.dispatcher_key_file)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                series = self.assert_valid_exposition(self.read_out())
                self.assertEqual(series['axiworker_scrape_success{target="dispatcher"}'], "0")
                self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "1")
                self.assertFalse([k for k in series if k.startswith("dispatcher_")])
                self.assert_clean(proc)

    def test_dispatcher_wrong_key_401(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        dispatcher = self.server({"/metrics": DISPATCHER_BODY}, key="some-other-key")
        proc = self.run_exporter(llama=llama.url, dispatcher=dispatcher.url,
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['axiworker_scrape_success{target="dispatcher"}'], "0")
        self.assertIn("HTTP 401", proc.stderr)
        # the 401 body of this fake server echoes the key it received: it must not be logged
        self.assert_clean(proc)

    def test_llama_401(self):
        llama = self.server(llama_routes(), key="a-different-key")
        dispatcher = self.server({"/metrics": DISPATCHER_BODY}, key=DISPATCHER_KEY)
        proc = self.run_exporter(llama=llama.url, dispatcher=dispatcher.url,
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.read_out()
        series = self.assert_valid_exposition(text)
        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(series['axiworker_scrape_success{target="dispatcher"}'], "1")
        self.assertNotIn('axiworker_scrape_duration_seconds{target="llama"}', series)
        self.assertNotIn("axiworker_llamacpp", text)
        self.assertNotIn("axiworker_llama_slot", text)
        self.assertEqual(series['dispatcher_upstream_up{queue="LIGHT"}'], "1")
        self.assertIn("HTTP 401", proc.stderr)
        self.assert_clean(proc)

    def test_llama_down_and_dispatcher_down(self):
        proc = self.run_exporter(llama=closed_port_url(), dispatcher=closed_port_url(),
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(series['axiworker_scrape_success{target="dispatcher"}'], "0")
        self.assertIn("axiworker_exporter_run_timestamp_seconds", series)
        self.assertEqual(len(series), 3 + 2)  # + axiworker_engine_info and axiworker_engine_up (0)
        self.assertEqual(series["axiworker_engine_up"], "0")
        result = self.promtool(self.out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_llama_slots_failure_fails_the_target(self):
        routes = llama_routes()
        routes["/slots"] = (500, "text/plain", "no slots")
        llama = self.server(routes, key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.read_out()
        series = self.assert_valid_exposition(text)
        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "0")
        self.assertNotIn("axiworker_llamacpp", text)

    def test_llama_bad_bodies(self):
        cases = {
            "metrics is json": llama_routes(metrics='{"a": 1}'),
            "no llamacpp metrics": llama_routes(metrics="# TYPE foo gauge\nfoo 1\n"),
            "slots not json": {"/metrics": LLAMA_BODY, "/slots": (200, "text/plain", "nope")},
            "slots not a list": {"/metrics": LLAMA_BODY, "/slots": (200, "application/json", '{"id": 0}')},
            "slot without fields": llama_routes(slots=[{"id": 0}]),
        }
        for label, routes in cases.items():
            with self.subTest(label):
                llama = self.server(routes, key=LLAMA_KEY)
                proc = self.run_exporter(llama=llama.url)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                series = self.assert_valid_exposition(self.read_out())
                self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "0")
                self.assertEqual(len(series), 2 + 2)  # + axiworker_engine_info and axiworker_engine_up (0)
                self.assertEqual(series["axiworker_engine_up"], "0")

    def test_key_file_missing_or_empty(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        empty = self.write_key("empty.key", "")
        for label, path in (("missing", os.path.join(self.tmp, "nope.key")), ("empty", empty)):
            with self.subTest(label):
                cmd = [sys.executable, "-I", SCRIPT, "--out", self.out, "--llama-url", llama.url,
                       "--llama-key-file", path]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                series = self.assert_valid_exposition(self.read_out())
                self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(llama.requests, [])  # no request without a key

    def test_timeout(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def hang(handler):
            release.wait(10)

        routes = llama_routes()
        routes["/metrics"] = hang
        llama = self.server(routes, key=LLAMA_KEY)
        dispatcher = self.server({"/metrics": DISPATCHER_BODY}, key=DISPATCHER_KEY)
        started = time.monotonic()
        proc = self.run_exporter(llama=llama.url, dispatcher=dispatcher.url,
                                 dispatcher_key_file=self.dispatcher_key_file, timeout="1")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 6)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(series['axiworker_scrape_success{target="dispatcher"}'], "1")
        self.assertIn("timeout", proc.stderr)

    def test_redirect_is_not_followed(self):
        elsewhere = self.server({"/metrics": DISPATCHER_BODY, "/slots": "[]"}, key=None)

        def redirect(handler):
            handler._send(302, "text/plain", b"", {"Location": elsewhere.url + handler.path})

        llama = self.server({"/metrics": redirect, "/slots": redirect}, key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(elsewhere.requests, [])  # the key never left for another URL

    def test_output_cannot_be_written_exits_1(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url, out=os.path.join(self.tmp, "missing-dir", "axiworker.prom"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("cannot write", proc.stderr)
        self.assert_clean(proc)

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_read_only_directory_exits_1_and_leaves_no_tmp(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        os.chmod(self.textfile_dir, 0o500)
        self.addCleanup(os.chmod, self.textfile_dir, 0o700)
        proc = self.run_exporter(llama=llama.url)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(os.listdir(self.textfile_dir), [])


class TestNoDispatcher(ExporterCase):
    def test_no_dispatcher_configured(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        text = self.read_out()
        series = self.assert_valid_exposition(text)
        self.assertNotIn("dispatcher", text)
        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "1")
        self.assertIn('axiworker_scrape_duration_seconds{target="llama"}', series)
        self.assertEqual(series["axiworker_llamacpp_prompt_tokens_total"], "3585")
        result = self.promtool(self.out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_clean(proc)


class TestExpositionRules(ExporterCase):
    """Duplicates and name clashes in a target body never reach the output."""

    def test_duplicate_help_type_series_and_name_clash(self):
        body = (
            "# HELP dispatcher_x_total First.\n"
            "# TYPE dispatcher_x_total counter\n"
            'dispatcher_x_total{queue="A"} 1\n'
            'dispatcher_x_total{queue="A"} 2\n'
            "# HELP dispatcher_x_total Second.\n"
            "# TYPE dispatcher_x_total counter\n"
            'dispatcher_x_total{queue="B"} 3\n'
            "# HELP axiworker_scrape_success Imposter.\n"
            "# TYPE axiworker_scrape_success gauge\n"
            'axiworker_scrape_success{target="llama"} 5\n'
            "# HELP dispatcher_wait_seconds Wait time.\n"
            "# TYPE dispatcher_wait_seconds histogram\n"
            'dispatcher_wait_seconds_bucket{le="1"} 1\n'
            'dispatcher_wait_seconds_bucket{le="+Inf"} 2\n'
            "dispatcher_wait_seconds_sum 1.5\n"
            "dispatcher_wait_seconds_count 2\n"
        )
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        dispatcher = self.server({"/metrics": body}, key=DISPATCHER_KEY)
        proc = self.run_exporter(llama=llama.url, dispatcher=dispatcher.url,
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.read_out()
        series = self.assert_valid_exposition(text)
        self.assertEqual(series['dispatcher_x_total{queue="A"}'], "1")
        self.assertEqual(series['dispatcher_x_total{queue="B"}'], "3")
        self.assertEqual(series['axiworker_scrape_success{target="llama"}'], "1")
        self.assertNotIn("Imposter", text)
        self.assertEqual(series['dispatcher_wait_seconds_bucket{le="+Inf"}'], "2")
        result = self.promtool(self.out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_label_value_with_spaces_and_braces_is_copied_verbatim(self):
        body = '# TYPE dispatcher_y gauge\ndispatcher_y{client="a } b 1"} 7 1700000000\n'
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        dispatcher = self.server({"/metrics": body}, key=DISPATCHER_KEY)
        proc = self.run_exporter(llama=llama.url, dispatcher=dispatcher.url,
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('dispatcher_y{client="a } b 1"} 7 1700000000', self.read_out().splitlines())


class TestEngineAdapters(ExporterCase):
    """vLLM, SGLang and generic: recorded text constructed from the documentation (testdata/*_sample.txt), fake servers only."""

    def run_engine(self, engine, url, key_file=None, env=None, extra=()):
        cmd = [sys.executable, "-I", SCRIPT, "--out", self.out, "--timeout", "4", "--engine", engine, "--engine-url", url]
        if key_file:
            cmd += ["--engine-key-file", key_file]
        cmd += list(extra)
        full_env = {k: v for k, v in os.environ.items() if k != "AXIWORKER_ENGINE"}
        full_env.update(env or {})
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False, env=full_env)

    def check_output(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.read_out()
        series = self.assert_valid_exposition(text)
        result = self.promtool(self.out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return text, series

    def test_vllm(self):
        srv = self.server({"/metrics": VLLM_BODY}, key=None)
        proc = self.run_engine("vllm", srv.url)
        text, series = self.check_output(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(series['axiworker_scrape_success{target="engine"}'], "1")
        self.assertEqual(series['axiworker_engine_info{engine="vllm"}'], "1")
        self.assertEqual(series["axiworker_engine_up"], "1")
        self.assertEqual(series["axiworker_engine_requests_running"], "3")      # 2 + 1 (summed over the engines)
        self.assertEqual(series["axiworker_engine_requests_waiting"], "3")      # 3 + 0
        self.assertEqual(series["axiworker_engine_prompt_tokens_total"], "1234")
        self.assertEqual(series["axiworker_engine_generation_tokens_total"], "600")
        self.assertEqual(series["axiworker_engine_kv_cache_usage_ratio"], "0.5")  # the largest, not the sum
        self.assertEqual(series["axiworker_engine_request_e2e_seconds_sum"], "30")
        self.assertEqual(series["axiworker_engine_request_e2e_seconds_count"], "12")
        self.assertIn("# TYPE axiworker_engine_request_e2e_seconds summary", text)
        self.assertIn("# TYPE axiworker_engine_prompt_tokens_total counter", text)
        self.assertNotIn("vllm", text.replace('engine="vllm"', ""))   # no engine-named series, no colon
        self.assertNotIn("axiworker_llamacpp", text)
        self.assertEqual(srv.requests, [("/metrics", None)])

    def test_vllm_live_capture(self):
        srv = self.server({"/metrics": VLLM_LIVE}, key=None)
        proc = self.run_engine("vllm", srv.url)
        _text, series = self.check_output(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(series["axiworker_engine_up"], "1")
        self.assertEqual(series["axiworker_engine_requests_running"], "6")
        self.assertEqual(series["axiworker_engine_requests_waiting"], "0")
        self.assertEqual(series["axiworker_engine_prompt_tokens_total"], "108")
        self.assertEqual(series["axiworker_engine_generation_tokens_total"], "547")
        self.assertAlmostEqual(float(series["axiworker_engine_kv_cache_usage_ratio"]), 0.0327, places=3)
        self.assertEqual(series["axiworker_engine_request_e2e_seconds_count"], "0")

    def test_sglang_live_capture(self):
        srv = self.server({"/metrics": SGLANG_LIVE}, key=None)
        proc = self.run_engine("sglang", srv.url)
        _text, series = self.check_output(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(series["axiworker_engine_up"], "1")
        self.assertEqual(series["axiworker_engine_requests_running"], "6")
        self.assertEqual(series["axiworker_engine_requests_waiting"], "0")
        self.assertEqual(series["axiworker_engine_prompt_tokens_total"], "6")
        self.assertEqual(series["axiworker_engine_generation_tokens_total"], "8")
        self.assertEqual(series["axiworker_engine_kv_cache_usage_ratio"], "0.07")
        self.assertEqual(series["axiworker_engine_request_e2e_seconds_count"], "1")

    def test_trtllm_live_capture(self):
        srv = self.server({"/prometheus/metrics": TRTLLM_LIVE}, key=None)
        proc = self.run_engine("trtllm", srv.url)
        text, series = self.check_output(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(series['axiworker_engine_info{engine="trtllm"}'], "1")
        self.assertEqual(series["axiworker_engine_up"], "1")
        self.assertEqual(series["axiworker_engine_prompt_tokens_total"], "48")
        self.assertEqual(series["axiworker_engine_generation_tokens_total"], "77")
        self.assertEqual(series["axiworker_engine_request_e2e_seconds_count"], "2")
        self.assertAlmostEqual(float(series["axiworker_engine_request_e2e_seconds_sum"]), 1.4558, places=3)
        # TensorRT-LLM 1.3.0 has no running, waiting or KV cache gauge: the series are left out, never made up
        for name in ("requests_running", "requests_waiting", "kv_cache_usage_ratio"):
            self.assertNotIn("axiworker_engine_" + name, series)
        self.assertNotIn("trtllm", text.replace('engine="trtllm"', ""))
        self.assertEqual(srv.requests, [("/prometheus/metrics", None)])   # not /metrics: that is a JSON list there

    def test_trtllm_a_body_of_another_engine_is_refused(self):
        srv = self.server({"/prometheus/metrics": VLLM_BODY}, key=None)
        proc = self.run_engine("trtllm", srv.url)
        _text, series = self.check_output(proc)
        self.assertEqual(series['axiworker_scrape_success{target="engine"}'], "0")
        self.assertEqual(series["axiworker_engine_up"], "0")

    def test_vllm_key_is_sent_as_bearer(self):
        srv = self.server({"/metrics": VLLM_BODY}, key=LLAMA_KEY)
        proc = self.run_engine("vllm", srv.url, key_file=self.llama_key_file)
        _text, series = self.check_output(proc)
        self.assertEqual(series["axiworker_engine_up"], "1")
        self.assertEqual(srv.requests, [("/metrics", "Bearer " + LLAMA_KEY)])
        self.assert_clean(proc, LLAMA_KEY)

    def test_sglang(self):
        srv = self.server({"/metrics": SGLANG_BODY}, key=None)
        proc = self.run_engine("sglang", srv.url)
        text, series = self.check_output(proc)
        self.assertEqual(series['axiworker_engine_info{engine="sglang"}'], "1")
        self.assertEqual(series["axiworker_engine_up"], "1")
        self.assertEqual(series["axiworker_engine_requests_running"], "4")      # both ranks say 4: the largest, not 8
        self.assertEqual(series["axiworker_engine_requests_waiting"], "7")
        self.assertEqual(series["axiworker_engine_prompt_tokens_total"], "2500")  # summed over is_streaming
        self.assertEqual(series["axiworker_engine_generation_tokens_total"], "1000")
        self.assertEqual(series["axiworker_engine_kv_cache_usage_ratio"], "0.75")
        self.assertEqual(series["axiworker_engine_request_e2e_seconds_sum"], "18")
        self.assertEqual(series["axiworker_engine_request_e2e_seconds_count"], "5")
        self.assertNotIn("sglang", text.replace('engine="sglang"', ""))

    def test_generic_probe(self):
        srv = self.server({"/v1/models": (200, "application/json", '{"data": []}')}, key=None)
        proc = self.run_engine("generic", srv.url)
        _text, series = self.check_output(proc)
        self.assertEqual(series['axiworker_scrape_success{target="engine"}'], "1")
        self.assertEqual(series['axiworker_engine_info{engine="generic"}'], "1")
        self.assertEqual(series["axiworker_engine_up"], "1")
        self.assertGreaterEqual(float(series["axiworker_engine_probe_seconds"]), 0)
        engine_names = sorted(k for k in series if k.startswith("axiworker_engine_"))
        self.assertEqual(engine_names, ['axiworker_engine_info{engine="generic"}', "axiworker_engine_probe_seconds",
                                        "axiworker_engine_up"])
        self.assertEqual(srv.requests, [("/v1/models", None)])

    def test_generic_probe_failure(self):
        srv = self.server({"/v1/models": (503, "text/plain", "loading")}, key=None)
        proc = self.run_engine("generic", srv.url)
        _text, series = self.check_output(proc)
        self.assertEqual(series['axiworker_scrape_success{target="engine"}'], "0")
        self.assertEqual(series["axiworker_engine_up"], "0")
        self.assertNotIn("axiworker_engine_probe_seconds", series)
        self.assertIn("HTTP 503", proc.stderr)

    def test_failures_give_up_zero_and_no_engine_series(self):
        cases = {
            "down": (closed_port_url(), "vllm"),
            "llama body for vllm": (self.server({"/metrics": LLAMA_BODY}).url, "vllm"),
            "vllm body for sglang": (self.server({"/metrics": VLLM_BODY}).url, "sglang"),
            "not metrics": (self.server({"/metrics": "<html>hi</html>"}).url, "sglang"),
            "http 500": (self.server({"/metrics": (500, "text/plain", "x")}).url, "vllm"),
        }
        for label, (url, engine) in cases.items():
            with self.subTest(label):
                proc = self.run_engine(engine, url)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                series = self.assert_valid_exposition(self.read_out())
                self.assertEqual(series['axiworker_scrape_success{target="engine"}'], "0")
                self.assertEqual(sorted(series), [
                    'axiworker_engine_info{engine="%s"}' % engine, "axiworker_engine_up",
                    "axiworker_exporter_run_timestamp_seconds", 'axiworker_scrape_success{target="engine"}'])
                self.assertEqual(series["axiworker_engine_up"], "0")

    def test_missing_series_are_left_out_not_made_up(self):
        body = ("# TYPE vllm:num_requests_running gauge\n"
                'vllm:num_requests_running{engine="0"} 1.0\n'
                "# TYPE vllm:kv_cache_usage_perc gauge\n"
                'vllm:kv_cache_usage_perc{engine="0"} NaN\n'
                "# TYPE vllm:e2e_request_latency_seconds histogram\n"
                'vllm:e2e_request_latency_seconds_sum{engine="0"} 3.0\n')   # a sum without a count: not written
        srv = self.server({"/metrics": body})
        proc = self.run_engine("vllm", srv.url)
        _text, series = self.check_output(proc)
        self.assertEqual(series["axiworker_engine_requests_running"], "1")
        for name in ("requests_waiting", "prompt_tokens_total", "generation_tokens_total", "kv_cache_usage_ratio",
                     "request_e2e_seconds_sum", "request_e2e_seconds_count"):
            self.assertNotIn("axiworker_engine_" + name, series)

    def test_engine_from_environment_and_bad_values(self):
        srv = self.server({"/metrics": SGLANG_BODY})
        cmd = [sys.executable, "-I", SCRIPT, "--out", self.out, "--engine-url", srv.url]
        env = {k: v for k, v in os.environ.items()}
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env={**env, "AXIWORKER_ENGINE": "sglang"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('axiworker_engine_info{engine="sglang"} 1', self.read_out())
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env={**env, "AXIWORKER_ENGINE": "bogus"})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid choice", proc.stderr)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env={**{k: v for k, v in env.items() if k != "AXIWORKER_ENGINE"}})
        self.assertEqual(proc.returncode, 2)   # llamacpp is the default and needs its key file
        self.assertIn("--engine-key-file", proc.stderr)

    def test_llamacpp_fills_the_normalized_series_too(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url)
        text, series = self.check_output(proc)
        self.assertEqual(series['axiworker_engine_info{engine="llamacpp"}'], "1")
        self.assertEqual(series["axiworker_engine_up"], "1")
        self.assertEqual(series["axiworker_engine_requests_running"], "0")
        self.assertEqual(series["axiworker_engine_requests_waiting"], "0")
        self.assertEqual(series["axiworker_engine_prompt_tokens_total"], "3585")
        self.assertEqual(series["axiworker_engine_generation_tokens_total"], "2179")
        for name in ("kv_cache_usage_ratio", "request_e2e_seconds_sum"):   # llama.cpp has no such metric: not made up
            self.assertNotIn("axiworker_engine_" + name, series)

    def test_llamacpp_output_is_the_old_output_plus_lines_at_the_end(self):
        """The text before the normalized block equals what the exporter wrote before engines existed (recorded from the
        previous version with the same inputs, durations 0 and the run time fixed)."""
        mod = load_module()
        slots = json.dumps(SLOTS).encode()

        def fake_get(url, key, deadline):
            if url.endswith("/slots"):
                return slots
            return LLAMA_BODY.encode() if ":8091" in url else DISPATCHER_BODY.encode()

        mod.http_get = fake_get
        mod.read_key = lambda path: "k"
        mod.time = type("T", (), {"monotonic": staticmethod(lambda: 0.0), "time": staticmethod(time.time)})
        args = mod.parse_args(["--engine-url", "http://x:8091", "--engine-key-file", "k", "--dispatcher-url", "http://x:8090"])
        text = mod.build_text(args, 1700000000)
        self.assertTrue(text.startswith(LEGACY_OUTPUT))
        tail = text[len(LEGACY_OUTPUT):]
        self.assertTrue(tail.startswith("# HELP axiworker_engine_info"), tail[:80])
        self.assertNotIn("dispatcher", tail)


class TestAdapterUnits(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_registry_and_defaults(self):
        self.assertEqual(sorted(self.mod.ENGINE_ADAPTERS), ["generic", "llamacpp", "sglang", "trtllm", "vllm"])
        self.assertEqual(self.mod.DEFAULT_ENGINE, "llamacpp")
        self.assertTrue(self.mod.ENGINE_ADAPTERS["llamacpp"].key_required)
        for name in ("vllm", "sglang", "trtllm", "generic"):
            self.assertFalse(self.mod.ENGINE_ADAPTERS[name].key_required)

    def test_every_mapped_key_is_a_normalized_series(self):
        for adapter in self.mod.ENGINE_ADAPTERS.values():
            for key in adapter.mapping:
                self.assertTrue(key in self.mod.NORMALIZED or key == "e2e", (adapter.name, key))

    def test_mapping_of_the_recorded_samples(self):
        for engine, body, expect in (
            ("vllm", VLLM_BODY, {"requests_running": 3, "kv_cache_usage": 0.5, "e2e_sum": 30, "e2e_count": 12}),
            ("sglang", SGLANG_BODY, {"requests_waiting": 7, "kv_cache_usage": 0.75, "e2e_sum": 18, "e2e_count": 5}),
            ("llamacpp", LLAMA_BODY, {"requests_running": 0, "prompt_tokens": 3585, "generation_tokens": 2179}),
        ):
            with self.subTest(engine):
                families = self.mod.parse_exposition(body)
                norm = self.mod.map_engine_metrics(families, self.mod.ENGINE_ADAPTERS[engine].mapping)
                for key, value in expect.items():
                    self.assertEqual(norm[key], value)

    def test_engine_families_are_valid_and_unique(self):
        fams = self.mod.engine_families("vllm", {"requests_running": 1.0, "e2e_sum": 2.5, "e2e_count": 2.0}, True)
        out = self.mod.Output()
        for fam in fams:
            self.assertTrue(out.add_family(fam))
        self.assertIn("axiworker_engine_request_e2e_seconds_sum 2.5", out.lines)
        self.assertIn("axiworker_engine_request_e2e_seconds_count 2", out.lines)
        self.assertIn('axiworker_engine_info{engine="vllm"} 1', out.lines)
        down = self.mod.engine_families("vllm", None, False)
        self.assertEqual(len(down), 2)


class TestParser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_sample_file_roundtrips(self):
        families = self.mod.parse_exposition(DISPATCHER_BODY)
        out = self.mod.Output()
        for fam in families:
            self.assertTrue(out.add_family(fam))
        self.assertEqual(out.lines, [ln for ln in DISPATCHER_BODY.splitlines() if ln.strip()])

    def test_rejects_garbage(self):
        for body in ("", "hello world\n", "<html>\n", "x{a=\"b\" 1\n", "x 1_000\n", "# TYPE x bogus\nx 1\n",
                     "x 1\u0000\n", "just a comment\n# HELP x y\n"):
            with self.subTest(body=body):
                with self.assertRaises(self.mod.ParseError):
                    self.mod.parse_exposition(body)

    def test_llama_rename_and_retype(self):
        fams = self.mod.convert_llama_families(self.mod.parse_exposition(
            "# HELP llamacpp:a_total A\n# TYPE llamacpp:a_total counter\nllamacpp:a_total 1\n"
            "# TYPE llamacpp:b counter\nllamacpp:b 2\n"
            "# TYPE other_thing gauge\nother_thing 3\n"))
        out = self.mod.Output()
        for fam in fams:
            out.add_family(fam)
        self.assertEqual(out.lines, [
            "# HELP axiworker_llamacpp_a_total A",
            "# TYPE axiworker_llamacpp_a_total counter",
            "axiworker_llamacpp_a_total 1",
            "# TYPE axiworker_llamacpp_b gauge",
            "axiworker_llamacpp_b 2",
        ])

    def test_slot_label_escaping_and_duplicates(self):
        fams = self.mod.slot_families([
            {"id": 0, "n_ctx": 10, "is_processing": False},
            {"id": 0, "n_ctx": 99, "is_processing": True},
        ])
        out = self.mod.Output()
        for fam in fams:
            out.add_family(fam)
        self.assertIn('axiworker_llama_slot_processing{slot="0"} 0', out.lines)
        self.assertIn('axiworker_llama_slot_context_tokens{slot="0"} 10', out.lines)
        self.assertEqual(len([ln for ln in out.lines if ln.startswith("axiworker_llama_slot_")]), 2)


if __name__ == "__main__":
    unittest.main()
