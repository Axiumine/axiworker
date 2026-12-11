"""Tests for scripts/changed_files.py.

Run:  python3 -I -m unittest discover -s scripts/tests -p test_changed_files.py
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "changed_files.py")

spec = importlib.util.spec_from_file_location("changed_files", SCRIPT)
mod = importlib.util.module_from_spec(spec)
sys.modules["changed_files"] = mod
spec.loader.exec_module(mod)

GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(cwd: str, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def write(root: str, rel: str, text: str) -> None:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class DocsOnly(unittest.TestCase):
    def test_markdown_files_only(self):
        self.assertTrue(mod.docs_only(["README.md"]))
        self.assertTrue(mod.docs_only(["README.md", "docs/known-issues.md", "CHANGELOG.md"]))
        self.assertTrue(mod.docs_only(["docs/benchmarks/bonsai-8b/README.md"]))

    def test_nothing_changed_is_not_documentation_only(self):
        self.assertFalse(mod.docs_only([]))
        self.assertFalse(mod.docs_only([""]))

    def test_any_other_file_runs_everything(self):
        self.assertFalse(mod.docs_only(["README.md", "dispatcher/dispatcher.py"]))
        self.assertFalse(mod.docs_only(["docs/benchmarks/x/data/gpu/q/run.json"]))
        self.assertFalse(mod.docs_only([".github/workflows/ci.yml"]))
        self.assertFalse(mod.docs_only(["LICENSE"]))
        self.assertFalse(mod.docs_only(["notes.md.txt"]))

    def test_markdown_inside_the_npm_package_runs_everything(self):
        self.assertFalse(mod.docs_only(["mcp/README.md"]))
        self.assertFalse(mod.docs_only(["README.md", "mcp/README.md"]))
        self.assertTrue(mod.docs_only(["docs/mcp/README.md"]))


class WithAGitRepository(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        git(self.root, "init", "-q", "-b", "dev")
        write(self.root, "README.md", "one\n")
        write(self.root, "tool.py", "print(1)\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "base")
        self.base = git(self.root, "rev-parse", "HEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, message: str) -> str:
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)
        return git(self.root, "rev-parse", "HEAD")

    def env(self, head: str, event: str = "pull_request") -> dict:
        return {"EVENT_NAME": event, "PR_BASE": self.base, "PR_HEAD": head}

    def test_a_markdown_change_skips_the_heavy_jobs(self):
        write(self.root, "README.md", "two\n")
        write(self.root, "docs/new.md", "x\n")
        head = self.commit("docs")
        self.assertEqual(mod.changed_paths(self.base, head, self.root), ["README.md", "docs/new.md"])
        self.assertFalse(mod.decide(self.env(head), self.root))

    def test_a_code_change_runs_everything(self):
        write(self.root, "README.md", "two\n")
        write(self.root, "tool.py", "print(2)\n")
        self.assertTrue(mod.decide(self.env(self.commit("both")), self.root))

    def test_a_python_file_renamed_to_markdown_runs_everything(self):
        os.rename(os.path.join(self.root, "tool.py"), os.path.join(self.root, "tool.md"))
        head = self.commit("rename")
        self.assertEqual(sorted(mod.changed_paths(self.base, head, self.root)), ["tool.md", "tool.py"])
        self.assertTrue(mod.decide(self.env(head), self.root))

    def test_a_change_made_on_the_base_branch_does_not_count(self):
        # The head branch only edits Markdown; the base branch moved on with code. The three-dot diff looks at the head side only.
        git(self.root, "checkout", "-q", "-b", "topic")
        write(self.root, "README.md", "topic\n")
        head = self.commit("docs on topic")
        git(self.root, "checkout", "-q", "dev")
        write(self.root, "tool.py", "print(3)\n")
        moved = self.commit("code on dev")
        env = {"EVENT_NAME": "pull_request", "PR_BASE": moved, "PR_HEAD": head}
        self.assertFalse(mod.decide(env, self.root))

    def test_a_push_runs_everything(self):
        write(self.root, "README.md", "two\n")
        head = self.commit("docs")
        self.assertTrue(mod.decide(self.env(head, event="push"), self.root))
        self.assertTrue(mod.decide(self.env(head, event="schedule"), self.root))
        self.assertTrue(mod.decide({}, self.root))

    def test_an_unreadable_diff_runs_everything(self):
        self.assertTrue(mod.decide({"EVENT_NAME": "pull_request", "PR_BASE": "0" * 40, "PR_HEAD": "1" * 40}, self.root))
        self.assertTrue(mod.decide({"EVENT_NAME": "pull_request"}, self.root))

    def test_the_script_prints_one_line_for_the_workflow_output(self):
        write(self.root, "README.md", "two\n")
        head = self.commit("docs")
        r = subprocess.run([sys.executable, "-I", SCRIPT], cwd=self.root, env={**GIT_ENV, **self.env(head)}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "code=false\n")
        self.assertIn("README.md", r.stderr)


if __name__ == "__main__":
    unittest.main()
