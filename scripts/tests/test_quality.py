"""Tests for scripts/quality.py: the qodana gate, with a fake qodana program and a fake Infisical."""
from __future__ import annotations

import argparse
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import fake_infisical as fake
from support import SCRIPTS_DIR, load_script

quality = load_script("axiworker_quality", "quality.py")

TOKEN = "qodana-cloud-token-VALUE-5c2e"  # made-up test value

FAKE_QODANA = """#!{python}
import json, os, sys
out = os.environ["FAKE_QODANA_OUT"]
with open(out, "w") as handle:
    json.dump({{
        "argv": sys.argv[1:],
        "token_in_env": os.environ.get("QODANA_TOKEN"),
        "infisical_vars": sorted(k for k in os.environ if k.startswith("INFISICAL_")),
        "cwd": os.getcwd(),
    }}, handle)
print("scanning with token", os.environ.get("QODANA_TOKEN"))
print("problems found:", os.environ.get("FAKE_QODANA_PROBLEMS", "0"))
sys.exit(int(os.environ.get("FAKE_QODANA_EXIT", "0")))
"""


class GateBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.record = self.tmp / "qodana-record.json"
        program = self.bin / "qodana"
        program.write_text(FAKE_QODANA.format(python=sys.executable), encoding="utf-8")
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
        self.dotenv = self.tmp / ".env"

    def environ(self, **extra):
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.tmp),
            "AXIWORKER_ENV_FILE": str(self.dotenv),
            "FAKE_QODANA_OUT": str(self.record),
        }
        env.update(extra)
        return env

    def args(self, **kw):
        values = {"linter": None, "results_dir": None, "dry_run": False, "extra": []}
        values.update(kw)
        return argparse.Namespace(**values)

    def run_gate(self, environ, **kw):
        out, err = io.StringIO(), io.StringIO()
        code = quality.gate_qodana(self.args(**kw), environ=environ, out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def recorded(self):
        return json.loads(self.record.read_text(encoding="utf-8"))

    def server(self, secrets=None, **kw):
        srv = fake.FakeInfisical({"QODANA_TOKEN": TOKEN} if secrets is None else secrets, **kw).start()
        self.addCleanup(srv.stop)
        return srv


class QodanaGate(GateBase):
    def test_token_from_infisical_goes_to_the_environment_only(self):
        srv = self.server()
        env = self.environ(**srv.settings())
        code, out, err = self.run_gate(env, linter="qodana-python-community", results_dir=self.tmp / "res", extra=["--baseline", "b.sarif"])
        self.assertEqual(code, 0, err)
        seen = self.recorded()
        self.assertEqual(seen["token_in_env"], TOKEN)
        self.assertNotIn(TOKEN, " ".join(seen["argv"]))
        self.assertEqual(seen["infisical_vars"], [])  # the machine identity does not reach qodana
        self.assertEqual(seen["argv"][:3], ["scan", "--project-dir", str(quality.REPO_ROOT)])
        self.assertIn("--print-problems", seen["argv"])
        self.assertEqual(seen["argv"][seen["argv"].index("--linter") + 1], "qodana-python-community")
        self.assertEqual(seen["argv"][seen["argv"].index("--results-dir") + 1], str(self.tmp / "res"))
        self.assertEqual(seen["argv"][-2:], ["--baseline", "b.sarif"])
        self.assertEqual(Path(seen["cwd"]).resolve(), quality.REPO_ROOT.resolve())
        # qodana echoed the token; the gate must not pass it on
        self.assertIn("scanning with token [redacted]", out)
        for text in (out, err):
            self.assertNotIn(TOKEN, text)
            self.assertNotIn(fake.CLIENT_SECRET, text)
        self.assertIn("gate qodana passed", out)

    def test_works_without_dotenv_in_a_fresh_checkout(self):
        srv = self.server()
        self.assertFalse(self.dotenv.exists())
        code, _, err = self.run_gate(self.environ(**srv.settings()))
        self.assertEqual(code, 0, err)

    def test_failing_scan_fails_the_gate(self):
        srv = self.server()
        code, out, err = self.run_gate(self.environ(**srv.settings(), FAKE_QODANA_EXIT="255", FAKE_QODANA_PROBLEMS="3"))
        self.assertEqual(code, 1)
        self.assertIn("problems found: 3", out)
        self.assertIn("exit code 255", err)
        self.assertNotIn(TOKEN, out + err)

    def test_token_from_environment_and_dotenv(self):
        code, _, err = self.run_gate(self.environ(QODANA_TOKEN=TOKEN))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded()["token_in_env"], TOKEN)
        self.record.unlink()
        self.dotenv.write_text(f"QODANA_TOKEN={TOKEN}\n", encoding="utf-8")
        code, _, err = self.run_gate(self.environ())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded()["token_in_env"], TOKEN)

    def test_no_token_anywhere_stops_before_qodana(self):
        code, out, err = self.run_gate(self.environ())
        self.assertEqual(code, 2)
        self.assertIn("QODANA_TOKEN: missing", err)
        self.assertFalse(self.record.exists())

    def test_infisical_missing_secret_does_not_fall_back(self):
        srv = self.server({"OTHER": "x-value"})
        env = self.environ(**srv.settings(), QODANA_TOKEN="from-the-environment-VALUE-11")
        code, out, err = self.run_gate(env)
        self.assertEqual(code, 2)
        self.assertIn("not found in Infisical", err)
        self.assertFalse(self.record.exists())
        self.assertNotIn("from-the-environment-VALUE-11", out + err)

    def test_infisical_unreachable_stops_before_qodana(self):
        env = self.environ(**self.server().settings(INFISICAL_URL=fake.closed_port_url()), QODANA_TOKEN=TOKEN)
        code, _, err = self.run_gate(env)
        self.assertEqual(code, 2)
        self.assertIn("unreachable", err)
        self.assertFalse(self.record.exists())

    def test_wrong_identity_stops_before_qodana(self):
        srv = self.server()
        code, _, err = self.run_gate(self.environ(**srv.settings(INFISICAL_CLIENT_SECRET="wrong-client-secret-9d1")))
        self.assertEqual(code, 2)
        self.assertIn("auth", err)
        self.assertNotIn("wrong-client-secret-9d1", err)
        self.assertFalse(self.record.exists())

    def test_qodana_not_installed(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        code, _, err = self.run_gate(self.environ(PATH=str(empty), QODANA_TOKEN=TOKEN))
        self.assertEqual(code, 3)
        self.assertIn("not installed", err)

    def test_dry_run_resolves_the_token_and_runs_nothing(self):
        srv = self.server()
        code, out, err = self.run_gate(self.environ(**srv.settings()), dry_run=True, linter="qodana-python-community")
        self.assertEqual(code, 0, err)
        self.assertFalse(self.record.exists())
        self.assertIn("would run:", out)
        self.assertIn("--linter qodana-python-community", out)
        self.assertNotIn(TOKEN, out + err)
        self.assertEqual(len(srv.requests), 2)  # login and one read: the token was really resolved

    def test_build_command_never_holds_a_token(self):
        cmd = quality.build_qodana_command("/usr/bin/qodana", "/repo", None, None, ())
        self.assertEqual(cmd, ["/usr/bin/qodana", "scan", "--project-dir", "/repo", "--print-problems"])

    def test_command_line_entry_point(self):
        srv = self.server()
        env = self.environ(**srv.settings())
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPTS_DIR / "quality.py"), "gate", "qodana", "--dry-run"],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(TOKEN, done.stdout + done.stderr)
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPTS_DIR / "quality.py"), "gate", "qodana", "--linter", "qodana-python-community"],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("[redacted]", done.stdout)
        self.assertNotIn(TOKEN, done.stdout + done.stderr)
        self.assertEqual(self.recorded()["token_in_env"], TOKEN)


if __name__ == "__main__":
    unittest.main()
