"""Tests for dispatcher/tools/repo_audit_load.py: chunking, answer parsing, and a short run against a fake dispatcher."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "repo_audit_load.py")


def load_tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location("repo_audit_load", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Pure(unittest.TestCase):
    def setUp(self):
        self.t = load_tool()

    def test_chunks_cover_every_line_once_and_respect_the_limit(self):
        text = "\n".join("line %d %s" % (i, "x" * 30) for i in range(1, 401))
        got = list(self.t.chunks(text, max_chars=1000))
        self.assertGreater(len(got), 5)
        self.assertEqual(got[0][0], 1)
        self.assertEqual(got[-1][1], 400)
        for (a, b, c), nxt in zip(got, got[1:]):
            self.assertEqual(nxt[0], b + 1)
        for a, b, c in got:
            self.assertLessEqual(len(c), 1000)
            self.assertEqual(len(c.splitlines()), b - a + 1)

    def test_parse_answer(self):
        for text, want in (("YES", "YES"), (" no.", "NO"), ("**Yes**", "YES"), ("No, because", "NO"), ("maybe", None), ("", None), (None, None)):
            self.assertEqual(self.t.parse_answer(text), want, text)


class Fake(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def _send(self, obj):
        raw = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._send({"data": [{"id": "fake-model"}]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        Fake.seen.append((self.headers.get("X-Client-Id"), self.headers.get("Authorization"), body["max_tokens"], body["model"]))
        self._send({"choices": [{"message": {"content": "NO"}}]})


class Run(unittest.TestCase):
    def test_short_run_against_a_fake_dispatcher(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        with tempfile.TemporaryDirectory(prefix="auditload-") as tmp:
            repo = os.path.join(tmp, "repo")
            os.mkdir(repo)
            with open(os.path.join(repo, "a.py"), "w") as f:
                f.write("\n".join("x = %d" % i for i in range(300)))
            for cmd in (["init", "-q"], ["add", "a.py"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "m"]):
                subprocess.run(["git", "-C", repo] + cmd, check=True, capture_output=True)
            keyfile = os.path.join(tmp, "k")
            with open(keyfile, "w") as f:
                f.write("synthetic-test-value\n")
            report = os.path.join(tmp, "r.jsonl")
            Fake.seen.clear()
            p = subprocess.run(["python3", "-I", TOOL, "--url", "http://127.0.0.1:%d" % srv.server_address[1], "--key-file", keyfile, "--root", repo,
                                "--duration", "3", "--sessions", "2", "--pause", "1", "--report", report], capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertNotIn("synthetic-test-value", p.stdout + p.stderr)
            rows = [json.loads(l) for l in open(report)]
            self.assertGreaterEqual(len(rows), 2)
            self.assertTrue(all(r["answer"] == "NO" and r["status"] == 200 for r in rows))
            self.assertNotIn("x = ", json.dumps(rows))                       # no file contents in the report
            self.assertTrue(all(c.startswith("batch:audit-") for c, *_ in Fake.seen))
            self.assertTrue(all(a == "Bearer synthetic-test-value" and mt == 4 and m == "fake-model" for _, a, mt, m in Fake.seen))
            self.assertEqual(len({c for c, *_ in Fake.seen}), 2)


if __name__ == "__main__":
    unittest.main()
