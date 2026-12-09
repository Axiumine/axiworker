"""Tests of grafana_api.py and of the API mode of deploy-grafana.sh against a fake Grafana on 127.0.0.1 (no real Grafana, no network).

Run:  python3 -I -m unittest discover -s grafana/deploy -p 'test_*.py'
"""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import grafana_api  # noqa: E402

DASHBOARDS = os.path.join(HERE, "..", "dashboards")
API_VALUE = "glsa_testvalue_0123456789abcdefABCDEF"


def write_private(path, text):
    """A throwaway file of a test directory, mode 0600, with a synthetic value."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


class FakeGrafana(ThreadingHTTPServer):
    """Folders, dashboards by uid and a log of every request (method, path, whether the token was right)."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.folders = []
        self.dashboards = {}
        self.log = []
        self.token = API_VALUE
        self.leaked = False       # set when the token shows up anywhere but in the Authorization header
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    def stop(self):
        self.shutdown()
        self.server_close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, doc):
        raw = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def handle_any(self, method):
        srv = self.server
        authed = self.headers.get("Authorization") == "Bearer " + srv.token
        doc = self.body() if method == "POST" else None
        srv.log.append((method, self.path, authed, doc))
        if srv.token in self.path or (doc is not None and srv.token in json.dumps(doc)):
            srv.leaked = True
        if not authed:
            return self.reply(401, {"message": "invalid API key"})
        if method == "GET" and self.path.startswith("/api/folders"):
            return self.reply(200, srv.folders)
        if method == "POST" and self.path == "/api/folders":
            f = {"uid": "f%d" % (len(srv.folders) + 1), "title": doc["title"]}
            srv.folders.append(f)
            return self.reply(200, f)
        if method == "GET" and self.path.startswith("/api/dashboards/uid/"):
            d = srv.dashboards.get(self.path.rsplit("/", 1)[1])
            if d is None:
                return self.reply(404, {"message": "Dashboard not found"})
            return self.reply(200, {"dashboard": d["dashboard"], "meta": {"folderUid": d["folderUid"]}})
        if method == "POST" and self.path == "/api/dashboards/db":
            d = doc["dashboard"]
            if d.get("id") is not None or doc.get("overwrite") is not True:
                return self.reply(400, {"message": "bad request"})
            version = srv.dashboards.get(d["uid"], {}).get("version", 0) + 1
            srv.dashboards[d["uid"]] = {"dashboard": d, "folderUid": doc.get("folderUid"), "version": version}
            return self.reply(200, {"status": "success", "uid": d["uid"], "version": version})
        return self.reply(404, {"message": "not found"})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")


class ApiCase(unittest.TestCase):
    def setUp(self):
        self.srv = FakeGrafana()
        self.addCleanup(self.srv.stop)
        self.tmp = tempfile.mkdtemp(prefix="gapi-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.token_file = os.path.join(self.tmp, "token")
        write_private(self.token_file, API_VALUE + "\n")
        self.files = [os.path.join(DASHBOARDS, n) for n in ("localworker.json", "localworker-requests.json")]

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = grafana_api.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def deploy(self, *extra, backup=None, url=None):
        return self.run_cli("deploy", "--url", url or self.srv.url, "--token-file", self.token_file, "--folder", "Local worker",
                            "--backup-dir", backup or os.path.join(self.tmp, "bk"), *extra, *self.files)

    def posts(self):
        return [e for e in self.srv.log if e[0] == "POST"]


class DeployTests(ApiCase):
    def test_creates_the_folder_and_both_dashboards(self):
        code, out, err = self.deploy()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([f["title"] for f in self.srv.folders], ["Local worker"])
        self.assertEqual(sorted(self.srv.dashboards), ["localworker", "localworker-requests"])
        for d in self.srv.dashboards.values():
            self.assertEqual(d["folderUid"], "f1")
            self.assertIsNone(d["dashboard"]["id"])
        self.assertIn("DEPLOYED dashboard localworker-requests", out)

    def test_an_existing_folder_is_reused_and_old_dashboards_are_saved(self):
        self.srv.folders.append({"uid": "keep", "title": "Local worker"})
        self.srv.dashboards["localworker"] = {"dashboard": {"uid": "localworker", "title": "old", "id": 7}, "folderUid": "keep", "version": 3}
        bk = os.path.join(self.tmp, "bk")
        code, out, _ = self.deploy(backup=bk)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.srv.folders), 1)
        saved = os.path.join(bk, "localworker.json")
        with open(saved) as f:
            self.assertEqual(json.load(f)["dashboard"]["title"], "old")
        self.assertEqual(stat.S_IMODE(os.stat(saved).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(bk).st_mode), 0o700)
        self.assertFalse(os.path.exists(os.path.join(bk, "localworker-requests.json")))     # nothing to save: it was new
        self.assertEqual(self.srv.dashboards["localworker"]["version"], 4)

    def test_restore_puts_the_saved_dashboards_back(self):
        self.srv.dashboards["localworker"] = {"dashboard": {"uid": "localworker", "title": "old", "id": 7}, "folderUid": "keep", "version": 1}
        bk = os.path.join(self.tmp, "bk")
        self.assertEqual(self.deploy(backup=bk)[0], 0)
        self.assertNotEqual(self.srv.dashboards["localworker"]["dashboard"]["title"], "old")
        code, out, _ = self.run_cli("restore", "--url", self.srv.url, "--token-file", self.token_file, bk)
        self.assertEqual(code, 0)
        self.assertEqual(self.srv.dashboards["localworker"]["dashboard"]["title"], "old")
        self.assertEqual(self.srv.dashboards["localworker"]["folderUid"], "keep")
        self.assertIn("restored dashboard localworker", out)

    def test_a_dry_run_only_reads(self):
        code, out, _ = self.deploy("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(self.posts(), [])
        self.assertIn("nothing was changed", out)
        self.assertIn("create folder", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "bk")))

    def test_a_wrong_token_fails_and_is_not_shown(self):
        write_private(self.token_file, "glsa_wrong_value_000000000000\n")
        code, out, err = self.deploy()
        self.assertEqual(code, 1)
        self.assertIn("HTTP 401", err)
        self.assertNotIn("glsa_wrong", out + err)
        self.assertNotIn(API_VALUE, out + err)

    def test_the_token_only_travels_in_the_authorization_header(self):
        self.assertEqual(self.deploy()[0], 0)
        self.assertFalse(self.srv.leaked)
        self.assertTrue(all(e[2] for e in self.srv.log))

    def test_the_library_form_is_refused(self):
        lib = os.path.join(self.tmp, "lib.json")
        with open(lib, "w") as f:
            json.dump({"uid": "x", "title": "x", "__inputs": []}, f)
        code, _, err = self.run_cli("deploy", "--url", self.srv.url, "--token-file", self.token_file, "--folder", "F", "--backup-dir", self.tmp, lib)
        self.assertEqual(code, 1)
        self.assertIn("grafana.com form", err)
        self.assertEqual(self.posts(), [])

    def test_an_unreachable_grafana_is_a_clean_error(self):
        code, out, err = self.deploy(url="http://127.0.0.1:9")
        self.assertEqual(code, 1)
        self.assertIn("cannot reach Grafana", err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn(API_VALUE, out + err)

    def test_a_bad_token_file_is_refused(self):
        for text in ("", "two words\n", "\n"):
            write_private(self.token_file, text)
            code, _, err = self.deploy()
            self.assertEqual(code, 1, repr(text))
            self.assertNotIn("two words", err)
        self.assertEqual(self.srv.log, [])


@unittest.skipUnless(shutil.which("bash") and shutil.which("python3"), "needs bash and python3")
class ScriptApiMode(ApiCase):
    def script(self, *extra):
        cmd = ["bash", os.path.join(HERE, "deploy-grafana.sh"), "--skip-datasources", "--dashboards-mode", "api", "--api-url", self.srv.url,
               "--api-token-file", self.token_file, "--api-backup-dir", os.path.join(self.tmp, "api-bk"), *extra]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60)

    def test_the_script_deploys_through_the_api_and_rolls_back(self):
        self.srv.dashboards["localworker"] = {"dashboard": {"uid": "localworker", "title": "old", "id": 1}, "folderUid": None, "version": 1}
        r = self.script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(self.srv.dashboards), ["localworker", "localworker-requests"])
        self.assertNotIn(API_VALUE, r.stdout + r.stderr)
        self.assertFalse(self.srv.leaked)
        (stamp,) = os.listdir(os.path.join(self.tmp, "api-bk"))
        back = self.script("--rollback-api", os.path.join(self.tmp, "api-bk", stamp))
        self.assertEqual(back.returncode, 0, back.stdout + back.stderr)
        self.assertEqual(self.srv.dashboards["localworker"]["dashboard"]["title"], "old")

    def test_the_script_dry_run_does_not_write(self):
        r = self.script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.posts(), [])
        self.assertIn("nothing was changed", r.stdout)

    def test_the_script_refuses_an_empty_token_file(self):
        write_private(self.token_file, "")
        r = self.script()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.srv.log, [])


if __name__ == "__main__":
    unittest.main()
