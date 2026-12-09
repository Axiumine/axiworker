#!/usr/bin/env python3
"""Validate the generated dashboards: structure, every PromQL expression, every SQL statement.

  python3 grafana/tools/validate_dashboards.py                 structure + PromQL (needs promtool in PATH or --promtool)
  python3 grafana/tools/validate_dashboards.py --sql           also run every SQL statement on a throwaway PostgreSQL

What it checks, for each dashboards/*.json and dashboards/library/*.json:
- structure: unique panel ids, one datasource per type, library files declare their inputs and require every panel type used;
- PromQL: each expression (Grafana variables replaced by plain values) goes through `promtool check rules` as a recording rule, and
  every metric name it uses exists in the dispatcher or exporter code (a rename there breaks the dashboard here, so it must fail here;
  the engine-independent names localworker_engine_* come from the NORMALIZED table of the exporter's adapters, found the same way);
  the dashboard for other engines (localworker-engine.json) must not use a llama.cpp-only series (localworker_llamacpp_*, localworker_llama_slot_*);
- SQL (--sql): `initdb` makes a cluster in a temporary directory that listens on 127.0.0.1 only, with the table of
  dispatcher/schema.sql part 4 and synthetic rows (ids, times and counts only); every panel and variable statement is run with its
  Grafana macros expanded, with all sessions and with an empty list, on a full and on an empty table, and its result is checked
  (first column `time` and ascending for time series, rows where the synthetic data has them). The cluster is removed at the end.
Exit status 0 = everything passed. Standard library only; psql is used for the SQL, initdb/pg_ctl come from --pg-bin.
"""
import argparse
import csv
import glob
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
GRAFANA = os.path.dirname(HERE)
ROOT = os.path.dirname(GRAFANA)
errors = []


def fail(msg):
    errors.append(msg)
    print("FAIL", msg)


def all_panels(d):
    for p in d["panels"]:
        yield p
        yield from p.get("panels", [])


def targets(d):
    """(where, target) of every panel query; variable queries come from variables()."""
    for p in all_panels(d):
        for t in p.get("targets", []):
            yield f"panel {p['id']} '{p.get('title', '')}'", t


def variables(d):
    for v in d.get("templating", {}).get("list", []):
        q = v.get("query")
        yield f"variable '{v['name']}'", (q if isinstance(q, str) else (q or {}).get("query", "")), v


def check_structure(name, d):
    ids = [p["id"] for p in all_panels(d)]
    if len(ids) != len(set(ids)):
        fail(f"{name}: duplicate panel ids")
    refs = {}

    def walk(o):
        if isinstance(o, dict):
            if set(o) == {"type", "uid"} and isinstance(o["uid"], str):
                refs.setdefault(o["type"], set()).add(o["uid"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(d["panels"])
    walk(d.get("templating", {}))
    for typ, uids in refs.items():
        if len(uids) != 1:
            fail(f"{name}: datasource type {typ} uses several uids {sorted(uids)}")
    library = "__inputs" in d
    for typ, uids in refs.items():
        uid = next(iter(uids))
        if library and not (uid.startswith("${DS_") and any(i["name"] == uid[2:-1] for i in d["__inputs"])):
            fail(f"{name}: library datasource {typ} must be a declared ${{DS_...}} input, found {uid}")
        if not library and uid.startswith("${"):
            fail(f"{name}: provisioning dashboard holds a library reference {uid}")
    if library:
        used = {p["type"] for p in all_panels(d) if p["type"] != "row"}
        required = {r["id"] for r in d["__requires"] if r["type"] == "panel"}
        if used - required:
            fail(f"{name}: __requires misses panel types {sorted(used - required)}")
        if d.get("links"):
            fail(f"{name}: library dashboard must have no links")
    return refs


# ----------------------------------------------------------------------------------------------------------------- PromQL
def known_metrics():
    names = set()
    for f in glob.glob(os.path.join(ROOT, "dispatcher", "*.py")) + glob.glob(os.path.join(ROOT, "exporter", "*.py")):
        names |= set(re.findall(r'["\']((?:dispatcher|localworker)_[a-z0-9_]+)["\']', open(f).read()))
    sample = os.path.join(ROOT, "exporter", "testdata", "llama_metrics_sample.txt")
    if os.path.exists(sample):
        names |= {"localworker_llamacpp_" + m.replace(":", "_") for m in re.findall(r"llamacpp:([a-z_]+)", open(sample).read())}
    return names


METRIC_RE = re.compile(r"\b((?:dispatcher|localworker)_[a-z0-9_]+)\b")


def promql(expr):
    """Grafana variables and macros replaced by plain values."""
    for k, v in (("$__rate_interval", "5m"), ("$__interval", "1m"), ("$__range", "6h"), ("$instance", ".*")):
        expr = expr.replace(k, v)
    return expr


def check_promql(files, promtool):
    known = known_metrics()
    exprs = []
    for name, d in files:
        for where, t in targets(d):
            if "expr" in t:
                exprs.append((name, where, t["expr"]))
        for where, q, v in variables(d):
            m = re.fullmatch(r"label_values\(\s*(\w+)\s*,\s*(\w+)\s*\)", q)
            if v.get("type") == "query" and m:
                exprs.append((name, where, m.group(1)))
    seen = set()
    for name, where, e in exprs:
        for m in METRIC_RE.findall(e):
            base = re.sub(r"_(bucket|sum|count)$", "", m)
            if m not in known and base not in known and (name, m) not in seen:
                seen.add((name, m))
                fail(f"{name}: {where}: metric {m} is not defined in dispatcher/ or exporter/")
    for name, where, e in exprs:
        if os.path.basename(name).startswith("localworker-engine") and re.search(r"localworker_(llamacpp|llama_slot)_", e):
            fail(f"{name}: {where}: the dashboard for other engines uses a llama.cpp-only series")
    uniq = sorted({promql(e) for _, _, e in exprs})
    rules = {"groups": [{"name": "dash", "rules": [{"record": f"dash:r{i}", "expr": e} for i, e in enumerate(uniq)]}]}
    tmp = tempfile.mkdtemp(prefix="axiworker-promql-")
    try:
        path = os.path.join(tmp, "rules.yml")
        with open(path, "w") as f:
            json.dump(rules, f)  # JSON is valid YAML
        r = subprocess.run([promtool, "check", "rules", path], capture_output=True, text=True)
        if r.returncode != 0:
            fail("promtool rejected an expression:\n" + (r.stdout + r.stderr).strip())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"PromQL: {len(exprs)} expressions ({len(uniq)} distinct) checked with promtool, {len(seen)} unknown metric names")


# ----------------------------------------------------------------------------------------------------------------------- SQL
def expand_sql(sql, clients):
    """Grafana macros and variables, the way the PostgreSQL datasource expands them (6 hour range, 1 minute interval)."""
    sql = sql.replace("$__interval", "1m")
    sql = re.sub(r"\$__timeFilter\((\w+)\)", r"\1 BETWEEN now() - interval '6 hours' AND now()", sql)
    sql = re.sub(r"\$__timeGroupAlias\((\w+),\s*1m\)", r'floor(extract(epoch from \1)/60)*60 AS "time"', sql)
    quoted = ",".join("'%s'" % c for c in clients)
    return sql.replace("$client", quoted).replace("$queue", "'LIGHT','SECOND'" if clients else "")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


TABLE_RE = re.compile(r"CREATE TABLE IF NOT EXISTS dispatcher\.request_log \(.*?\n\);", re.S)
INDEX_RE = re.compile(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS request_log\w* ON dispatcher\.request_log[^;]*;")
SYNTHETIC = """
INSERT INTO dispatcher.request_log (ts, request_id, client_id, queue, model, priority, stream, outcome, http_status, enqueued_at,
  waited_ms, ran_ms, total_ms, prompt_tokens, prompt_cached_tokens, completion_tokens, prefill_tps, decode_tps, prompt_ms, predicted_ms, host)
SELECT t, md5(i::text)::uuid, 'session-' || (i % 3), CASE WHEN i % 10 = 0 THEN 'SECOND' ELSE 'LIGHT' END, 'worker', 1, i % 2 = 0,
  CASE WHEN i % 17 = 0 THEN 'error' WHEN i % 11 = 0 THEN 'dropped' ELSE 'served' END, CASE WHEN i % 11 = 0 THEN 504 ELSE 200 END, t,
  (i * 37 % 90000) + 1, CASE WHEN i % 11 = 0 THEN NULL ELSE 400 + (i * 13 % 2500) END, NULL,
  CASE WHEN i % 7 = 0 THEN NULL ELSE 1000 + i END, CASE WHEN i % 7 = 0 THEN NULL ELSE i % 800 END,
  CASE WHEN i % 7 = 0 THEN NULL ELSE 5 + i % 60 END, CASE WHEN i % 7 = 0 THEN NULL ELSE 4700 + i % 400 END,
  CASE WHEN i % 7 = 0 THEN NULL ELSE 250 + i % 100 END, NULL, NULL, 'worker1'
FROM (SELECT i, now() - (i * interval '70 seconds') AS t FROM generate_series(1, 240) i) s;
UPDATE dispatcher.request_log SET total_ms = waited_ms + COALESCE(ran_ms, 0);
"""


class Cluster:
    """A throwaway PostgreSQL: own directory, 127.0.0.1 only, own port, removed by close()."""

    def __init__(self, bindir):
        self.bin = bindir
        self.dir = tempfile.mkdtemp(prefix="axiworker-pg-")
        self.port = free_port()
        self.data = os.path.join(self.dir, "data")
        self.run("initdb", "-D", self.data, "-A", "trust", "-E", "UTF8", "--no-instructions")
        opts = f"-c listen_addresses=127.0.0.1 -c port={self.port} -c unix_socket_directories={self.dir} -c fsync=off"
        self.run("pg_ctl", "-D", self.data, "-l", os.path.join(self.dir, "log"), "-w", "-o", opts, "start")

    def run(self, tool, *args):
        r = subprocess.run([os.path.join(self.bin, tool), *args], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"{tool} failed: {(r.stdout + r.stderr).strip()}")

    def psql(self, db, sql, copy=False):
        stmt = f"COPY ({sql}) TO STDOUT WITH CSV HEADER" if copy else sql
        r = subprocess.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(self.port), "-d", db, "-c", stmt],
                           capture_output=True, text=True, env={**os.environ, "PGGSSENCMODE": "disable", "PGSSLMODE": "disable"})
        return r.returncode, r.stdout, r.stderr.strip()

    def close(self):
        try:
            subprocess.run([os.path.join(self.bin, "pg_ctl"), "-D", self.data, "-m", "immediate", "-w", "stop"], capture_output=True)
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)


def find_pg_bin():
    for d in sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True):
        if os.path.exists(os.path.join(d, "initdb")):
            return d
    return None


def check_sql(files, pg_bin, schema):
    text = open(schema).read()
    ddl = "CREATE SCHEMA IF NOT EXISTS dispatcher;\n" + TABLE_RE.search(text).group(0) + "\n" + "\n".join(INDEX_RE.findall(text))
    stmts = []
    for name, d in files:
        for where, t in targets(d):
            if "rawSql" in t:
                stmts.append((name, where, t["rawSql"], t.get("format", "time_series")))
        for where, q, v in variables(d):
            if v.get("datasource", {}).get("type") == "grafana-postgresql-datasource":
                stmts.append((name, where, q, "table"))
    cl = Cluster(pg_bin)
    try:
        for db in ("rl_full", "rl_empty"):
            rc, _, err = cl.psql("postgres", f"CREATE DATABASE {db}")
            if rc:
                raise RuntimeError("create database: " + err)
            rc, _, err = cl.psql(db, ddl)
            if rc:
                raise RuntimeError("schema: " + err)
        rc, _, err = cl.psql("rl_full", SYNTHETIC)
        if rc:
            raise RuntimeError("synthetic rows: " + err)
        runs = 0
        for name, where, sql, fmt in stmts:
            for db, clients in (("rl_full", ["session-0", "session-1", "session-2"]), ("rl_full", []), ("rl_empty", ["session-0"]), ("rl_empty", [])):
                rc, out, err = cl.psql(db, expand_sql(sql, clients), copy=True)
                runs += 1
                if rc:
                    fail(f"{name}: {where} ({db}, {len(clients)} sessions): {err}")
                    continue
                rows = list(csv.reader(io.StringIO(out)))
                head, body = rows[0], rows[1:]
                if db == "rl_full" and clients and not body:
                    fail(f"{name}: {where}: no rows on the synthetic data")
                if fmt == "time_series" and head[0] != "time":
                    fail(f"{name}: {where}: time series must start with a column named time, found {head[0]!r}")
                if fmt == "time_series" and body and [r[0] for r in body] != sorted(r[0] for r in body):
                    fail(f"{name}: {where}: time series rows are not in ascending time order")
        print(f"SQL: {len(stmts)} statements, {runs} runs on PostgreSQL {os.path.basename(os.path.dirname(pg_bin))}")
    finally:
        cl.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--promtool", default=shutil.which("promtool"), help="path of promtool (default: from PATH)")
    ap.add_argument("--sql", action="store_true", help="also run the SQL statements on a throwaway PostgreSQL")
    ap.add_argument("--pg-bin", default=find_pg_bin(), help="directory with initdb and pg_ctl (default: newest /usr/lib/postgresql/*/bin)")
    ap.add_argument("--schema", default=os.path.join(ROOT, "dispatcher", "schema.sql"), help="schema file that holds the request_log table")
    a = ap.parse_args()
    paths = sorted(glob.glob(os.path.join(GRAFANA, "dashboards", "*.json")) + glob.glob(os.path.join(GRAFANA, "dashboards", "library", "*.json")))
    files = [(os.path.relpath(p, GRAFANA), json.load(open(p))) for p in paths]
    if not files:
        fail("no dashboards found")
    for name, d in files:
        check_structure(name, d)
    if not a.promtool:
        fail("promtool not found (use --promtool)")
    else:
        check_promql(files, a.promtool)
    if a.sql:
        if not a.pg_bin:
            fail("no PostgreSQL binaries found (use --pg-bin)")
        else:
            check_sql([(n, d) for n, d in files if json.dumps(d).count("grafana-postgresql-datasource")], a.pg_bin, a.schema)
    print("OK" if not errors else f"{len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
