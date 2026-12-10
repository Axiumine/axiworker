#!/usr/bin/env python3
"""Clean-room test of the library dashboards: import them into a throwaway Grafana and check that every panel shows data.

  python3 -I grafana/library/cleanroom/cleanroom.py [--grafana-image IMAGE] [--prometheus-image IMAGE] [--screenshots DIR]

What it builds, all on 127.0.0.1 with random ports, nothing of your real Grafana, Prometheus or database is touched:
- PostgreSQL (initdb from --pg-bin, own temporary directory) with the table dispatcher.request_log of dispatcher/schema.sql and
  3,600 SYNTHETIC rows (ids, times, counts; no prompts or answers) and a login that can only SELECT;
- Prometheus (Docker) with 6 hours of SYNTHETIC history written by `promtool tsdb create-blocks-from openmetrics` and a scrape job
  against a tiny server in this process, so the data is live too (series: synth.py);
- Grafana (Docker, anonymous admin on loopback only), two datasources, and the three files of grafana/dashboards/library/ imported through
  POST /api/dashboards/import with the inputs DS_PROMETHEUS and DS_POSTGRESQL mapped, as the import page does.
Then, for each panel and variable query, the same query goes through /api/ds/query and must return data without an error; with
--screenshots a Playwright container opens all three dashboards in the real UI, reports panels that show an error or no data, and writes
the PNG files. Containers and the database are removed at the end, also after a failure. Exit status 0 = every panel renders data.
Needs: docker, promtool, PostgreSQL server binaries (default /usr/lib/postgresql/*/bin) and network access to pull the images once.
"""
import argparse
import http.server
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
GRAFANA_DIR = os.path.dirname(os.path.dirname(HERE))
LIB_DIR = os.path.join(GRAFANA_DIR, "dashboards", "library")
PROM_DS, PG_DS = "cleanroom-prometheus", "cleanroom-pg"
sys.path.insert(0, HERE)
import synth  # noqa: E402


def load_validator():
    spec = importlib.util.spec_from_file_location("validate_dashboards", os.path.join(GRAFANA_DIR, "tools", "validate_dashboards.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------------------------------------------- PostgreSQL
SYNTHETIC_ROWS = """
SELECT setseed(0.42);
INSERT INTO dispatcher.request_log (ts, request_id, client_id, queue, model, priority, stream, outcome, http_status, enqueued_at,
  waited_ms, ran_ms, total_ms, prompt_tokens, prompt_cached_tokens, completion_tokens, prefill_tps, decode_tps, prompt_ms, predicted_ms, host)
SELECT t, md5(i::text || 'synthetic')::uuid, 'agent-session-' || lpad((1 + floor(r4 * r4 * 12))::text, 2, '0'),
  CASE WHEN r3 < 0.06 THEN 'SECOND' ELSE 'LIGHT' END, 'worker', CASE WHEN r3 > 0.9 AND r3 < 0.97 THEN 2 ELSE 1 END, r3 < 0.5,
  outcome, CASE outcome WHEN 'served' THEN 200 WHEN 'error' THEN 502 ELSE 504 END,
  t - make_interval(secs => (waited_ms + COALESCE(ran_ms, 0)) / 1000.0),
  waited_ms, ran_ms, waited_ms + COALESCE(ran_ms, 0),
  CASE WHEN outcome = 'served' THEN ptok END, CASE WHEN outcome = 'served' THEN ctok END, CASE WHEN outcome = 'served' THEN otok END,
  CASE WHEN outcome = 'served' AND notimings = false THEN pre_tps END, CASE WHEN outcome = 'served' AND notimings = false THEN dec_tps END,
  CASE WHEN outcome = 'served' AND notimings = false THEN ptok / pre_tps * 1000 END,
  CASE WHEN outcome = 'served' AND notimings = false THEN otok / dec_tps * 1000 END, 'worker.example.com'
FROM (
  SELECT *,
    CASE outcome WHEN 'dropped' THEN round(30000 + r5 * 270000)::int
                 ELSE round(-ln(1 - r2) * (1500 + 16000 * (0.5 + 0.5 * sin(i / 150.0))))::int END AS waited_ms,
    CASE outcome WHEN 'served' THEN round(ptok / pre_tps * 1000 + otok / dec_tps * 1000 + 30 + r4 * 100)::int
                 WHEN 'error' THEN round(200 + r5 * 800)::int END AS ran_ms
  FROM (
    SELECT i, now() - i * interval '6 seconds' AS t, r1, r2, r3, r4, r5, r6,
      CASE WHEN r1 < 0.03 THEN 'dropped' WHEN r1 < 0.05 THEN 'error' ELSE 'served' END AS outcome,
      (r1 > 0.5 AND r1 < 0.52) AS notimings,
      round(200 + r5 * 3500)::int AS ptok, round(r6 * 2500)::int AS ctok, round(20 + r6 * r5 * 300)::int AS otok,
      (4300 + r5 * 900)::real AS pre_tps, (270 + r6 * 80)::real AS dec_tps
    FROM (SELECT i, random() r1, random() r2, random() r3, random() r4, random() r5, random() r6 FROM generate_series(1, 3600) i) g
  ) a
) b;
"""


def build_pg(pg_bin, schema):
    v = load_validator()
    text = open(schema).read()
    ddl = "CREATE SCHEMA IF NOT EXISTS dispatcher;\n" + v.TABLE_RE.search(text).group(0) + "\n" + "\n".join(v.INDEX_RE.findall(text))
    cl = v.Cluster(pg_bin)
    try:
        for sql, db in (("CREATE DATABASE axiworker", "postgres"), (ddl, "axiworker"), (SYNTHETIC_ROWS, "axiworker"),
                        ("CREATE ROLE grafana_llm_read LOGIN; GRANT USAGE ON SCHEMA dispatcher TO grafana_llm_read; "
                         "GRANT SELECT ON dispatcher.request_log TO grafana_llm_read; "
                         "ALTER ROLE grafana_llm_read SET default_transaction_read_only = on", "axiworker")):
            rc, _, err = cl.psql(db, sql)
            if rc:
                raise RuntimeError("PostgreSQL setup: " + err)
    except BaseException:
        cl.close()
        raise
    return cl


# ---------------------------------------------------------------------------------------------------------------- Prometheus
class Scrape(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = synth.exposition(time.time()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def docker(*args, check=True):
    r = subprocess.run(["docker", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {(r.stdout + r.stderr).strip()}")
    return r.stdout.strip()


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_json(method, url, body=None, timeout=60):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"message": raw.decode(errors="replace")[:500]}


def wait_for(url, what, seconds=120):
    end = time.time() + seconds
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(1)
    raise RuntimeError(f"{what} did not become ready at {url}")


# ------------------------------------------------------------------------------------------------------------------- the checks
def frames_rows(result):
    """Rows that hold at least one value that is not null (a count of 0 is data, a percentile of nothing is not)."""
    rows = 0
    for fr in result.get("frames", []):
        vals = fr.get("data", {}).get("values", [])
        n = max((len(v) for v in vals), default=0)
        rows += sum(1 for i in range(n) if any(i < len(v) and v[i] is not None for v in vals))
    return rows


def ds_query(grafana, queries):
    st, out = http_json("POST", grafana + "/api/ds/query", {"queries": queries, "from": "now-6h", "to": "now"})
    return st, out


def sql_list(values):
    return ",".join("'%s'" % v.replace("'", "''") for v in values)


def check_panels(grafana, uid, problems):
    st, d = http_json("GET", f"{grafana}/api/dashboards/uid/{uid}")
    if st != 200:
        problems.append(f"{uid}: cannot read the imported dashboard ({st})")
        return 0
    dash = d["dashboard"]
    text = json.dumps(dash)
    if "${DS_" in text or "__inputs" in dash:
        problems.append(f"{uid}: library inputs were not replaced by the import")
    # variables: run their queries first, as the page does, and substitute the All value
    subst = {}
    for var in dash.get("templating", {}).get("list", []):
        q = var["query"] if isinstance(var["query"], str) else var["query"].get("query", "")
        ds = var["datasource"]
        if ds["type"] == "prometheus":
            m = re.fullmatch(r"label_values\(\s*(\w+)\s*,\s*(\w+)\s*\)", q)
            st, r = ds_query(grafana, [{"refId": "V", "datasource": ds, "expr": f"count by ({m.group(2)}) ({m.group(1)})", "instant": True,
                                         "range": False, "format": "table"}])
            res = r.get("results", {}).get("V", {}) if st == 200 else {"error": str(r)}
            if res.get("error") or not frames_rows(res):
                problems.append(f"{uid}: variable {var['name']}: {res.get('error') or 'no values'}")
            subst["$" + var["name"]] = var.get("allValue") or ".*"
        else:
            sql = q.replace("$__interval", "1m")
            st, r = ds_query(grafana, [{"refId": "V", "datasource": ds, "rawSql": sql, "rawQuery": True, "editorMode": "code", "format": "table"}])
            res = r.get("results", {}).get("V", {}) if st == 200 else {"error": str(r)}
            values = (res["frames"][0]["data"]["values"][0] if res.get("frames") and res["frames"][0]["data"]["values"] else [])
            if res.get("error") or not values:
                problems.append(f"{uid}: variable {var['name']}: {res.get('error') or 'no values'}")
            subst["$" + var["name"]] = sql_list(values)
    n = 0
    for p in dash["panels"]:
        for t in p.get("targets", []):
            n += 1
            where = f"{uid}: panel {p['id']} '{p.get('title', '')}' query {t['refId']}"
            q = {"refId": t["refId"], "datasource": t["datasource"], "intervalMs": 30000, "maxDataPoints": 1000}
            if "expr" in t:
                expr = t["expr"]
                for k, v in subst.items():
                    expr = expr.replace(k, v)
                q.update({"expr": expr, "legendFormat": t.get("legendFormat", ""), "format": t.get("format", "time_series"),
                          "instant": bool(t.get("instant")), "range": t.get("range", True)})
            else:
                sql = t["rawSql"].replace("$__interval", "1m")
                for k, v in sorted(subst.items(), key=lambda kv: -len(kv[0])):
                    sql = sql.replace(k, v)
                q.update({"rawSql": sql, "rawQuery": True, "editorMode": "code", "format": t.get("format", "time_series")})
            st, r = ds_query(grafana, [q])
            res = r.get("results", {}).get(t["refId"], {}) if st == 200 else {"error": f"HTTP {st} {str(r)[:300]}"}
            if res.get("error"):
                problems.append(f"{where}: {res['error']}")
            elif frames_rows(res) == 0:
                problems.append(f"{where}: no data")
    return n


def main():
    v = load_validator()
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--grafana-image", default="grafana/grafana:13.0", help="Grafana image (default %(default)s)")
    ap.add_argument("--prometheus-image", default="prom/prometheus:v3.16.0", help="Prometheus image (default %(default)s)")
    ap.add_argument("--playwright-image", default="mcr.microsoft.com/playwright:v1.64.1-noble", help="image of the browser run for --screenshots")
    ap.add_argument("--playwright-version", default="1.64.1", help="npm version of playwright, must match the image")
    ap.add_argument("--pg-bin", default=v.find_pg_bin(), help="PostgreSQL server binaries (default: newest /usr/lib/postgresql/*/bin)")
    ap.add_argument("--schema", default=os.path.join(os.path.dirname(GRAFANA_DIR), "dispatcher", "schema.sql"))
    ap.add_argument("--promtool", default=shutil.which("promtool"))
    ap.add_argument("--dashboards", default=LIB_DIR, metavar="DIR", help="directory of the library dashboards to import (default: grafana/dashboards/library)")
    ap.add_argument("--screenshots", metavar="DIR", help="open the dashboards in a browser, check the panels there and write PNG files to DIR")
    ap.add_argument("--keep", action="store_true", help="leave everything running until you press Enter (look at it in a browser)")
    a = ap.parse_args()
    if not (a.pg_bin and a.promtool and shutil.which("docker")):
        print("needs docker, promtool and PostgreSQL server binaries (--pg-bin)", file=sys.stderr)
        return 2

    tag = secrets.token_hex(4)
    work = tempfile.mkdtemp(prefix="axiworker-cleanroom-")
    containers, cl, server = [], None, None
    problems = []
    try:
        print("PostgreSQL: starting with synthetic rows")
        cl = build_pg(a.pg_bin, a.schema)
        rc, out, _ = cl.psql("axiworker", "SELECT count(*) FROM dispatcher.request_log", copy=True)
        print("  rows:", out.split()[-1])

        print("Prometheus: writing 6 hours of synthetic history")
        now = time.time()
        om = os.path.join(work, "history.om")
        with open(om, "w") as f:
            f.write(synth.openmetrics(now - 6.2 * 3600, now - 10))
        data = os.path.join(work, "prom-data")
        os.makedirs(data)
        r = subprocess.run([a.promtool, "tsdb", "create-blocks-from", "openmetrics", om, data], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("promtool backfill failed: " + (r.stdout + r.stderr).strip()[-800:])
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Scrape)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        prom_port, graf_port = free_port(), free_port()
        cfg = os.path.join(work, "prometheus.yml")
        with open(cfg, "w") as f:
            f.write("global:\n  scrape_interval: 15s\nscrape_configs:\n  - job_name: synthetic\n    honor_labels: true\n    static_configs:\n"
                    f"      - targets: ['127.0.0.1:{server.server_address[1]}']\n")
        uidgid = f"{os.getuid()}:{os.getgid()}"
        containers.append(f"axiworker-cleanroom-prom-{tag}")
        docker("run", "-d", "--name", containers[-1], "--network", "host", "--user", uidgid, "-v", f"{data}:/prometheus", "-v", f"{cfg}:/etc/prometheus/prometheus.yml:ro",
               a.prometheus_image, "--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.path=/prometheus",
               f"--web.listen-address=127.0.0.1:{prom_port}", "--storage.tsdb.retention.time=1d")
        wait_for(f"http://127.0.0.1:{prom_port}/-/ready", "Prometheus")

        print("Grafana:", a.grafana_image)
        containers.append(f"axiworker-cleanroom-grafana-{tag}")
        env = {"GF_SERVER_HTTP_ADDR": "127.0.0.1", "GF_SERVER_HTTP_PORT": str(graf_port), "GF_AUTH_ANONYMOUS_ENABLED": "true",
               "GF_AUTH_ANONYMOUS_ORG_ROLE": "Admin", "GF_AUTH_DISABLE_LOGIN_FORM": "true", "GF_ANALYTICS_REPORTING_ENABLED": "false",
               "GF_ANALYTICS_CHECK_FOR_UPDATES": "false", "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES": "false", "GF_NEWS_NEWS_FEED_ENABLED": "false",
               "GF_SECURITY_DISABLE_GRAVATAR": "true", "GF_USERS_DEFAULT_THEME": "dark"}
        docker("run", "-d", "--name", containers[-1], "--network", "host", *[x for k, val in env.items() for x in ("-e", f"{k}={val}")], a.grafana_image)
        graf = f"http://127.0.0.1:{graf_port}"
        wait_for(graf + "/api/health", "Grafana")
        ver = http_json("GET", graf + "/api/health")[1].get("version")
        print("  version", ver)

        for body in ({"name": "Clean room Prometheus", "type": "prometheus", "uid": PROM_DS, "access": "proxy", "url": f"http://127.0.0.1:{prom_port}",
                      "jsonData": {"httpMethod": "POST", "timeInterval": "15s"}},
                     {"name": "Clean room PostgreSQL", "type": "grafana-postgresql-datasource", "uid": PG_DS, "access": "proxy",
                      "url": f"127.0.0.1:{cl.port}", "user": "grafana_llm_read", "database": "axiworker",
                      "jsonData": {"sslmode": "disable", "postgresVersion": 1600, "timescaledb": False, "maxOpenConns": 4}}):
            st, r = http_json("POST", graf + "/api/datasources", body)
            if st != 200:
                raise RuntimeError(f"datasource {body['name']}: {st} {r}")
        # the samples of the backfill end 10 s before now and the scrape job fills the rest: wait for the first scrape
        wait_for(f"http://127.0.0.1:{prom_port}/api/v1/query?query=dispatcher_upstream_up", "first scrape")
        time.sleep(20)

        total = 0
        for name, inputs in (("localworker", {"DS_PROMETHEUS": ("prometheus", PROM_DS)}),
                             ("localworker-engine", {"DS_PROMETHEUS": ("prometheus", PROM_DS)}),
                             ("localworker-requests", {"DS_POSTGRESQL": ("grafana-postgresql-datasource", PG_DS)})):
            dash = json.load(open(os.path.join(a.dashboards, name + ".json")))
            assert set(i["name"] for i in dash["__inputs"]) == set(inputs), "library inputs differ from the ones this test maps"
            body = {"dashboard": dash, "overwrite": True, "folderId": 0,
                    "inputs": [{"name": k, "type": "datasource", "pluginId": pid, "value": uid} for k, (pid, uid) in inputs.items()]}
            st, r = http_json("POST", graf + "/api/dashboards/import", body)
            if st != 200:
                problems.append(f"{name}: import failed: {st} {r}")
                continue
            print(f"imported {name}: {r.get('importedUrl')}")
            total += check_panels(graf, dash["uid"], problems)
        print(f"API check: {total} panel queries through /api/ds/query")

        if a.screenshots:
            os.makedirs(a.screenshots, exist_ok=True)
            shot = os.path.join(HERE, "shoot.mjs")
            r = subprocess.run(["docker", "run", "--rm", "--network", "host", "--ipc=host", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
                                "-v", f"{shot}:/work/shoot.mjs:ro",
                                "-v", f"{os.path.abspath(a.screenshots)}:/out", "-e", f"BASE={graf}", "-e", "OUT=/out",
                                a.playwright_image, "bash", "-c",
                                f"cd /tmp && npm init -y >/dev/null && npm install --no-audit --no-fund --silent playwright@{a.playwright_version} && "
                                f"cp /work/shoot.mjs . && node shoot.mjs"], capture_output=True, text=True)
            print(r.stdout.strip())
            if r.returncode:
                problems.append("browser check failed:\n" + (r.stdout + r.stderr).strip()[-2000:])

        if a.keep:
            print(f"Grafana at {graf} (anonymous admin). Press Enter to remove everything.")
            input()
    finally:
        for c in containers:
            docker("rm", "-f", c, check=False)
        if server:
            server.shutdown()
        if cl:
            cl.close()
        shutil.rmtree(work, ignore_errors=True)
    for p in problems:
        print("FAIL", p)
    print("OK: every panel renders data" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
