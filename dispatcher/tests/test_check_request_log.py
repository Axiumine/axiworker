"""Tests of dispatcher/tools/check_request_log.py that need no database and no model: a fake dispatcher on 127.0.0.1 answers the requests,
the database is a function the tests replace. Run with the other dispatcher tests."""

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import check_request_log as crl  # noqa: E402

CLIENT_VALUE = "test-client-key-0123456789abcdef"
DB_VALUE = "test-db-value-ZYXWVUTSRQ987654"


def write_private(path, text):
    """A throwaway file of a test directory, mode 0600, with a synthetic value."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


class FakeDispatcher(ThreadingHTTPServer):
    def __init__(self, status=200, wait_ms=7):
        super().__init__(("127.0.0.1", 0), FakeHandler)
        self.seen = []                 # (client_id, request_id, stream, authorised)
        self.status = status
        self.wait_ms = wait_ms
        self.metrics = {"dispatcher_audit_events_logged_total": 0, "dispatcher_audit_events_rejected_total": 0,
                        "dispatcher_audit_events_dropped_total": 0, "dispatcher_timings_missing_total": 0, "dispatcher_audit_db_up": 1}
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    def stop(self):
        self.shutdown()
        self.server_close()


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", extra=()):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer " + CLIENT_VALUE:
            return self.send(401, {"error": "no"})
        if self.path == "/v1/models":
            return self.send(200, {"data": [{"id": "light-model"}, {"id": "other"}]})
        if self.path == "/metrics":
            text = "# HELP x\n" + "".join(f'{k}{{queue="LIGHT"}} {v}\n' for k, v in self.server.metrics.items())
            return self.send(200, text.encode(), "text/plain")
        self.send(404, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        ok = self.headers.get("Authorization") == "Bearer " + CLIENT_VALUE
        rid = self.headers.get("X-Request-Id")
        self.server.seen.append((self.headers.get("X-Client-Id"), rid, bool(body.get("stream")), ok))
        if not ok:
            return self.send(401, {"error": "no"})
        extra = [("X-Request-Id", rid or ""), ("X-Dispatcher-Wait-Ms", str(self.server.wait_ms))]
        if self.server.status != 200:
            return self.send(self.server.status, {"error": "busy"}, extra=extra)
        if body.get("stream"):
            return self.send(200, b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n', "text/event-stream", extra)
        self.send(200, {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 12, "completion_tokens": 2}}, extra=extra)


def good_row(s, cid, **kw):
    row = {"request_id": s["request_id"], "client_id": cid, "queue": "LIGHT", "model": "light-model", "stream": bool(s.get("stream")),
           "outcome": "served", "http_status": 200, "waited_ms": s["wait_header_ms"] if s["wait_header_ms"] is not None else 7, "ran_ms": 120,
           "total_ms": 127, "prompt_tokens": 12, "prompt_cached_tokens": 0, "completion_tokens": 2, "prefill_tps": 4000.5, "decode_tps": 310.2,
           "prompt_ms": 3.0, "predicted_ms": 6.4}
    row.update(kw)
    return row


class SettingsTests(unittest.TestCase):
    def args(self, *extra):
        return crl.build_parser().parse_args(["--key-file", "k", *extra])

    def test_nothing_given_is_none(self):
        self.assertIsNone(crl.load_db_settings(self.args()))

    def test_file_and_options_merge_and_options_win(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "db.json")
            with open(p, "w") as f:
                json.dump({"_comment": "x", "host": "db.example.com", "dbname": "llm_dispatcher", "user": "reader", "password_file": "/p/pw",
                           "sslrootcert": "${CREDENTIALS_DIRECTORY}/ca.crt", "unknown": 1}, f)
            s = crl.load_db_settings(self.args("--db-config", p, "--db-user", "other", "--credentials-dir", "/run/c"))
        self.assertEqual((s["host"], s["user"], s["port"], s["sslmode"]), ("db.example.com", "other", 5432, "verify-full"))
        self.assertEqual(s["sslrootcert"], "/run/c/ca.crt")
        self.assertNotIn("unknown", s)
        self.assertNotIn("_comment", s)

    def test_plain_text_and_missing_values_are_refused(self):
        full = ["--db-host", "h", "--db-dbname", "d", "--db-user", "u", "--db-password-file", "/p"]
        with self.assertRaises(crl.ToolError):
            crl.load_db_settings(self.args(*full, "--db-sslmode", "disable"))
        with self.assertRaises(crl.ToolError):
            crl.load_db_settings(self.args("--db-host", "h"))
        with self.assertRaises(crl.ToolError):
            crl.load_db_settings(self.args(*full, "--db-sslrootcert", "${CREDENTIALS_DIRECTORY}/ca"))     # no --credentials-dir
        with self.assertRaises(crl.ToolError):
            crl.load_db_settings(self.args(*full, "--db-port", "abc"))

    def test_the_repr_shows_the_password_file_path_only(self):
        s = crl.load_db_settings(self.args("--db-host", "h", "--db-dbname", "d", "--db-user", "u", "--db-password-file", "/p/pw"))
        self.assertIn("/p/pw", repr(s))

    def test_secret_files_are_read_not_echoed(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "k")
            write_private(p, CLIENT_VALUE + "\nsecond line\n")
            self.assertEqual(crl.read_secret_file(p, "key"), CLIENT_VALUE)
            write_private(p, "")
            with self.assertRaises(crl.ToolError) as cm:
                crl.read_secret_file(p, "key")
            self.assertNotIn(CLIENT_VALUE, str(cm.exception))
            with self.assertRaises(crl.ToolError):
                crl.read_secret_file(os.path.join(d, "missing"), "key")


class PureChecks(unittest.TestCase):
    CID = "check-request-log-abcd1234"

    def sent(self, n=3):
        return [{"request_id": str(uuid.uuid4()), "status": 200, "wait_header_ms": 5 + i, "error": None, "stream": False} for i in range(n)]

    def test_good_rows_pass(self):
        sent = self.sent()
        self.assertEqual(crl.evaluate(sent, [good_row(s, self.CID) for s in sent], self.CID), [])

    def test_each_defect_is_reported(self):
        cases = {
            "ran_ms is": dict(ran_ms=0), "outcome is": dict(outcome="dropped"), "http_status is": dict(http_status=502),
            "stream is": dict(stream=True), "total_ms": dict(total_ms=500), "differs from the X-Dispatcher-Wait-Ms": dict(waited_ms=900),
            "waited_ms is": dict(waited_ms=-1), "no prompt tokens": dict(prompt_tokens=None, prompt_cached_tokens=None),
            "completion_tokens is": dict(completion_tokens=0), "prefill_tps is": dict(prefill_tps=None), "decode_tps is": dict(decode_tps=None),
            "client_id is": dict(client_id="someone-else"), "model is empty": dict(model=None), "queue is": dict(queue=""),
            "prompt_ms is negative": dict(prompt_ms=-1.0),
        }
        for needle, change in cases.items():
            sent = self.sent(1)
            problems = crl.evaluate(sent, [good_row(sent[0], self.CID, **change)], self.CID)
            self.assertTrue(any(needle in p for p in problems), f"{needle}: {problems}")

    def test_cached_prompt_alone_counts_and_prefill_may_be_empty_then(self):
        sent = self.sent(1)
        row = good_row(sent[0], self.CID, prompt_tokens=0, prompt_cached_tokens=40, prefill_tps=None)
        self.assertEqual(crl.evaluate(sent, [row], self.CID), [])

    def test_missing_duplicate_and_foreign_rows(self):
        sent = self.sent(2)
        rows = [good_row(sent[0], self.CID), good_row(sent[0], self.CID)]
        problems = crl.evaluate(sent, rows, self.CID)
        self.assertTrue(any("2 rows" in p for p in problems))
        self.assertTrue(any("0 rows" in p for p in problems))
        stranger = good_row(sent[0], self.CID, request_id=str(uuid.uuid4()))
        self.assertTrue(any("did not send" in p for p in crl.evaluate(sent[:1], [good_row(sent[0], self.CID), stranger], self.CID)))

    def test_a_request_the_dispatcher_refused_is_a_problem(self):
        sent = self.sent(1)
        sent[0]["error"] = "HTTP 429"
        self.assertTrue(any("HTTP 429" in p for p in crl.evaluate(sent, [], self.CID)))

    def test_parse_metrics_sums_series_and_ignores_the_rest(self):
        text = '# HELP a\na_total{q="x"} 2\na_total{q="y"} 3.5\nb 1\nc{x="1"} nope\n'
        self.assertEqual(crl.parse_metrics(text, ("a_total", "c", "missing")), {"a_total": 5.5, "c": 0.0, "missing": 0.0})

    def test_metrics_evaluation(self):
        zero = {n: 0.0 for n in crl.METRIC_NAMES}
        after = dict(zero, dispatcher_audit_events_logged_total=10.0, dispatcher_audit_db_up=1.0)
        self.assertEqual(crl.evaluate_metrics(zero, after, 10), [])
        self.assertTrue(crl.evaluate_metrics(zero, dict(after, dispatcher_audit_events_logged_total=9.0), 10))
        self.assertTrue(crl.evaluate_metrics(zero, dict(after, dispatcher_audit_events_rejected_total=1.0), 10))
        self.assertTrue(crl.evaluate_metrics(zero, dict(after, dispatcher_timings_missing_total=2.0), 10))
        self.assertTrue(crl.evaluate_metrics(zero, dict(after, dispatcher_audit_db_up=0.0), 10))


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.srv = FakeDispatcher()
        self.addCleanup(self.srv.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.key = os.path.join(self.tmp.name, "key")
        write_private(self.key, CLIENT_VALUE + "\n")
        self.pw = os.path.join(self.tmp.name, "pw")
        write_private(self.pw, DB_VALUE + "\n")
        self.db = ["--db-host", "db.example.com", "--db-dbname", "llm_dispatcher", "--db-user", "reader", "--db-password-file", self.pw]
        self.slept = []

    def run_main(self, argv, rows_for=None):
        """Run main() with a database stub: rows_for(sent_ids, client_id) -> rows. Returns (exit code, stdout, stderr)."""
        def fetch(settings, client_id):
            self.assertEqual(settings["password_file"], self.pw)
            ids = [r for (c, r, st, ok) in self.srv.seen if c == client_id and ok]
            return [] if rows_for is None else rows_for(ids, client_id)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = crl.main(argv, fetch=fetch)
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def rows(ids, client_id, stream=False):
        return [good_row({"request_id": i, "wait_header_ms": 7, "stream": stream}, client_id) for i in ids]

    def base(self, *extra):
        return ["--url", self.srv.url, "--key-file", self.key, "--wait", "0", *extra]

    def test_ten_requests_ten_rows_exit_0(self):
        code, out, err = self.run_main(self.base(*self.db, "-n", "10"), self.rows)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("OK: 10 of 10 requests served; 10 rows", out)
        self.assertEqual(len(self.srv.seen), 10)
        self.assertEqual(len({r for _, r, _, _ in self.srv.seen}), 10)                  # every request has its own id
        self.assertEqual(len({c for c, _, _, _ in self.srv.seen}), 1)                   # one client id for the run
        self.assertTrue(all(re.match(r"^check-request-log-[0-9a-f]{8}$", c) for c, _, _, _ in self.srv.seen))
        self.assertTrue(all(ok for *_, ok in self.srv.seen))

    def test_streamed_requests(self):
        code, out, _ = self.run_main(self.base(*self.db, "-n", "3", "--stream"), lambda ids, c: self.rows(ids, c, stream=True))
        self.assertEqual(code, 0, out)
        self.assertTrue(all(st for _, _, st, _ in self.srv.seen))

    def test_a_missing_row_exits_1(self):
        code, out, _ = self.run_main(self.base(*self.db, "-n", "4"), lambda ids, c: self.rows(ids[:-1], c))
        self.assertEqual(code, 1)
        self.assertIn("PROBLEM", out)
        self.assertIn("FAILED", out)

    def test_a_bad_number_exits_1(self):
        code, out, _ = self.run_main(self.base(*self.db, "-n", "2"), lambda ids, c: [dict(r, decode_tps=None) for r in self.rows(ids, c)])
        self.assertEqual(code, 1)
        self.assertIn("decode_tps", out)

    def test_no_database_settings_exits_2(self):
        code, out, err = self.run_main(self.base("-n", "1"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no database settings", err)
        self.assertEqual(self.srv.seen, [])                                           # it did not even send requests

    def test_an_unreachable_dispatcher_exits_2(self):
        code, _, err = self.run_main(["--url", "http://127.0.0.1:9", "--key-file", self.key, "--wait", "0", *self.db])
        self.assertEqual(code, 2)
        self.assertIn("cannot reach the dispatcher", err)

    def test_a_database_error_exits_2(self):
        def boom(settings, client_id):
            raise crl.ToolError("database error: OperationalError: connection refused")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = crl.main(self.base(*self.db, "-n", "1"), fetch=boom)
        self.assertEqual(code, 2)
        self.assertIn("database error", err.getvalue())

    def test_a_refused_request_exits_1(self):
        self.srv.status = 429
        code, out, _ = self.run_main(self.base(*self.db, "-n", "2"), self.rows)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 429", out)

    def test_a_wrong_key_exits_2(self):
        write_private(self.key, "a-different-value-0123456789\n")
        code, out, err = self.run_main(self.base(*self.db, "-n", "1"))
        self.assertEqual(code, 2)
        self.assertNotIn("a-different-value", out + err)

    def test_json_output(self):
        code, out, _ = self.run_main(self.base(*self.db, "-n", "2", "--json"), self.rows)
        doc = json.loads(out)
        self.assertEqual((code, doc["ok"], doc["served"], doc["rows"], doc["mode"]), (0, True, 2, 2, "database"))

    def test_secrets_never_reach_the_output(self):
        for rows_for in (self.rows, lambda ids, c: []):
            code, out, err = self.run_main(self.base(*self.db, "-n", "2", "-v"), rows_for)
            for secret in (CLIENT_VALUE, DB_VALUE):
                self.assertNotIn(secret, out + err)

    def test_metrics_only_passes_when_the_counter_moves(self):
        calls = {"n": 0}
        original = self.srv.metrics

        class Moving(dict):
            def items(inner):
                calls["n"] += 1
                if calls["n"] > 1:                   # the second read of /metrics (after the requests) shows the new rows
                    return dict(original, dispatcher_audit_events_logged_total=3).items()
                return original.items()
        self.srv.metrics = Moving(original)
        code, out, err = self.run_main(self.base("--metrics-only", "-n", "3"))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("dispatcher counters", out)

    def test_metrics_only_fails_when_nothing_was_logged(self):
        code, out, _ = self.run_main(self.base("--metrics-only", "-n", "2"))
        self.assertEqual(code, 1)
        self.assertIn("dispatcher_audit_events_logged_total grew by 0", out)


if __name__ == "__main__":
    unittest.main()
