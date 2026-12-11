#!/usr/bin/env python3
"""Tell the CI whether a pull request changes only documentation.

The workflows `ci.yml` and `codeql.yml` start with a job that runs this script. When it prints
`code=false`, the heavy jobs (tests, rules, dashboards, shellcheck, CodeQL) are skipped; a skipped
job counts as passed for the required checks of the branch rulesets. Other jobs always run:
"Private references scan" (documentation is where a leak would be) and "Changed files" (it also
checks that the generated benchmark pages still match their data).

The answer is `code=false` only for a pull request whose changed files are ALL Markdown files outside
`mcp/` (a test reads `mcp/README.md`, and the folder is the npm package). Anything else, a push, a
schedule, an empty or unreadable diff, an error: `code=true`, so the full pipeline runs.

Environment: EVENT_NAME, PR_BASE, PR_HEAD (the base and head commits of the pull request).
Output on stdout: one line, `code=true` or `code=false` (append it to $GITHUB_OUTPUT). The list of
changed files goes to stderr, for the log.

Run the tests:  python3 -I -m unittest discover -s scripts/tests -p test_changed_files.py
"""
from __future__ import annotations

import os
import subprocess
import sys


def docs_only(paths: list[str]) -> bool:
    """True when there is at least one path and every path is a Markdown file outside mcp/."""
    paths = [p for p in paths if p]
    return bool(paths) and all(p.endswith(".md") and not p.startswith("mcp/") for p in paths)


def changed_paths(base: str, head: str, cwd: str | None = None) -> list[str]:
    """Files changed on the head side since the merge base. No rename detection: a file renamed to
    a Markdown name lists both names, so the old one still counts."""
    out = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}"],
        check=True, capture_output=True, cwd=cwd,
    ).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def decide(env: dict[str, str], cwd: str | None = None) -> bool:
    """True when the heavy jobs must run."""
    if env.get("EVENT_NAME") != "pull_request":
        print(f"event {env.get('EVENT_NAME', '')!r}: run everything", file=sys.stderr)
        return True
    try:
        paths = changed_paths(env["PR_BASE"], env["PR_HEAD"], cwd)
    except (KeyError, OSError, subprocess.CalledProcessError) as err:
        print(f"cannot tell what changed ({type(err).__name__}): run everything", file=sys.stderr)
        return True
    print(f"{len(paths)} changed file(s):", file=sys.stderr)
    for p in paths:
        print(f"  {p}", file=sys.stderr)
    return not docs_only(paths)


def main() -> int:
    code = decide(dict(os.environ))
    print("code=" + ("true" if code else "false"))
    print("documentation only: the heavy jobs are skipped" if not code else "code changed: the full pipeline runs", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
