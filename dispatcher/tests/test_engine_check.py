"""Tests for dispatcher/tools/engine_check.py: the real dispatcher in front of a stand-in engine.

The stand-in answers the OpenAI chat route after a short delay, keeps a gauge of the requests it runs at once, and reports `usage`.
Run:  python3 -I -m unittest discover -s dispatcher/tests -p test_engine_check.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(os.path.dirname(HERE), "tools", "engine_check.py")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeEngine:
    def __init__(self, delay=0.4, fail=False):
        self.running = 0
        self.max_running = 0
        self.lock = threading.Lock()
        engine = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json"):
                b = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path == "/health":
                    return self._send(200, "{}")
                if self.path == "/metrics":
                    return self._send(200, "# TYPE fake_running gauge\nfake_running %d\n" % engine.running, "text/plain")
                self._send(404, "{}")

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                with engine.lock:
                    engine.running += 1
                    engine.max_running = max(engine.max_running, engine.running)
                time.sleep(delay)
                with engine.lock:
                    engine.running -= 1
                if fail:
                    return self._send(500, json.dumps({"error": "boom"}))
                self._send(200, json.dumps({"choices": [{"message": {"content": "an answer"}}],
                                            "usage": {"prompt_tokens": 20, "completion_tokens": 5}}))

        self.port = free_port()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class EngineCheck(unittest.TestCase):
    def run_tool(self, engine, parallel, *extra):
        out = os.path.join(self.tmp.name, "result.json")
        cmd = [sys.executable, "-I", TOOL, "--engine", "fake", "--upstream", "http://127.0.0.1:%d" % engine.port, "--model", "m",
               "--parallel", str(parallel), "--engine-metrics", "http://127.0.0.1:%d/metrics" % engine.port,
               "--running-regex", "fake_running", "--port", str(free_port()), "--clients", "3", "--per-client", "2",
               "--max-tokens", "16", "--late-after", "0.3", "--out", out, *extra]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        with open(out) as f:
            return r, json.load(f)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_healthy_engine_passes_and_never_runs_more_than_parallel(self):
        engine = FakeEngine()
        try:
            r, result = self.run_tool(engine, 2)
        finally:
            engine.close()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PASS", r.stderr)
        self.assertEqual(result["failed"], [])
        self.assertLessEqual(engine.max_running, 2)
        self.assertEqual(result["checks"]["limit"]["dispatcher_in_flight_max"], 2)
        self.assertEqual(result["checks"]["answered"]["ok"], result["checks"]["answered"]["total"])
        self.assertTrue(result["checks"]["fairness"]["late_finished_before_flood_end"])
        k = result["checks"]["counters"]
        self.assertEqual(k["dispatcher_prompt"], k["usage_prompt"])

    def test_an_engine_that_fails_makes_the_tool_exit_1(self):
        engine = FakeEngine(fail=True)
        try:
            r, result = self.run_tool(engine, 2)
        finally:
            engine.close()
        self.assertEqual(r.returncode, 1)
        self.assertTrue(any("not every request was answered" in line for line in result["failed"]), result["failed"])
        r2 = None
        engine = FakeEngine(fail=True)
        try:
            r2, _ = self.run_tool(engine, 2, "--no-assert")
        finally:
            engine.close()
        self.assertEqual(r2.returncode, 0)


class Evaluate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("engine_check", TOOL)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def good(self):
        return {"checks": {"health_upstream": "ok", "answered": {"ok": 5, "total": 5},
                           "limit": {"parallel": 2, "dispatcher_in_flight_max": 2, "engine_running_max": 2.0, "engine_avg_concurrency": None},
                           "fairness": {"late_finished_before_flood_end": True, "flood_running_when_late_sent": True},
                           "counters": {"dispatcher_prompt": 10, "dispatcher_prompt_cached": 5, "usage_prompt": 15,
                                        "dispatcher_completion": 7, "usage_completion": 7}}}

    def test_a_good_result_has_no_failures(self):
        self.assertEqual(self.mod.evaluate(self.good()), [])

    def test_each_broken_check_is_named(self):
        for edit, text in (
            (lambda r: r["checks"]["limit"].update(dispatcher_in_flight_max=3), "in_flight"),
            (lambda r: r["checks"]["limit"].update(engine_running_max=3.0), "more than parallel"),
            (lambda r: r["checks"]["limit"].update(engine_avg_concurrency=3.0), "average"),
            (lambda r: r["checks"]["fairness"].update(late_finished_before_flood_end=False), "late client"),
            (lambda r: r["checks"]["fairness"].update(flood_running_when_late_sent=False), "not exercised"),
            (lambda r: r["checks"]["counters"].update(dispatcher_prompt=1), "prompt tokens"),
            (lambda r: r["checks"]["counters"].update(dispatcher_completion=1), "completion tokens"),
            (lambda r: r["checks"].update(health_upstream="down"), "engine as up"),
        ):
            with self.subTest(text):
                r = self.good()
                edit(r)
                self.assertTrue(any(text in f for f in self.mod.evaluate(r)), self.mod.evaluate(r))


if __name__ == "__main__":
    unittest.main()
