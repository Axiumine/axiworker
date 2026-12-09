#!/usr/bin/env python3
"""Check that the dispatcher's per-request log works end to end: send N test requests through the queue, then look for N new rows in
dispatcher.request_log with sane numbers.

    /usr/bin/python3 -I check_request_log.py --key-file KEYFILE --db-config READER.json [-n 10]
    /usr/bin/python3 -I check_request_log.py --key-file KEYFILE --metrics-only          (no database login: weaker, see below)

What it does
  1. reads the first model from GET /v1/models (or --model) and sends N small chat requests, one after the other, each with its own
     X-Request-Id (a uuid) and one X-Client-Id of this run (check-request-log-<random>), so the rows can be told from real traffic;
  2. waits (up to --wait seconds) until the rows are in the database and compares them with what the dispatcher answered:
     exactly one row per request, outcome served, status 200, waited_ms equal to the X-Dispatcher-Wait-Ms header, ran_ms > 0,
     total_ms = waited_ms + ran_ms, token counts > 0, prefill and decode speeds > 0, no row that was not sent.
  The only change it makes is the N test requests (a few tokens each). It never writes to the database and opens it read-only.

The database login must be able to SELECT (the dispatcher's own writer login cannot): use the reader role of deploy/grafana-reader.sql
or any login in llm_dispatcher_read. With --metrics-only it reads /metrics instead and checks that the dispatcher counted N more
logged rows and nothing rejected or dropped: that shows the dispatcher wrote them, not that Grafana can read them.

Settings: --db-config FILE (JSON with host, port, dbname, user, password_file, sslmode, sslrootcert; keys starting with _ are
comments), each also as an option (--db-host ... --db-sslrootcert); options win over the file. ${CREDENTIALS_DIRECTORY} in a path is
replaced by --credentials-dir. sslmode must be require, verify-ca or verify-full. The key and the password are read from files,
never printed, never put on a command line.

Exit code: 0 all checks passed, 1 a check failed, 2 the tool could not run (bad settings, dispatcher or database unreachable).
"""

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.parse
import uuid

DEFAULT_URL = "http://127.0.0.1:8090"
PROMPT = "Reply with the single word: ok"
SSLMODES = ("require", "verify-ca", "verify-full")
DB_KEYS = ("host", "port", "dbname", "user", "password_file", "sslmode", "sslrootcert")
COLUMNS = ("request_id", "client_id", "queue", "model", "stream", "outcome", "http_status", "waited_ms", "ran_ms", "total_ms", "prompt_tokens",
           "prompt_cached_tokens", "completion_tokens", "prefill_tps", "decode_tps", "prompt_ms", "predicted_ms")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class ToolError(Exception):
    """The tool could not run (exit 2): never carries a secret."""


def read_secret_file(path, what):
    try:
        with open(path, encoding="utf-8") as f:
            value = f.readline().strip()
    except OSError as e:
        raise ToolError(f"cannot read the {what} file: {e.strerror}") from None
    if not value:
        raise ToolError(f"the {what} file is empty")
    return value


# ---------------------------------------------------------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------------------------------------------------------
class DbSettings(dict):
    """The connection settings. repr() hides nothing secret because the password is not in here, only the path of its file."""

    def __repr__(self):
        return "DbSettings(" + ", ".join(f"{k}={self[k]!r}" for k in DB_KEYS if k in self) + ")"


def load_db_settings(args):
    """Merge --db-config and the --db-* options. Returns DbSettings, or None when nothing was given. Raises ToolError."""
    cfg = {}
    if args.db_config:
        try:
            with open(args.db_config, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError) as e:
            raise ToolError(f"cannot read the database settings {args.db_config}: {type(e).__name__}") from None
        if not isinstance(doc, dict):
            raise ToolError(f"{args.db_config} is not a JSON object")
        cfg = {k: v for k, v in doc.items() if k in DB_KEYS}
    for key in DB_KEYS:
        v = getattr(args, "db_" + key)
        if v is not None:
            cfg[key] = v
    if not cfg:
        return None
    cfg.setdefault("port", 5432)
    cfg.setdefault("sslmode", "verify-full")
    missing = [k for k in ("host", "dbname", "user", "password_file") if not cfg.get(k)]
    if missing:
        raise ToolError("database settings are missing: " + ", ".join(missing))
    if cfg["sslmode"] not in SSLMODES:
        raise ToolError("sslmode must be one of " + ", ".join(SSLMODES) + " (never plain text)")
    try:
        cfg["port"] = int(cfg["port"])
    except (TypeError, ValueError):
        raise ToolError("the database port is not a number") from None
    for k in ("password_file", "sslrootcert"):
        if cfg.get(k):
            cfg[k] = expand(cfg[k], args.credentials_dir)
    return DbSettings(cfg)


def expand(path, credentials_dir):
    if "${CREDENTIALS_DIRECTORY}" in path:
        if not credentials_dir:
            raise ToolError("a path uses ${CREDENTIALS_DIRECTORY}: give --credentials-dir")
        path = path.replace("${CREDENTIALS_DIRECTORY}", credentials_dir)
    return path


# ---------------------------------------------------------------------------------------------------------------------------
# talking to the dispatcher
# ---------------------------------------------------------------------------------------------------------------------------
class Dispatcher:
    def __init__(self, url, key, timeout=120):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ToolError("--url must be http://HOST:PORT or https://HOST:PORT")
        self.scheme, self.host, self.port = u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80)
        self.prefix = u.path.rstrip("/")
        self.key, self.timeout = key, timeout

    def request(self, method, path, body=None, headers=None):
        """Returns (status, headers dict with lower-case names, body bytes). Raises ToolError when the dispatcher cannot be reached."""
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=self.timeout)
        h = {"Authorization": "Bearer " + self.key, "Accept": "application/json"}
        h.update(headers or {})
        data = None if body is None else json.dumps(body).encode("utf-8")
        if data is not None:
            h["Content-Type"] = "application/json"
        try:
            conn.request(method, self.prefix + path, body=data, headers=h)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
        except (OSError, http.client.HTTPException) as e:
            raise ToolError(f"cannot reach the dispatcher at {self.host}:{self.port} ({type(e).__name__})") from None
        finally:
            conn.close()

    def first_model(self):
        status, _, raw = self.request("GET", "/v1/models")
        if status != 200:
            raise ToolError(f"GET /v1/models answered HTTP {status} (wrong key?)")
        try:
            return json.loads(raw)["data"][0]["id"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ToolError("GET /v1/models returned no model") from None

    def counters(self, names):
        """Sum of every series of each metric name in /metrics."""
        status, _, raw = self.request("GET", "/metrics", headers={"Accept": "text/plain"})
        if status != 200:
            raise ToolError(f"GET /metrics answered HTTP {status}")
        return parse_metrics(raw.decode("utf-8", "replace"), names)


def parse_metrics(text, names):
    out = {n: 0.0 for n in names}
    for line in text.splitlines():
        if not line or line[0] == "#":
            continue
        m = re.match(r"^([A-Za-z_:][A-Za-z0-9_:]*)(\{[^}]*\})?\s+(\S+)", line)
        if m and m.group(1) in out:
            try:
                out[m.group(1)] += float(m.group(3))
            except ValueError:
                pass
    return out


def send_requests(disp, model, n, client_id, stream, max_tokens, prompt=PROMPT):
    """n sequential chat requests. Returns one dict per request: request_id, status, wait_header_ms (None when absent), error (None)."""
    sent = []
    for _ in range(n):
        rid = str(uuid.uuid4())
        body = {"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens, "stream": stream, "temperature": 0}
        status, headers, raw = disp.request("POST", "/v1/chat/completions", body, {"X-Client-Id": client_id, "X-Request-Id": rid})
        entry = {"request_id": rid, "status": status, "wait_header_ms": None, "error": None, "stream": stream}
        try:
            entry["wait_header_ms"] = int(headers["x-dispatcher-wait-ms"])
        except (KeyError, ValueError):
            pass
        if status != 200:
            entry["error"] = f"HTTP {status}"
        elif stream and b"[DONE]" not in raw:
            entry["error"] = "the stream did not end with [DONE]"
        sent.append(entry)
    return sent


# ---------------------------------------------------------------------------------------------------------------------------
# the database
# ---------------------------------------------------------------------------------------------------------------------------
def fetch_rows(settings, client_id):
    """Rows of dispatcher.request_log for one client id, as dicts. Read-only session."""
    try:
        import psycopg
    except ImportError:
        raise ToolError("psycopg is not installed (Debian: python3-psycopg); run this with /usr/bin/python3") from None
    password = read_secret_file(settings["password_file"], "password")
    kw = {"host": settings["host"], "port": settings["port"], "dbname": settings["dbname"], "user": settings["user"], "password": password,
          "sslmode": settings["sslmode"], "gssencmode": "disable", "connect_timeout": 5, "application_name": "check-request-log",
          "options": "-c default_transaction_read_only=on"}
    if settings.get("sslrootcert"):
        kw["sslrootcert"] = settings["sslrootcert"]
    try:
        with psycopg.connect(autocommit=True, **kw) as conn:
            cur = conn.execute("SELECT " + ", ".join(COLUMNS) + " FROM dispatcher.request_log WHERE client_id = %s ORDER BY ts", (client_id,))
            return [{c: (str(v) if c == "request_id" else v) for c, v in zip(COLUMNS, r)} for r in cur.fetchall()]
    except psycopg.Error as e:
        # the message of a connection error can name the host, never the password
        hint = " (this login cannot SELECT: use the reader login of deploy/grafana-reader.sql)" if isinstance(e, psycopg.errors.InsufficientPrivilege) else ""
        raise ToolError(f"database error: {type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}{hint}") from None


# ---------------------------------------------------------------------------------------------------------------------------
# the checks (pure: no network, no database)
# ---------------------------------------------------------------------------------------------------------------------------
def evaluate(sent, rows, client_id):
    """Compare what the dispatcher answered with the rows. Returns a list of problems (empty = all good)."""
    problems = []
    ok_sent = [s for s in sent if s["error"] is None]
    for s in sent:
        if s["error"]:
            problems.append(f"request {s['request_id']}: {s['error']} (the dispatcher did not serve it)")
    by_id = {}
    for r in rows:
        by_id.setdefault(str(r["request_id"]), []).append(r)
    sent_ids = {s["request_id"] for s in sent}
    for rid in sorted(by_id):
        if rid not in sent_ids:
            problems.append(f"row {rid}: this run did not send that request")
    for s in ok_sent:
        found = by_id.get(s["request_id"], [])
        if len(found) != 1:
            problems.append(f"request {s['request_id']}: {len(found)} rows in dispatcher.request_log, expected 1")
            continue
        problems += check_row(s, found[0], client_id)
    return problems


def check_row(sent, row, client_id):
    rid = sent["request_id"]
    p = []

    def bad(msg):
        p.append(f"request {rid}: {msg}")

    def num(name):
        v = row.get(name)
        return None if v is None else float(v)

    if row.get("client_id") != client_id:
        bad(f"client_id is {row.get('client_id')!r}, expected {client_id!r}")
    if row.get("outcome") != "served":
        bad(f"outcome is {row.get('outcome')!r}, expected 'served'")
    if row.get("http_status") != 200:
        bad(f"http_status is {row.get('http_status')!r}, expected 200")
    if bool(row.get("stream")) != bool(sent.get("stream")):
        bad(f"stream is {row.get('stream')!r}, expected {bool(sent.get('stream'))}")
    if not row.get("queue"):
        bad(f"queue is {row.get('queue')!r}")
    if not row.get("model"):
        bad("model is empty")
    waited, ran, total = num("waited_ms"), num("ran_ms"), num("total_ms")
    if waited is None or waited < 0:
        bad(f"waited_ms is {waited!r}, expected 0 or more")
    if ran is None or ran <= 0:
        bad(f"ran_ms is {ran!r}, expected more than 0")
    if None not in (waited, ran, total) and abs(total - (waited + ran)) > 2:
        bad(f"total_ms {total:g} is not waited_ms {waited:g} + ran_ms {ran:g}")
    if sent.get("wait_header_ms") is not None and waited is not None and abs(waited - sent["wait_header_ms"]) > 5:
        bad(f"waited_ms {waited:g} differs from the X-Dispatcher-Wait-Ms header {sent['wait_header_ms']}")
    prompt, cached, completion = num("prompt_tokens"), num("prompt_cached_tokens"), num("completion_tokens")
    if (prompt or 0) + (cached or 0) <= 0:
        bad("no prompt tokens counted (prompt_tokens and prompt_cached_tokens are empty or 0)")
    if completion is None or completion <= 0:
        bad(f"completion_tokens is {completion!r}, expected more than 0")
    if (prompt or 0) > 0 and not (num("prefill_tps") or 0) > 0:
        bad(f"prefill_tps is {row.get('prefill_tps')!r}, expected more than 0")
    if not (num("decode_tps") or 0) > 0:
        bad(f"decode_tps is {row.get('decode_tps')!r}, expected more than 0")
    for name in ("prompt_ms", "predicted_ms"):
        v = num(name)
        if v is not None and v < 0:
            bad(f"{name} is negative")
    return p


def evaluate_metrics(before, after, n_ok):
    """The metrics-only check: n_ok more rows logged, none rejected or dropped, no missing timings, the database up."""
    problems = []
    logged = after["dispatcher_audit_events_logged_total"] - before["dispatcher_audit_events_logged_total"]
    if logged < n_ok:
        problems.append(f"dispatcher_audit_events_logged_total grew by {logged:g}, expected at least {n_ok}")
    for name in ("dispatcher_audit_events_rejected_total", "dispatcher_audit_events_dropped_total", "dispatcher_timings_missing_total"):
        d = after[name] - before[name]
        if d > 0:
            problems.append(f"{name} grew by {d:g}")
    if after["dispatcher_audit_db_up"] < 1:
        problems.append("dispatcher_audit_db_up is not 1: the dispatcher cannot reach the database (rows wait in the spool)")
    return problems


METRIC_NAMES = ("dispatcher_audit_events_logged_total", "dispatcher_audit_events_rejected_total", "dispatcher_audit_events_dropped_total",
                "dispatcher_timings_missing_total", "dispatcher_audit_db_up")


# ---------------------------------------------------------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=DEFAULT_URL, help="dispatcher base URL (default %(default)s)")
    ap.add_argument("--key-file", required=True, help="client key of the dispatcher, one line (never printed)")
    ap.add_argument("--model", help="model alias (default: the first of GET /v1/models)")
    ap.add_argument("-n", "--requests", type=int, default=10, help="number of test requests (default 10)")
    ap.add_argument("--max-tokens", type=int, default=8)
    ap.add_argument("--stream", action="store_true", help="send streamed requests (checks the other code path)")
    ap.add_argument("--client-id", help="X-Client-Id of the test requests (default check-request-log-<random>)")
    ap.add_argument("--wait", type=float, default=30, help="seconds to wait for the rows (default 30)")
    ap.add_argument("--metrics-only", action="store_true", help="no database: check the dispatcher's counters instead")
    ap.add_argument("--db-config", help="JSON file with the database settings")
    for k in DB_KEYS:
        ap.add_argument("--db-" + k.replace("_", "-"), dest="db_" + k)
    ap.add_argument("--credentials-dir", help="value for ${CREDENTIALS_DIRECTORY} in the database paths")
    ap.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    ap.add_argument("-v", "--verbose", action="store_true", help="one line of numbers per request")
    return ap


def run(args, fetch=fetch_rows, sleep=time.sleep, clock=time.monotonic):
    if args.requests < 1 or args.requests > 1000:
        raise ToolError("-n must be between 1 and 1000")
    settings = None if args.metrics_only else load_db_settings(args)
    if settings is None and not args.metrics_only:
        raise ToolError("no database settings: give --db-config (or --db-host ...), or use --metrics-only")
    disp = Dispatcher(args.url, read_secret_file(args.key_file, "key"))
    model = args.model or disp.first_model()
    client_id = args.client_id or "check-request-log-" + uuid.uuid4().hex[:8]
    before = disp.counters(METRIC_NAMES) if args.metrics_only else None
    sent = send_requests(disp, model, args.requests, client_id, args.stream, args.max_tokens)
    n_ok = sum(1 for s in sent if s["error"] is None)
    result = {"client_id": client_id, "model": model, "requests": args.requests, "served": n_ok, "mode": "metrics" if args.metrics_only else "database"}
    rows = []
    if args.metrics_only:
        deadline = clock() + args.wait
        while True:
            after = disp.counters(METRIC_NAMES)
            problems = evaluate_metrics(before, after, n_ok)
            if not problems or clock() >= deadline:
                break
            sleep(1)
        problems += [f"request {s['request_id']}: {s['error']}" for s in sent if s["error"]]
    else:
        deadline = clock() + args.wait
        while True:
            rows = fetch(settings, client_id)
            if len(rows) >= n_ok or clock() >= deadline:
                break
            sleep(1)
        problems = evaluate(sent, rows, client_id)
    result.update(rows=len(rows) if not args.metrics_only else None, problems=problems, ok=not problems)
    return result, sent, rows


def report(result, sent, rows, args):
    if args.json:
        print(json.dumps(result))
        return
    if args.verbose:
        for r in rows:
            print(f"  {r['request_id']} waited {r['waited_ms']} ms, ran {r['ran_ms']} ms, prompt {r['prompt_tokens']}+{r['prompt_cached_tokens']} cached, "
                  f"completion {r['completion_tokens']}, prefill {r['prefill_tps']} tok/s, decode {r['decode_tps']} tok/s")
    for p in result["problems"]:
        print("PROBLEM " + p)
    where = "dispatcher counters" if result["mode"] == "metrics" else f"{result['rows']} rows in dispatcher.request_log"
    if result["ok"]:
        print(f"OK: {result['served']} of {result['requests']} requests served; {where}; client id {result['client_id']}")
    else:
        print(f"FAILED: {len(result['problems'])} problem(s); {result['served']} of {result['requests']} requests served; {where}; client id {result['client_id']}")


def main(argv=None, fetch=fetch_rows):
    args = build_parser().parse_args(argv)
    try:
        result, sent, rows = run(args, fetch)
    except ToolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    report(result, sent, rows, args)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
