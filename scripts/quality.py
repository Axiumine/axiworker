#!/usr/bin/env python3
"""Quality gates for Axiworker.

    python3 scripts/quality.py gate qodana [--linter NAME] [--results-dir DIR] [--dry-run] [-- QODANA_ARGS...]

The qodana gate runs the Qodana CLI on the repository. The Qodana Cloud project
token (QODANA_TOKEN) is read through scripts/secrets.py (Infisical first, then the
environment, then .env) and handed to Qodana only in the process environment: never
on a command line, and every line the child prints is filtered so the value cannot
reach this script's output. Connection settings for Infisical are removed from the
child's environment.

Exit codes: 0 gate passed, 1 gate failed (Qodana's own code is shown), 2 the secret
or the configuration is unusable, 3 the qodana program is not installed.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent

TOKEN_NAME = "QODANA_TOKEN"

EXIT_PASS, EXIT_FAIL, EXIT_SECRET, EXIT_MISSING_TOOL = 0, 1, 2, 3


def load_secrets_module():
    """Load scripts/secrets.py by path. It must not be imported as "secrets": that
    name belongs to the standard library."""
    spec = importlib.util.spec_from_file_location("axiworker_secrets", SCRIPTS_DIR / "secrets.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["axiworker_secrets"] = module
    spec.loader.exec_module(module)
    return module


def build_qodana_command(program, repo_root, linter=None, results_dir=None, extra=()):
    """The qodana command line. It never holds the token."""
    cmd = [program, "scan", "--project-dir", str(repo_root), "--print-problems"]
    if linter:
        cmd += ["--linter", linter]
    if results_dir:
        cmd += ["--results-dir", str(results_dir)]
    cmd += list(extra)
    return cmd


def run_filtered(cmd, env, cwd, hidden, out):
    """Run cmd, copy its output to out line by line with `hidden` replaced. Returns its exit code."""
    proc = subprocess.Popen(
        cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", bufsize=1,
    )
    try:
        for line in proc.stdout:
            if hidden:
                line = line.replace(hidden, "[redacted]")
            out.write(line)
            out.flush()
    finally:
        proc.stdout.close()
    return proc.wait()


def gate_qodana(args, environ=None, store=None, out=None, err=None) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    mod = load_secrets_module()
    store = store or mod.SecretStore(environ=environ)
    try:
        token = store.get(TOKEN_NAME)
    except mod.SecretError as exc:
        print(f"quality: gate qodana cannot start: {exc}", file=err)
        print("quality: see docs/quality.md (Owner steps) to put QODANA_TOKEN in Infisical", file=err)
        return EXIT_SECRET
    # Look the program up on the PATH the process really has.
    base_env = dict(os.environ if environ is None else environ)
    program = shutil.which("qodana", path=base_env.get("PATH"))
    if not program:
        print("quality: the qodana program is not installed (https://www.jetbrains.com/help/qodana/qodana-cli.html)", file=err)
        return EXIT_MISSING_TOOL
    cmd = build_qodana_command(program, REPO_ROOT, args.linter, args.results_dir, args.extra)
    if args.dry_run:
        print("quality: dry run, token resolved, nothing started", file=out)
        print("quality: would run: " + " ".join(cmd), file=out)
        print(f"quality: {TOKEN_NAME} would be passed in the process environment only", file=out)
        return EXIT_PASS
    child_env = store.child_env([], base=base_env)
    child_env[TOKEN_NAME] = token
    print("quality: running " + " ".join(cmd), file=out)
    code = run_filtered(cmd, child_env, REPO_ROOT, token, out)
    if code == 0:
        print("quality: gate qodana passed", file=out)
        return EXIT_PASS
    print(f"quality: gate qodana failed (qodana exit code {code})", file=err)
    return EXIT_FAIL


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Axiworker quality gates")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_gate = sub.add_parser("gate", help="run one gate")
    gates = p_gate.add_subparsers(dest="gate", required=True)
    p_q = gates.add_parser("qodana", help="static analysis with Qodana (needs QODANA_TOKEN)")
    p_q.add_argument("--linter", help="override the linter of qodana.yaml, for example qodana-python")
    p_q.add_argument("--results-dir", help="where Qodana writes its results (default: its own cache directory)")
    p_q.add_argument("--dry-run", action="store_true", help="resolve the token and show the command, run nothing")
    p_q.add_argument("extra", nargs="*", help="after --: extra arguments for qodana scan")
    args = parser.parse_args(argv)
    return gate_qodana(args)


if __name__ == "__main__":
    sys.exit(main())
