"""Tests for localworker_exporter.py (standard library only).

Run (from this directory; -I keeps the current directory off sys.path):

    /usr/bin/python3 -I test_localworker_exporter.py -v
    /usr/bin/python3 -I -m unittest discover -v -s . -p 'test_localworker_exporter.py'

(`-m unittest test_localworker_exporter` does not work under -I: it needs the current directory on
sys.path, which -I removes on purpose. `discover -s .` adds the start directory explicitly.)

The exporter is run as a real subprocess against fake llama.cpp and dispatcher HTTP servers
(threads, Bearer check), so stdout, stderr, the exit status and the output file are the real ones.
The single `promtool check metrics` assertion is skipped when /usr/local/bin/promtool is absent.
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
SCRIPT = os.path.join(HERE, "localworker_exporter.py")
TESTDATA = os.path.join(HERE, "testdata")
PROMTOOL = "/usr/local/bin/promtool"

LLAMA_KEY = "llama-secret-KEY-7f3a91c0d2"
DISPATCHER_KEY = "disp-secret-KEY-c5d2e8b417"


def read_testdata(name):
    with open(os.path.join(TESTDATA, name), "r", encoding="utf-8") as handle:
        return handle.read()


DISPATCHER_BODY = read_testdata("dispatcher_metrics_sample.txt")
LLAMA_BODY = read_testdata("llama_metrics_sample.txt")
SLOTS = [
    {"id": 0, "n_ctx": 16384, "is_processing": True, "params": {"seed": 1}},
    {"id": 1, "n_ctx": 8192, "is_processing": False},
]


def load_module():
    spec = importlib.util.spec_from_file_location("localworker_exporter_under_test", SCRIPT)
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
        self.out = os.path.join(self.textfile_dir, "localworker.prom")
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

        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "1")
        self.assertEqual(series['localworker_scrape_success{target="dispatcher"}'], "1")
        self.assertGreaterEqual(float(series['localworker_scrape_duration_seconds{target="llama"}']), 0)
        self.assertGreaterEqual(float(series['localworker_scrape_duration_seconds{target="dispatcher"}']), 0)
        stamp = int(series["localworker_exporter_run_timestamp_seconds"])
        self.assertTrue(int(before) <= stamp <= int(after) + 1, stamp)
        for family in ("localworker_scrape_success", "localworker_scrape_duration_seconds",
                       "localworker_exporter_run_timestamp_seconds"):
            self.assertIn(f"# TYPE {family} gauge", text)
            self.assertIn(f"# HELP {family} ", text)

        # dispatcher: every line verbatim
        lines = set(text.splitlines())
        for line in DISPATCHER_BODY.splitlines():
            if line.strip():
                self.assertIn(line, lines)

        # llama.cpp renamed
        self.assertEqual(series["localworker_llamacpp_prompt_tokens_total"], "3585")
        self.assertEqual(series["localworker_llamacpp_requests_processing"], "0")
        self.assertIn("# HELP localworker_llamacpp_prompt_tokens_total Number of prompt tokens processed, "
                      "excluding cached tokens", lines)
        self.assertIn("# TYPE localworker_llamacpp_prompt_tokens_total counter", lines)
        self.assertNotIn("llamacpp:", text)
        for name in ("prompt_tokens_cached_total", "prompt_seconds_total", "tokens_predicted_total",
                     "tokens_predicted_seconds_total", "n_decode_total", "n_tokens_max",
                     "spec_decode_num_draft_tokens_total", "prompt_tokens_seconds",
                     "predicted_tokens_seconds", "requests_deferred", "n_busy_slots_per_decode"):
            self.assertIn("localworker_llamacpp_" + name, series)
        # a counter without _total is really a gauge
        self.assertIn("# TYPE localworker_llamacpp_n_tokens_max gauge", lines)

        # slots
        self.assertEqual(series['localworker_llama_slot_processing{slot="0"}'], "1")
        self.assertEqual(series['localworker_llama_slot_processing{slot="1"}'], "0")
        self.assertEqual(series['localworker_llama_slot_context_tokens{slot="0"}'], "16384")
        self.assertEqual(series['localworker_llama_slot_context_tokens{slot="1"}'], "8192")
        self.assertIn("# TYPE localworker_llama_slot_processing gauge", lines)
        self.assertIn("# TYPE localworker_llama_slot_context_tokens gauge", lines)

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
        self.assertEqual(os.listdir(self.textfile_dir), ["localworker.prom"])

    def test_atomic_replace_of_existing_file_and_stale_tmp(self):
        with open(self.out, "w", encoding="utf-8") as handle:
            handle.write("old_metric 1\n")
        with open(self.out + ".tmp", "w", encoding="utf-8") as handle:
            handle.write("junk")
        inode_before = os.stat(self.out).st_ino
        proc, _, _ = self.run_both()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("old_metric", self.read_out())
        self.assertEqual(os.listdir(self.textfile_dir), ["localworker.prom"])
        self.assertNotEqual(os.stat(self.out).st_ino, inode_before)  # replaced, not rewritten in place

    def test_dispatcher_url_alone_sends_no_key(self):
        open_dispatcher = self.server({"/metrics": DISPATCHER_BODY}, key=None)
        proc = self.run_exporter(llama=self.llama.url, dispatcher=open_dispatcher.url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['localworker_scrape_success{target="dispatcher"}'], "1")
        self.assertEqual(open_dispatcher.requests, [("/metrics", None)])


class TestFailures(ExporterCase):
    def test_dispatcher_down_connection_refused(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url, dispatcher=closed_port_url(),
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['localworker_scrape_success{target="dispatcher"}'], "0")
        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "1")
        self.assertNotIn('localworker_scrape_duration_seconds{target="dispatcher"}', series)
        self.assertFalse([k for k in series if k.startswith("dispatcher_")])
        self.assertEqual(series["localworker_llamacpp_prompt_tokens_total"], "3585")
        self.assertIn('localworker_llama_slot_processing{slot="0"}', series)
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
                self.assertEqual(series['localworker_scrape_success{target="dispatcher"}'], "0")
                self.assertEqual(series['localworker_scrape_success{target="llama"}'], "1")
                self.assertFalse([k for k in series if k.startswith("dispatcher_")])
                self.assert_clean(proc)

    def test_dispatcher_wrong_key_401(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        dispatcher = self.server({"/metrics": DISPATCHER_BODY}, key="some-other-key")
        proc = self.run_exporter(llama=llama.url, dispatcher=dispatcher.url,
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['localworker_scrape_success{target="dispatcher"}'], "0")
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
        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(series['localworker_scrape_success{target="dispatcher"}'], "1")
        self.assertNotIn('localworker_scrape_duration_seconds{target="llama"}', series)
        self.assertNotIn("localworker_llamacpp", text)
        self.assertNotIn("localworker_llama_slot", text)
        self.assertEqual(series['dispatcher_upstream_up{queue="LIGHT"}'], "1")
        self.assertIn("HTTP 401", proc.stderr)
        self.assert_clean(proc)

    def test_llama_down_and_dispatcher_down(self):
        proc = self.run_exporter(llama=closed_port_url(), dispatcher=closed_port_url(),
                                 dispatcher_key_file=self.dispatcher_key_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(series['localworker_scrape_success{target="dispatcher"}'], "0")
        self.assertIn("localworker_exporter_run_timestamp_seconds", series)
        self.assertEqual(len(series), 3)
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
        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "0")
        self.assertNotIn("localworker_llamacpp", text)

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
                self.assertEqual(series['localworker_scrape_success{target="llama"}'], "0")
                self.assertEqual(len(series), 2)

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
                self.assertEqual(series['localworker_scrape_success{target="llama"}'], "0")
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
        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(series['localworker_scrape_success{target="dispatcher"}'], "1")
        self.assertIn("timeout", proc.stderr)

    def test_redirect_is_not_followed(self):
        elsewhere = self.server({"/metrics": DISPATCHER_BODY, "/slots": "[]"}, key=None)

        def redirect(handler):
            handler._send(302, "text/plain", b"", {"Location": elsewhere.url + handler.path})

        llama = self.server({"/metrics": redirect, "/slots": redirect}, key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        series = self.assert_valid_exposition(self.read_out())
        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "0")
        self.assertEqual(elsewhere.requests, [])  # the key never left for another URL

    def test_output_cannot_be_written_exits_1(self):
        llama = self.server(llama_routes(), key=LLAMA_KEY)
        proc = self.run_exporter(llama=llama.url, out=os.path.join(self.tmp, "missing-dir", "localworker.prom"))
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
        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "1")
        self.assertIn('localworker_scrape_duration_seconds{target="llama"}', series)
        self.assertEqual(series["localworker_llamacpp_prompt_tokens_total"], "3585")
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
            "# HELP localworker_scrape_success Imposter.\n"
            "# TYPE localworker_scrape_success gauge\n"
            'localworker_scrape_success{target="llama"} 5\n'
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
        self.assertEqual(series['localworker_scrape_success{target="llama"}'], "1")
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
            "# HELP localworker_llamacpp_a_total A",
            "# TYPE localworker_llamacpp_a_total counter",
            "localworker_llamacpp_a_total 1",
            "# TYPE localworker_llamacpp_b gauge",
            "localworker_llamacpp_b 2",
        ])

    def test_slot_label_escaping_and_duplicates(self):
        fams = self.mod.slot_families([
            {"id": 0, "n_ctx": 10, "is_processing": False},
            {"id": 0, "n_ctx": 99, "is_processing": True},
        ])
        out = self.mod.Output()
        for fam in fams:
            out.add_family(fam)
        self.assertIn('localworker_llama_slot_processing{slot="0"} 0', out.lines)
        self.assertIn('localworker_llama_slot_context_tokens{slot="0"} 10', out.lines)
        self.assertEqual(len([ln for ln in out.lines if ln.startswith("localworker_llama_slot_")]), 2)


if __name__ == "__main__":
    unittest.main()
