"""Tests for scripts/check_private_refs.py.

Every bad sample is assembled at run time from pieces, so this file never holds a real-looking
address, token or path of its own: it passes the scan it tests, and GitHub push protection.

Run:  python3 -I -m unittest discover -s scripts/tests -p test_check_private_refs.py
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "check_private_refs.py")

spec = importlib.util.spec_from_file_location("check_private_refs", SCRIPT)
mod = importlib.util.module_from_spec(spec)
sys.modules["check_private_refs"] = mod
spec.loader.exec_module(mod)

GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "author@example.com",
    "GIT_COMMITTER_NAME": "Test Committer",
    "GIT_COMMITTER_EMAIL": "committer@example.com",
}


def ip(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


LAN = ".l" + "an"


def home(name: str) -> str:
    return "/" + "home/" + name


def rand_hex(seed: str, n: int = 64) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:n]


def rand_mixed(seed: str, n: int) -> str:
    digest = hashlib.sha256(seed.encode()).digest() * 3
    import base64
    return base64.b64encode(digest).decode().replace("+", "A").replace("/", "B").rstrip("=")[:n]


def rules(text: str, denylist=()) -> list[str]:
    return [f.rule for f in mod.scan_text("sample", text, list(denylist))]


class Repo:
    """A throwaway git repository with isolated configuration."""

    def __init__(self, tmp: str, name: str = "repo"):
        self.path = os.path.join(tmp, name)
        os.makedirs(self.path)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, env: dict | None = None, cwd: str | None = None) -> str:
        r = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd or self.path, env=env or GIT_ENV, capture_output=True, text=True)
        if r.returncode != 0:
            raise AssertionError(f"git {args}: {r.stderr}")
        return r.stdout

    def write(self, rel: str, content: str | bytes) -> str:
        full = os.path.join(self.path, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb" if isinstance(content, bytes) else "w") as f:
            f.write(content)
        return full

    def commit(self, message: str, env: dict | None = None) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, env=env)
        return self.git("rev-parse", "HEAD").strip()

    def denylist(self, *lines: str) -> None:
        d = os.path.join(self.path, ".git", "info")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "denylist"), "w") as f:
            f.write("\n".join(lines) + "\n")

    def run(self, *args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", SCRIPT, *args], cwd=cwd or self.path, env=GIT_ENV, capture_output=True, text=True)


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)


class RuleTests(unittest.TestCase):
    def test_private_ipv4_ranges_are_flagged(self):
        for addr in (ip(10, 1, 2, 3), ip(10, 255, 255, 255), ip(172, 16, 0, 1), ip(172, 31, 255, 254), ip(192, 168, 0, 10), ip(100, 64, 1, 1)):
            with self.subTest(addr=addr):
                self.assertEqual(rules(f"host = {addr}"), ["private-ipv4"])

    def test_private_ipv4_inside_other_text_is_flagged(self):
        self.assertEqual(rules(f"url: http://{ip(192, 168, 1, 5)}:8080/x"), ["private-ipv4"])
        self.assertEqual(rules(f"::ffff:{ip(10, 0, 0, 1)}"), ["private-ipv4"])
        self.assertEqual(rules(f"connect to {ip(10, 0, 0, 1)}."), ["private-ipv4"])

    def test_allowed_ipv4(self):
        for addr in (ip(127, 0, 0, 1), ip(0, 0, 0, 0), ip(192, 0, 2, 7), ip(198, 51, 100, 9), ip(203, 0, 113, 200), ip(8, 8, 8, 8),
                     ip(172, 15, 0, 1), ip(172, 32, 0, 1), ip(192, 169, 0, 1), ip(100, 63, 0, 1), ip(100, 128, 0, 1)):
            with self.subTest(addr=addr):
                self.assertEqual(rules(f"host = {addr}"), [])

    def test_ipv4_lookalikes_are_not_addresses(self):
        for text in (f"version {ip(1, 10, 2, 3)}.4", f"v{ip(10, 1, 2, 3)}", f"{ip(10, 300, 1, 1)}", "10.1.2", f"{ip(10, 1, 2, 3)}.7", f"build {ip(10, 0, 0, 1)}x"):
            with self.subTest(text=text):
                self.assertEqual(rules(text), [])

    def test_generic_private_blocks_in_network_notation_are_fine(self):
        blocks = [f"{ip(*b[:4])}/{b[4]}" for b in ((10, 0, 0, 0, 8), (172, 16, 0, 0, 12), (192, 168, 0, 0, 16), (100, 64, 0, 0, 10))]
        self.assertEqual(rules("private ranges: " + ", ".join(blocks)), [])
        self.assertEqual(rules(f"subnet {ip(192, 168, 7, 0)}/24"), ["private-ipv4"])

    def test_lan_hostnames(self):
        self.assertEqual(rules("ssh " + "db1.example" + LAN), ["lan-hostname"])
        self.assertEqual(rules("http://" + "box" + LAN + ":8080/x"), ["lan-hostname"])
        self.assertEqual(rules("HOST=" + "NAS" + LAN.upper()), ["lan-hostname"])
        for ok in ("a plan.language", "land.language", "the " + LAN + " suffix", "lan.example.com", "scan.landing", "plan.landing"):
            with self.subTest(ok=ok):
                self.assertEqual(rules(ok), [])

    def test_local_paths(self):
        self.assertEqual(rules("path = " + "/" + "media/" + "disk1/models"), ["local-path"])
        self.assertEqual(rules("cd " + "/home/" + "alice/work"), ["local-path"])
        self.assertEqual(rules("cd " + "/Users/" + "bob/src"), ["local-path"])
        self.assertEqual(rules('"' + "/home/" + 'carol"'), ["local-path"])

    def test_placeholder_paths_are_fine(self):
        for ok in (home("user") + "/.config/x", home("example") + "/x", home("runner") + "/work/repo", home("<name>") + "/x", "/Users/<you>/x", "/opt/axiworker", "/etc/axiworker/x.conf",
                   "https://example.com/media/logo.png", "src/ho" + "me/alice.py", home(""), "/" + "media/"):
            with self.subTest(ok=ok):
                self.assertEqual(rules(ok), [])

    def test_email(self):
        self.assertEqual(rules("contact " + "alice" + "@corp-mail.io"), ["email"])
        self.assertEqual(rules("From: bob.smith+tag" + "@gmail.com>"), ["email"])
        self.assertEqual(rules("x" + "@" + "box" + LAN), ["email", "lan-hostname"])

    def test_allowed_email(self):
        for ok in ("user@example.com", "ops@example.org", "a@sub.example.com", "x@b.test", "x@b.invalid",
                   "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>", "12345+name@users.noreply.github.com", "git@github.com:org/repo.git",
                   "lodash@4.17.21", "pkg@1.2.3-rc.1", "actions/checkout@v4.2.2", "uses: actions/checkout@" + "a" * 40 + " # v4.2.2", "@types/node", "email me @ home"):
            with self.subTest(ok=ok):
                self.assertEqual(rules(ok), [])

    def test_url_user_info_that_spells_an_address_is_not_a_mailbox(self):
        self.assertEqual(rules("http://" + ip(127, 0, 0, 1) + "@evil.example.com/v1"), [])
        self.assertEqual(rules("http://alice" + "@corp-mail.io/v1"), ["email"])

    def test_pem_private_key(self):
        for kind in ("", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED ", "DSA "):
            with self.subTest(kind=kind):
                self.assertEqual(rules("-----BEGIN " + kind + "PRIVATE KEY-----"), ["private-key"])
        self.assertEqual(rules("-----BEGIN PGP " + "PRIVATE KEY BLOCK-----"), ["private-key"])
        self.assertEqual(rules("-----BEGIN CERTIFICATE-----"), [])
        self.assertEqual(rules("-----BEGIN PUBLIC KEY-----"), [])

    def test_service_tokens(self):
        cases = {
            "aws-access-key": "AKIA" + "ABCDEFGHIJKLMNOP",
            "github-token": "ghp_" + rand_mixed("g1", 36),
            "github-token ": "github_pat_" + rand_mixed("g2", 60),
            "slack-token": "xox" + "b-1234567890-abcdefghijkl",
            "google-api-key": "AIza" + rand_mixed("g3", 35),
        }
        for rule, token in cases.items():
            with self.subTest(rule=rule):
                self.assertEqual(rules(f"value {token} end"), [rule.strip()])

    def test_gho_and_other_github_prefixes(self):
        for prefix in ("gho_", "ghu_", "ghs_", "ghr_"):
            with self.subTest(prefix=prefix):
                self.assertEqual(rules(prefix + rand_mixed(prefix, 36)), ["github-token"])

    def test_api_key_shape(self):
        self.assertEqual(rules("sk-" + rand_mixed("k1", 40)), ["api-key"])
        self.assertEqual(rules("sk-ant-" + rand_mixed("k2", 60)), ["api-key"])
        self.assertEqual(rules("task-" + rand_mixed("k3", 40)), [])
        self.assertEqual(rules("sk-learn-is-a-long-descriptive-name-of-a-package"), [])

    def test_jwt(self):
        token = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + "." + "abcdefghijklmnop"
        self.assertEqual(rules("Authorization " + token), ["jwt"])
        self.assertEqual(rules("eyJ.only.one"), [])

    def test_bearer_token(self):
        self.assertEqual(rules("Authorization: Bearer " + rand_mixed("b1", 40)), ["bearer-token"])
        self.assertEqual(rules("Authorization: Bearer $TOKEN"), [])
        self.assertEqual(rules("Authorization: Bearer <token>"), [])
        self.assertEqual(rules("the bearer token authentication scheme"), [])

    def test_assigned_secrets(self):
        value = rand_hex("s1", 64)
        for text in (f"api_key = {value}", f'"password": "{value}"', f"SECRET_TOKEN: {value}", f"aws_secret_access_key={rand_mixed('s2', 40)}",
                     f"client_secret => '{rand_mixed('s3', 44)}'"):
            with self.subTest(text=text[:20]):
                self.assertEqual(rules(text), ["assigned-secret"])

    def test_assigned_values_that_are_not_secrets(self):
        for ok in ("key_file = /etc/axiworker/secrets/the-engine-key-file-with-a-long-name.txt", "api_key = os.environ['SOME_VARIABLE_NAME_THAT_IS_LONG_ENOUGH_TO_MATCH']",
                   "password_file: " + "a" * 60, "token = " + "0" * 64, "secret: ${{ secrets.SOME_SECRET_NAME_WHICH_IS_QUITE_LONG_INDEED_YES }}",
                   "checksum: " + rand_hex("c1"), "PROMETHEUS_SHA256: " + rand_hex("c2"), "api_key = short", "key = abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz",
                   "monkey: " + "BananaSplitWithSprinkles" * 3):
            with self.subTest(ok=ok[:30]):
                self.assertEqual(rules(ok), [])

    def test_url_credentials(self):
        self.assertEqual(rules("postgres://app:" + rand_mixed("u1", 20) + "@db.example.com/x"), ["url-credentials"])
        for ok in ("postgres://user:password@db.example.com/x", "https://user:${DB_PASSWORD}@example.com", "https://user:<password>@example.com", "https://user:xxxx@example.com",
                   "mysql://root:changeme@localhost", "http://user:pw@127.0.0.1/v1", "https://example.com/path", "git+https://github.com/org/repo"):
            with self.subTest(ok=ok):
                self.assertEqual(rules(ok), [])

    def test_two_rules_on_one_line_are_both_reported(self):
        self.assertEqual(sorted(rules(f"{ip(10, 0, 0, 5)} " + "/home/" + "dave/x")), ["local-path", "private-ipv4"])


class SuppressionTests(unittest.TestCase):
    def test_same_line_marker(self):
        line = f"host = {ip(192, 168, 1, 1)}  # private-refs: ignore"
        self.assertEqual(rules(line), [])
        self.assertEqual(rules(f"host = {ip(192, 168, 1, 1)}  // private-refs: ignore (test of the address check)"), [])

    def test_marker_covers_only_its_line(self):
        text = f"a = {ip(10, 0, 0, 1)}  # private-refs: ignore\nb = {ip(10, 0, 0, 2)}\n"
        found = mod.scan_text("f", text, [])
        self.assertEqual([(f.line, f.rule) for f in found], [(2, "private-ipv4")])

    def test_ignore_next_marker(self):
        text = f"# private-refs: ignore-next\nhost = {ip(10, 0, 0, 1)}\nother = {ip(10, 0, 0, 2)}\n"
        found = mod.scan_text("f", text, [])
        self.assertEqual([(f.line, f.rule) for f in found], [(3, "private-ipv4")])

    def test_ignore_next_marker_line_itself_is_not_ignored(self):
        text = f"# private-refs: ignore-next {ip(10, 0, 0, 9)}\n"
        self.assertEqual([f.rule for f in mod.scan_text("f", text, [])], ["private-ipv4"])


class OutputTests(TmpCase):
    def test_findings_name_file_line_and_rule_but_never_the_value(self):
        r = Repo(self.tmp)
        token = "ghp_" + rand_mixed("o1", 36)
        address = ip(192, 168, 44, 55)
        email = "someone" + "@corp-mail.io"
        r.write("a.txt", f"ok\nok\ntoken = {token}\nhost {address}\nmail {email}\n")
        r.commit("add")
        p = r.run()
        self.assertEqual(p.returncode, 1)
        out = p.stdout + p.stderr
        self.assertIn("a.txt:3:", p.stdout)
        self.assertIn("github-token", p.stdout)
        self.assertIn("a.txt:4:", p.stdout)
        self.assertIn("private-ipv4", p.stdout)
        self.assertIn("a.txt:5:", p.stdout)
        self.assertIn("email", p.stdout)
        for secret in (token, token[:12], address, email, "corp-mail"):
            self.assertNotIn(secret, out)

    def test_clean_tree_exits_zero(self):
        r = Repo(self.tmp)
        r.write("a.txt", "hello\n" + ip(192, 0, 2, 1) + "\n")
        r.commit("add")
        p = r.run()
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertIn("ok:", p.stderr)


class FileScanTests(TmpCase):
    def setUp(self):
        super().setUp()
        self.repo = Repo(self.tmp)

    def test_default_scans_tracked_files_only(self):
        self.repo.write("tracked.txt", f"x {ip(10, 1, 1, 1)}\n")
        self.repo.commit("add")
        self.repo.write("untracked.txt", f"x {ip(10, 2, 2, 2)}\n")
        p = self.repo.run()
        self.assertEqual(p.returncode, 1)
        self.assertIn("tracked.txt:1:", p.stdout)
        self.assertNotIn("untracked.txt", p.stdout)

    def test_staged_new_file_is_scanned(self):
        self.repo.write("a.txt", "fine\n")
        self.repo.commit("add")
        self.repo.write("new.txt", f"x {ip(10, 1, 1, 1)}\n")
        self.repo.git("add", "new.txt")
        self.assertEqual(self.repo.run().returncode, 1)

    def test_explicit_paths_scan_untracked_files(self):
        self.repo.write("a.txt", "fine\n")
        self.repo.commit("add")
        bad = self.repo.write("bad.txt", f"x {ip(10, 1, 1, 1)}\n")
        p = self.repo.run(bad)
        self.assertEqual(p.returncode, 1)
        self.assertIn("bad.txt:1:", p.stdout)
        self.assertEqual(self.repo.run("a.txt").returncode, 0)

    def test_directory_argument_scans_tracked_files_below_it(self):
        self.repo.write("sub/bad.txt", f"x {ip(10, 1, 1, 1)}\n")
        self.repo.write("other/bad.txt", f"x {ip(10, 1, 1, 1)}\n")
        self.repo.commit("add")
        p = self.repo.run("sub")
        self.assertEqual(p.returncode, 1)
        self.assertIn("sub/bad.txt:1:", p.stdout)
        self.assertNotIn("other/", p.stdout)

    def test_directory_outside_a_repository_is_walked(self):
        d = os.path.join(self.tmp, "plain")
        os.makedirs(os.path.join(d, ".git"))
        os.makedirs(os.path.join(d, "x"))
        with open(os.path.join(d, "x", "bad.txt"), "w") as f:
            f.write(f"x {ip(10, 1, 1, 1)}\n")
        with open(os.path.join(d, ".git", "hidden.txt"), "w") as f:
            f.write(f"x {ip(10, 1, 1, 1)}\n")
        p = subprocess.run([sys.executable, "-I", SCRIPT, d], cwd=self.tmp, env=GIT_ENV, capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn(os.path.join("x", "bad.txt") + ":1:", p.stdout)
        self.assertNotIn("hidden.txt", p.stdout)

    def test_binary_files_are_skipped(self):
        self.repo.write("blob.bin", b"\x00\x01\x02 " + f"x {ip(10, 1, 1, 1)}".encode())
        self.repo.commit("add")
        self.assertEqual(self.repo.run().returncode, 0)

    def test_license_file_is_skipped(self):
        self.repo.write("LICENSE", f"x {ip(10, 1, 1, 1)}\n")
        self.repo.write("docs/LICENSE", f"x {ip(10, 1, 1, 1)}\n")
        self.repo.commit("add")
        p = self.repo.run()
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("\nLICENSE:", "\n" + p.stdout)
        self.assertIn("docs/LICENSE:1:", p.stdout)

    def test_deleted_tracked_file_and_symlink_do_not_break_the_scan(self):
        self.repo.write("gone.txt", "x\n")
        self.repo.write("real.txt", f"x {ip(10, 1, 1, 1)}\n")
        os.symlink("real.txt", os.path.join(self.repo.path, "link.txt"))
        self.repo.commit("add")
        os.remove(os.path.join(self.repo.path, "gone.txt"))
        p = self.repo.run()
        self.assertEqual(p.returncode, 1)
        self.assertIn("real.txt:1:", p.stdout)
        self.assertNotIn("link.txt", p.stdout)

    def test_missing_path_is_a_usage_error(self):
        self.repo.write("a.txt", "x\n")
        self.repo.commit("add")
        p = self.repo.run("nope.txt")
        self.assertEqual(p.returncode, 2)
        self.assertIn("no such file", p.stderr)

    def test_outside_a_repository_without_paths_is_a_usage_error(self):
        d = os.path.join(self.tmp, "norepo")
        os.makedirs(d)
        p = subprocess.run([sys.executable, "-I", SCRIPT], cwd=d, env={**GIT_ENV, "GIT_CEILING_DIRECTORIES": self.tmp}, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)

    def test_a_very_long_line_is_scanned_quickly(self):
        long_line = ("a-b_c." * 200000) + "\n" + ("A1b2" * 300000) + "@" + "\n" + ("key=" * 100000) + "\n"
        self.repo.write("long.txt", long_line)
        self.repo.commit("add")
        start = time.monotonic()
        p = self.repo.run()
        self.assertLess(time.monotonic() - start, 30)
        self.assertIn(p.returncode, (0, 1))


class DenylistTests(TmpCase):
    def setUp(self):
        super().setUp()
        self.repo = Repo(self.tmp)
        self.repo.write("a.txt", "the machine is called Zorbulax here\nnothing else\n")
        self.repo.commit("add")

    def test_missing_denylist_is_skipped_with_a_notice(self):
        p = self.repo.run()
        self.assertEqual(p.returncode, 0)
        self.assertIn("no denylist", p.stderr)

    def test_literal_and_regex_lines_case_insensitive(self):
        self.repo.denylist("# comment", "", "zorbulax")
        p = self.repo.run()
        self.assertEqual(p.returncode, 1)
        self.assertIn("a.txt:1:", p.stdout)
        self.assertIn("denylist", p.stdout)
        self.assertNotIn("orbulax", p.stdout + p.stderr)
        self.repo.denylist(r"zor[b]ul\w+x")
        self.assertEqual(self.repo.run().returncode, 1)
        self.repo.denylist("# only a comment", "   ", "unrelated")
        self.assertEqual(self.repo.run().returncode, 0)

    def test_comment_lines_are_not_patterns(self):
        self.repo.denylist("# zorbulax")
        self.assertEqual(self.repo.run().returncode, 0)

    def test_invalid_regex_is_used_as_literal(self):
        self.repo.write("b.txt", "price is C++ (really)\n")
        self.repo.commit("more")
        self.repo.denylist("C++ (really")
        p = self.repo.run()
        self.assertEqual(p.returncode, 1)
        self.assertIn("b.txt:1:", p.stdout)

    def test_pattern_matching_the_empty_string_is_skipped(self):
        self.repo.denylist("x*")
        p = self.repo.run()
        self.assertEqual(p.returncode, 0)
        self.assertIn("empty string", p.stderr)

    def test_file_names_are_checked(self):
        self.repo.write("notes-for-zorbulax.txt", "clean\n")
        self.repo.commit("more")
        self.repo.denylist("for-zorbulax")
        p = self.repo.run()
        self.assertEqual(p.returncode, 1)
        self.assertIn("notes-for-zorbulax.txt:0:", p.stdout)
        self.assertIn("file name", p.stdout)

    def test_denylist_found_from_a_worktree(self):
        wt = os.path.join(self.tmp, "wt")
        self.repo.git("worktree", "add", "-q", wt, "-b", "side")
        self.repo.denylist("zorbulax")
        p = self.repo.run(cwd=wt)
        self.assertEqual(p.returncode, 1)
        self.assertIn("a.txt:1:", p.stdout)
        self.assertNotIn("no denylist", p.stderr)

    def test_denylist_option_overrides_the_default(self):
        other = os.path.join(self.tmp, "other-list.txt")
        with open(other, "w") as f:
            f.write("nothing else\n")
        p = self.repo.run("--denylist", other)
        self.assertEqual(p.returncode, 1)
        self.assertIn("a.txt:2:", p.stdout)

    def test_denylist_applies_to_commit_messages(self):
        self.repo.commit("work for zorbulax")
        self.repo.denylist("zorbulax")
        p = self.repo.run("--commits", "HEAD~1..HEAD")
        self.assertEqual(p.returncode, 1)
        self.assertIn("commit ", p.stdout)
        self.assertNotIn("a.txt", p.stdout)

    def test_compile_denylist_unit(self):
        pats, warns = mod.compile_denylist(["Foo", "# c", "", "(bad", "a*"])
        self.assertEqual(len(pats), 2)
        self.assertTrue(pats[0].search("xfoox"))
        self.assertTrue(pats[1].search("(bad"))
        self.assertEqual(len(warns), 1)


class CommitTests(TmpCase):
    def setUp(self):
        super().setUp()
        self.repo = Repo(self.tmp)
        self.repo.write("a.txt", "fine\n")
        self.base = self.repo.commit("feat: first change")

    def test_clean_messages_pass(self):
        self.repo.commit("feat: second change\n\nplain words only\n\nCo-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>")
        p = self.repo.run("--commits", f"{self.base}..HEAD")
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertIn("commit messages", p.stderr)

    def test_bad_message_is_reported_with_commit_and_line(self):
        sha = self.repo.commit("fix: change\n\nbody line\nsee " + "/home/" + "erin/notes and " + ip(10, 3, 3, 3))
        p = self.repo.run("--commits", f"{self.base}..HEAD")
        self.assertEqual(p.returncode, 1)
        self.assertIn(f"commit {sha[:12]}:4:", p.stdout)
        self.assertIn("local-path", p.stdout)
        self.assertIn("private-ipv4", p.stdout)
        self.assertNotIn("erin", p.stdout + p.stderr)

    def test_only_the_range_is_scanned(self):
        self.repo.commit("old: " + ip(10, 3, 3, 3))
        mid = self.repo.git("rev-parse", "HEAD").strip()
        self.repo.commit("new: clean")
        self.assertEqual(self.repo.run("--commits", f"{mid}..HEAD").returncode, 0)
        self.assertEqual(self.repo.run("--commits", f"{self.base}..HEAD").returncode, 1)

    def test_single_commit_range(self):
        sha = self.repo.commit("bad: " + ip(10, 3, 3, 3))
        self.assertEqual(self.repo.run("--commits", f"{sha}^!").returncode, 1)
        self.assertEqual(self.repo.run("--commits", f"{self.base}^!").returncode, 0)

    def test_sign_off_of_the_commit_author(self):
        me, other = "dev" + "@corp-mail.io", "else" + "@corp-mail.io"
        env = {**GIT_ENV, "GIT_AUTHOR_EMAIL": me}
        self.repo.commit(f"fix: a\n\nSigned-off-by: Dev <{me}>", env=env)
        self.assertEqual(self.repo.run("--commits", "HEAD^!").returncode, 0, "the author's own address is already public")
        for body in (f"Signed-off-by: Else <{other}>", f"mail {me}", f"Signed-off-by: Dev {other} <{me}>"):
            self.repo.commit(f"fix: b\n\n{body}", env=env)
            self.assertEqual(self.repo.run("--commits", "HEAD^!").returncode, 1, body)
        self.repo.denylist("Dev")
        self.repo.commit(f"fix: c\n\nSigned-off-by: Dev <{me}>", env=env)
        self.assertEqual(self.repo.run("--commits", "HEAD^!").returncode, 1, "the denylist still sees the line")

    def test_author_and_committer_identity_is_not_checked(self):
        env = {**GIT_ENV, "GIT_AUTHOR_EMAIL": "dev" + "@" + "box" + LAN, "GIT_COMMITTER_EMAIL": "dev" + "@corp-mail.io",
               "GIT_AUTHOR_NAME": "Alice " + "Realname", "GIT_COMMITTER_NAME": "Alice " + "Realname"}
        self.repo.commit("chore: clean message", env=env)
        p = self.repo.run("--commits", f"{self.base}..HEAD")
        self.assertEqual(p.returncode, 0)

    def test_commits_only_by_default_but_paths_add_a_file_scan(self):
        self.repo.write("bad.txt", f"x {ip(10, 1, 1, 1)}\n")
        self.repo.commit("feat: file with a bad line")
        only = self.repo.run("--commits", f"{self.base}..HEAD")
        self.assertEqual(only.returncode, 0)
        both = self.repo.run("--commits", f"{self.base}..HEAD", "bad.txt")
        self.assertEqual(both.returncode, 1)
        self.assertIn("bad.txt:1:", both.stdout)

    def test_bad_range_is_a_usage_error(self):
        p = self.repo.run("--commits", "no-such-ref..HEAD")
        self.assertEqual(p.returncode, 2)
        self.assertIn("error:", p.stderr)

    def test_range_that_looks_like_an_option_is_refused(self):
        p = self.repo.run("--commits", "--output=/tmp/x")
        self.assertEqual(p.returncode, 2)
        p = self.repo.run("--commits=--all")
        self.assertEqual(p.returncode, 2)


class SelfScanTests(unittest.TestCase):
    def test_the_script_and_its_tests_pass_their_own_scan(self):
        p = subprocess.run([sys.executable, "-I", SCRIPT, SCRIPT, os.path.abspath(__file__)], cwd=HERE, env=GIT_ENV, capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (0, ""), p.stdout + p.stderr)


class HelperTests(unittest.TestCase):
    def test_looks_random(self):
        self.assertTrue(mod.looks_random(rand_hex("h1", 40)))
        self.assertTrue(mod.looks_random(rand_mixed("h2", 44)))
        self.assertFalse(mod.looks_random("a" * 60))
        self.assertFalse(mod.looks_random("/etc/axiworker/credentials/some/long/path/name"))
        self.assertFalse(mod.looks_random("this-is-a-long-descriptive-name-without-any-digits-in-it"))
        self.assertFalse(mod.looks_random(rand_hex("h3", 20)))

    def test_email_allowed(self):
        self.assertTrue(mod.email_allowed("a@example.com", "example.com"))
        self.assertTrue(mod.email_allowed("noreply@anthropic.com", "anthropic.com"))
        self.assertTrue(mod.email_allowed("support@github.com", "github.com"))   # the Signed-off-by line of Dependabot commits
        self.assertFalse(mod.email_allowed("someone" + "@anthropic.com", "anthropic.com"))
        self.assertFalse(mod.email_allowed("a" + "@corp-mail.io", "corp-mail.io"))


if __name__ == "__main__":
    unittest.main()
