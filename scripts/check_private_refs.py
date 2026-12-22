#!/usr/bin/env python3
"""Scan a repository for private references before they reach a public branch.

Fails (exit 1) when a file or a commit message holds:

  private-ipv4      an address in 10/8, 172.16/12, 192.168/16 or 100.64/10 (carrier-grade NAT)
                    (loopback, 0.0.0.0 and the documentation ranges 192.0.2.0/24, 198.51.100.0/24
                    and 203.0.113.0/24 are fine; so is a whole block written in network notation,
                    such as the first of the list above with its zero host part)
  lan-hostname      a host name in the lan top-level domain
  local-path        a /media/<name> path, or /home/<name> or /Users/<name> other than a placeholder
  email             an e-mail address that is not on the allowlist (example.com, example.org, ...)
  private-key       a PEM private key header
  aws-access-key, github-token, slack-token, api-key, google-api-key, jwt, bearer-token
                    values shaped like those credentials
  assigned-secret   a long random-looking value assigned to a name that contains key, token,
                    secret, password or credential
  url-credentials  user:password@ inside a URL (placeholder passwords are fine)
  denylist          a line of the per-machine denylist (see below)

Usage:
  check_private_refs.py                  scan every tracked file of the repository
  check_private_refs.py PATH [PATH ...]  scan these files, or the tracked files under these directories
  check_private_refs.py --commits RANGE  scan the commit messages of a git revision range
                                         (alone: commits only; together with paths: both)
  --denylist FILE                        use this denylist instead of the untracked one

The denylist is an UNTRACKED file, .git/info/denylist of the repository (found with
`git rev-parse --git-path info/denylist`, so it works in worktrees): one case-insensitive regular
expression or literal per line, blank lines and lines starting with # ignored. It is where the
names that must never appear (people, machines, domains) live; this tracked script holds only
generic patterns. Without the file that check is skipped with a notice.

Output is "path:line:column: rule: description". The matched value itself is never printed.
Author and committer names and e-mail addresses of commits are not checked, only the messages. A
Signed-off-by line that repeats the address of the commit's own author or committer shows nothing
new, so that address is not a finding; any other address is.

Suppress a documented false positive with the marker  private-refs: ignore  on the same line
(in any comment syntax), or  private-refs: ignore-next  on the line above. Whole files can be
excluded only through IGNORED_FILES below, with the reason.

Exit status: 0 nothing found, 1 findings, 2 usage error or git failure. Standard library only.
"""
from __future__ import annotations

import argparse
import ipaddress
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, Iterable, Iterator, Optional

MARKER = "private-refs: ignore"
MARKER_NEXT = "private-refs: ignore-next"

# Files that are never scanned. Add a path only for a documented false positive and say why.
IGNORED_FILES: dict[str, str] = {
    "LICENSE": "licence text, not project content",
}

MAX_FILE_BYTES = 10 * 1024 * 1024

# --- allowlists -------------------------------------------------------------------------------

# Placeholder names that may follow the home directory prefix.
PLACEHOLDER_HOMES = {"user", "example", "username", "runner", "name", "you", "yourname", "me"}

# E-mail: whole addresses, whole domains, and reserved suffixes (RFC 2606 / 6761).
ALLOWED_EMAIL_ADDRESSES = {"noreply@anthropic.com", "noreply@github.com", "git@github.com", "support@github.com"}
ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "users.noreply.github.com"}
ALLOWED_EMAIL_SUFFIXES = (".example.com", ".example.org", ".example.net", ".test", ".invalid", ".example", ".localhost")

# The private blocks (RFC 1918 and carrier-grade NAT) as (a, b, c, d, prefix length). A whole block written in
# network notation is general knowledge, not a site detail.
PRIVATE_BLOCKS = ((10, 0, 0, 0, 8), (172, 16, 0, 0, 12), (192, 168, 0, 0, 16), (100, 64, 0, 0, 10))
GENERIC_BLOCKS = {"%d.%d.%d.%d/%d" % b for b in PRIVATE_BLOCKS}
PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in GENERIC_BLOCKS)

# --- patterns ---------------------------------------------------------------------------------
# Written so that this file does not match its own rules (it is scanned like any other file).

IPV4_RE = re.compile(r"(?<![\w.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?!\w)(?!\.\d)(/\d{1,2})?")
LAN_SUFFIX = ".l" + "an"
LAN_RE = re.compile(r"(?<![\w.-])[\w-]+(?:\.[\w-]+)*" + re.escape(LAN_SUFFIX) + r"(?![\w-])", re.IGNORECASE)
MEDIA_RE = re.compile(r"(?<![\w.-])/media/\w[\w.-]*")
HOME_RE = re.compile(r"(?<![\w.-])/(?:home|Users)/(\w[\w.-]*)")
EMAIL_RE = re.compile(r"(?<![\w.%+-])[\w.%+-]+@((?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,})(?![\w-])")
PEM_RE = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
AWS_RE = re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[A-Z0-9]{16}\b")
GITHUB_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})")
SLACK_RE = re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")
API_KEY_RE = re.compile(r"\bsk-(?:ant-|proj-)?([A-Za-z0-9_-]{32,})")
GOOGLE_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
BEARER_RE = re.compile(r"\b[Bb]earer\s+([A-Za-z0-9._~+/-]{24,}=*)")
ASSIGNED_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z0-9_.-]{0,64}(?:key|token|secret|passw(?:or)?d|passwd|pwd|credential)[A-Za-z0-9_.-]{0,64}[\"']?\s{0,4}(?::=|=>|[:=])\s{0,4}[\"']?([A-Za-z0-9+/_=-]{40,})",
    re.IGNORECASE,
)
SIGNED_OFF_RE = re.compile(r"^(Signed-off-by: [^<>\n]*)<([^<>\s]+)>$", re.MULTILINE)
URL_CRED_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@'\"<>]+:([^\s/@'\"<>]+)@")


@dataclass(frozen=True)
class Finding:
    where: str       # path, or "commit <short hash>"
    line: int
    col: int
    rule: str
    text: str

    def format(self) -> str:
        return f"{self.where}:{self.line}:{self.col}: {self.rule}: {self.text}"


# --- helpers ----------------------------------------------------------------------------------

def entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def looks_random(value: str, min_len: int = 40) -> bool:
    """True for a value that looks like generated key material, not a word, a path or a placeholder."""
    v = value.rstrip("=")
    if len(v) < min_len or v.startswith("/") or v.count("/") >= 3:
        return False
    if len(set(v)) < 8:
        return False
    if re.fullmatch(r"[0-9a-fA-F]+", v):
        return True
    has_digit = any(c.isdigit() for c in v)
    has_alpha = any(c.isalpha() for c in v)
    return has_digit and has_alpha and entropy(v) >= 3.5


def is_placeholder_password(p: str) -> bool:
    low = p.lower()
    if len(p) < 4 or low[:1] in "$<{%" or re.fullmatch(r"[x*._-]+", low):
        return True
    return any(w in low for w in ("password", "passwd", "secret", "example", "changeme", "placeholder", "your", "pass", "token"))


def email_allowed(addr: str, domain: str) -> bool:
    a, d = addr.lower(), domain.lower()
    if a in ALLOWED_EMAIL_ADDRESSES or d in ALLOWED_EMAIL_DOMAINS or d.endswith(ALLOWED_EMAIL_SUFFIXES):
        return True
    labels = d.split(".")
    return all(lbl.isdigit() for lbl in labels[:-1])        # name@1.2.3-rc.x: a version, not a mailbox


# Each rule yields (column, rule id, description) for the matches in one line.
Match = tuple[int, str, str]


def _ipv4(line: str) -> Iterator[Match]:
    if "." not in line:
        return
    for m in IPV4_RE.finditer(line):
        octets = [int(g) for g in m.groups()[:4]]
        if any(o > 255 for o in octets):
            continue
        addr = ipaddress.IPv4Address(".".join(map(str, octets)))
        if not any(addr in net for net in PRIVATE_NETS):
            continue
        if m.group(5) and f"{addr}{m.group(5)}" in GENERIC_BLOCKS:
            continue
        yield m.start(), "private-ipv4", "private network address (use 192.0.2.x, 198.51.100.x or 203.0.113.x in examples)"


def _lan(line: str) -> Iterator[Match]:
    if LAN_SUFFIX not in line.lower():
        return
    for m in LAN_RE.finditer(line):
        yield m.start(), "lan-hostname", "host name in the local lan domain (use example.com in examples)"


def _paths(line: str) -> Iterator[Match]:
    if "/" not in line:
        return
    for m in MEDIA_RE.finditer(line):
        yield m.start(), "local-path", "local mount path (use /opt/axiworker or /etc/axiworker in examples)"
    for m in HOME_RE.finditer(line):
        if m.group(1).lower() not in PLACEHOLDER_HOMES:
            yield m.start(), "local-path", "home directory of a real user (use a placeholder such as user in examples)"


def _email(line: str) -> Iterator[Match]:
    if "@" not in line:
        return
    for m in EMAIL_RE.finditer(line):
        local = m.group(0).rsplit("@", 1)[0]
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", local):
            continue                                     # http://127.0.0.1@host: URL user info that spells an address, not a mailbox
        if not email_allowed(m.group(0), m.group(1)):
            yield m.start(), "email", "e-mail address (use user@example.com in examples)"


def _credentials(line: str) -> Iterator[Match]:
    if "-----BEGIN" in line:
        for m in PEM_RE.finditer(line):
            yield m.start(), "private-key", "PEM private key header"
    for m in AWS_RE.finditer(line):
        yield m.start(), "aws-access-key", "value shaped like an AWS access key id"
    for m in GITHUB_RE.finditer(line):
        yield m.start(), "github-token", "value shaped like a GitHub token"
    for m in SLACK_RE.finditer(line):
        yield m.start(), "slack-token", "value shaped like a Slack token"
    if "sk-" in line:
        for m in API_KEY_RE.finditer(line):
            if looks_random(m.group(1), 32):
                yield m.start(), "api-key", "value shaped like an API key"
    if "AIza" in line:
        for m in GOOGLE_RE.finditer(line):
            yield m.start(), "google-api-key", "value shaped like a Google API key"
    if "eyJ" in line:
        for m in JWT_RE.finditer(line):
            yield m.start(), "jwt", "value shaped like a JSON web token"
    if "earer" in line:
        for m in BEARER_RE.finditer(line):
            if looks_random(m.group(1), 24):
                yield m.start(), "bearer-token", "bearer token value"
    if "://" in line and "@" in line:
        for m in URL_CRED_RE.finditer(line):
            if not is_placeholder_password(m.group(1)):
                yield m.start(), "url-credentials", "user and password inside a URL"
    low = line.lower()
    if ("key" in low or "token" in low or "secret" in low or "pass" in low or "pwd" in low or "credential" in low) and ("=" in line or ":" in line):
        for m in ASSIGNED_RE.finditer(line):
            if looks_random(m.group(1), 40):
                yield m.start(), "assigned-secret", "long random-looking value assigned to a key, token, secret or password name"


RULES: tuple[Callable[[str], Iterator[Match]], ...] = (_ipv4, _lan, _paths, _email, _credentials)


# --- denylist ---------------------------------------------------------------------------------

def compile_denylist(lines: Iterable[str]) -> tuple[list[re.Pattern[str]], list[str]]:
    """One case-insensitive regex or literal per line. Returns the patterns and warnings (never the pattern text)."""
    patterns: list[re.Pattern[str]] = []
    warnings: list[str] = []
    for n, raw in enumerate(lines, 1):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        try:
            pat = re.compile(s, re.IGNORECASE)
        except re.error:
            pat = re.compile(re.escape(s), re.IGNORECASE)
        if pat.search(""):
            warnings.append(f"denylist line {n} matches the empty string and was skipped")
            continue
        patterns.append(pat)
    return patterns, warnings


def default_denylist_path(cwd: str) -> Optional[str]:
    try:
        out = subprocess.run(["git", "rev-parse", "--git-path", "info/denylist"], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return out if os.path.isabs(out) else os.path.join(cwd, out)


def load_denylist(path: Optional[str]) -> list[re.Pattern[str]]:
    if not path or not os.path.isfile(path):
        print("notice: no denylist file (.git/info/denylist); the names check is skipped", file=sys.stderr)
        return []
    with open(path, encoding="utf-8", errors="replace") as f:
        patterns, warnings = compile_denylist(f.read().splitlines())
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    return patterns


# --- scanning ---------------------------------------------------------------------------------

def scan_text(where: str, text: str, denylist: list[re.Pattern[str]]) -> list[Finding]:
    findings: list[Finding] = []
    skip_next = False
    for lineno, line in enumerate(text.splitlines(), 1):
        ignore_this = skip_next
        skip_next = MARKER_NEXT in line
        if ignore_this or (MARKER in line and MARKER_NEXT not in line):
            continue
        hits: list[Match] = []
        for rule in RULES:
            hits.extend(rule(line))
        for pat in denylist:
            for m in pat.finditer(line):
                hits.append((m.start(), "denylist", "matches a line of the private denylist"))
        seen = set()
        for col, rule_id, desc in sorted(hits):
            if (col, rule_id) not in seen:
                seen.add((col, rule_id))
                findings.append(Finding(where, lineno, col + 1, rule_id, desc))
    return findings


def scan_path_name(path: str, denylist: list[re.Pattern[str]]) -> list[Finding]:
    if any(pat.search(path) for pat in denylist):
        return [Finding(path, 0, 1, "denylist", "the file name matches a line of the private denylist")]
    return []


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


def scan_file(path: str, display: str, denylist: list[re.Pattern[str]]) -> list[Finding]:
    if display in IGNORED_FILES:
        return []
    if os.path.islink(path) or not os.path.isfile(path):
        return []
    try:
        size = os.path.getsize(path)
        if size > MAX_FILE_BYTES:
            print(f"notice: {display} skipped, larger than {MAX_FILE_BYTES // (1024 * 1024)} MB", file=sys.stderr)
            return []
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        print(f"warning: cannot read {display}: {e.strerror or type(e).__name__}", file=sys.stderr)
        return []
    findings = scan_path_name(display, denylist)
    if is_binary(data):
        return findings
    return findings + scan_text(display, data.decode("utf-8", errors="replace"), denylist)


class GitError(Exception):
    pass


def git(args: list[str], cwd: str) -> bytes:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout
    except OSError as e:
        raise GitError(f"cannot run git: {e.strerror or type(e).__name__}") from None
    except subprocess.CalledProcessError as e:
        detail = e.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GitError(f"git {args[0]} failed" + (f": {detail[-1]}" if detail else "")) from None


def tracked_files(cwd: str, under: Optional[list[str]] = None) -> list[str]:
    args = ["ls-files", "-z"]
    if under:
        args += ["--", *under]
    return [p for p in git(args, cwd).decode("utf-8", "surrogateescape").split("\0") if p]


def scan_commits(rev_range: str, cwd: str, denylist: list[re.Pattern[str]]) -> list[Finding]:
    if rev_range.startswith("-"):
        raise GitError("the revision range must not start with a dash")
    out = git(["log", "--format=%H%x1f%ae%x1f%ce%x1f%B%x1e", "--end-of-options", rev_range], cwd).decode("utf-8", "replace")
    findings: list[Finding] = []
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if not record.strip():
            continue
        sha, author, committer, message = record.split("\x1f", 3)
        own = {author.lower(), committer.lower()}
        # Only the address is replaced: every other rule and the denylist still see the line.
        message = SIGNED_OFF_RE.sub(lambda m: f"{m[1]}<user@example.com>" if m[2].lower() in own else m[0], message)
        findings += scan_text(f"commit {sha.strip()[:12]}", message, denylist)
    return findings


def find_repo_root(cwd: str) -> Optional[str]:
    try:
        return git(["rev-parse", "--show-toplevel"], cwd).decode().strip()
    except GitError:
        return None


def _inside(root: str, path: str) -> bool:
    r, p = os.path.realpath(root), os.path.realpath(path)
    return p == r or p.startswith(r + os.sep)


def collect_targets(paths: list[str], cwd: str) -> list[tuple[str, str]]:
    """(path on disk, name to show) for every file to scan."""
    root = find_repo_root(cwd)
    if not paths:
        if root is None:
            raise GitError("not inside a git repository; name the files to scan")
        return [(os.path.join(root, p), p) for p in tracked_files(root)]
    targets: list[tuple[str, str]] = []
    for p in paths:
        if not os.path.exists(p):
            raise GitError(f"no such file or directory: {p}")
        if os.path.isdir(p):
            if root is not None and _inside(root, p):
                rel = os.path.relpath(os.path.realpath(p), os.path.realpath(root))
                targets += [(os.path.join(root, t), t) for t in tracked_files(root, [rel])]
            else:
                for dirpath, dirnames, filenames in os.walk(p):
                    dirnames[:] = [d for d in dirnames if d != ".git"]
                    targets += [(os.path.join(dirpath, fn), os.path.relpath(os.path.join(dirpath, fn), p)) for fn in sorted(filenames)]
        elif root is not None and _inside(root, p):
            targets.append((p, os.path.relpath(os.path.realpath(p), os.path.realpath(root))))
        else:
            targets.append((p, p))
    return targets


def run(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="check_private_refs.py", description="Fail on private references in files and commit messages.")
    ap.add_argument("paths", nargs="*", help="files or directories to scan (default: every tracked file)")
    ap.add_argument("--commits", metavar="RANGE", help="scan the messages of this git revision range, for example origin/main..HEAD")
    ap.add_argument("--denylist", metavar="FILE", help="denylist file (default: the untracked .git/info/denylist of the repository)")
    args = ap.parse_args(argv)
    cwd = os.getcwd()

    denylist_path = args.denylist or default_denylist_path(cwd)
    denylist = load_denylist(denylist_path)

    findings: list[Finding] = []
    files = 0
    scan_files = bool(args.paths) or not args.commits
    try:
        if scan_files:
            for full, shown in collect_targets(args.paths, cwd):
                files += 1
                findings += scan_file(full, shown, denylist)
        if args.commits:
            findings += scan_commits(args.commits, cwd, denylist)
    except GitError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    for f in findings:
        print(f.format())
    scope = " and ".join(part for part in (f"{files} files" if scan_files else "", "commit messages" if args.commits else "") if part)
    if findings:
        print(f"{len(findings)} private reference(s) found in {scope}", file=sys.stderr)
        return 1
    print(f"ok: no private references in {scope}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(run())
