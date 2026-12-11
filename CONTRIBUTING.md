# Contributing to Axiworker

Thank you for helping. This page is the short version; `AGENTS.md` has the full working rules.

## Ground rules

```mermaid
flowchart LR
    F["feature branch<br/>from dev"] -->|"pull request,<br/>11 required checks, signed commits"| DEV["dev"]
    DEV -->|"promotion PR<br/>(owner says when)"| ST["staging<br/>tested on its own instance"]
    ST -->|"promotion PR"| MAIN["main<br/>the live setup runs it"]
    MAIN -->|"tag vX.Y.Z"| REL["release"]
```

- Every change is a pull request into `dev`. `staging` and `main` change only by promotion pull requests opened by the maintainer.
- Branch from `dev`. One topic per pull request. Commits are signed; merge commits are used.
- Report security problems privately (see [SECURITY.md](SECURITY.md)), never in a public issue.
- No secrets, no host names or IP addresses of real machines, no local paths and no personal data in files, commit messages or pull request text. Use `example.com`, `192.0.2.x` and `/opt/axiworker` in examples. The CI job "Private references scan" (`scripts/check_private_refs.py`) enforces this.

## Commit messages
Enable the hook once per clone: `git config core.hooksPath .githooks`. It enforces `<type>(<scope>): <subject>` with the types `feat`, `fix`, `chore`, `docs`, `refactor`, `ci` (scope optional; commits written by an AI assistant start with `🤖 `), at most 150 characters for the whole message (subject and body together), and no AI attribution in the text (no co-author trailers, no co-author trailers and no `Claude` or `anthropic` in the text). Merge and revert commits skip the format check. Keep it terse: details belong in the pull request.

## Before you open a pull request
Run the tests for the area you changed (the list is in `AGENTS.md`, section "Tests"):

| Area | Command |
|---|---|
| Dispatcher | `python3 -I -m unittest discover -s dispatcher/tests` |
| Exporter | `python3 -I exporter/test_axiworker_exporter.py` |
| Client (MCP server and CLI) | `node mcp/test.cjs` and `node mcp/test-cli.cjs` |
| Installer | `bash deploy/test-installer.sh` and `python3 -I deploy/test_axiworker_config.py` |
| Rules | `promtool check rules prometheus/rules/axiworker.yml` and `promtool test rules prometheus/test/axiworker.test.yml` |
| Dashboards | regenerate with the scripts in `grafana/`; `python3 -I grafana/tools/validate_dashboards.py` |
| Scripts | `python3 -I -m unittest discover -s scripts/tests` |
| Shell | `shellcheck` on every `*.sh` |

A pull request that changes only Markdown files (outside `mcp/`, which is the npm package) skips the heavy CI jobs; the job "Changed files" decides, with `scripts/changed_files.py`. "Private references scan" and the check of the generated benchmark pages always run. Any other file in the change, even one, runs the full pipeline.

A change that adds or changes behaviour needs a test, and a line in `CHANGELOG.md` when a user, an operator or Grafana can see it.

## Coding standards
- Python: standard library only unless the folder already uses a package; `python3 -I` clean; no `shell=True`.
- Node (MCP client): no dependencies.
- Shell: `set -euo pipefail`, shellcheck clean, no fixed site-specific paths (configuration instead).
- Invariants that must not break are listed in `AGENTS.md`: the dispatcher never sends the model more requests than it has slots (`MODEL_PARALLEL`, default 1), the model stays on the GPU, metadata only in logs, metrics and rows, secrets never printed.

## License
By contributing you agree that your contribution is licensed under AGPL-3.0 (see [LICENSE](LICENSE)).
