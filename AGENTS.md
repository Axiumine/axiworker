# Axiworker development guide

## What this repository is
A local small-LLM worker for coding agents: MCP client (`mcp/`), queue (`dispatcher/`), GPU unit and installer (`deploy/`), metrics exporter (`exporter/`), Grafana dashboards (`grafana/`), Prometheus rules (`prometheus/`), docs (`docs/`). Read `README.md` and `docs/runbook.md` first.

## Branches

```mermaid
flowchart LR
    F["feature branch<br/>from dev"] -->|"pull request,<br/>12 required checks, signed commits"| DEV["dev"]
    DEV -->|"promotion PR<br/>(owner says when)"| ST["staging<br/>tested on its own instance"]
    ST -->|"promotion PR"| MAIN["main<br/>the live setup runs it"]
    MAIN -->|"tag vX.Y.Z"| REL["release"]
```

- Start every branch from `dev`, and open every PR into `dev`.
- `staging` and `main` change only through the promotion PRs `dev -> staging` and `staging -> main`, opened when the owner says so. No agent promotes on its own.
- Never open a feature PR into `staging` or `main`.
- The live setup runs `main`; `staging` is tested on its own instance before it is promoted.
- Releases are tagged on `main` only.

## Working rules
- Commit messages follow `.githooks/commit-msg` (enable with `git config core.hooksPath .githooks`): `<type>(<scope>): <subject>`, types feat|fix|chore|docs|refactor|ci, `🤖 ` prefix for assistant-written commits, 150 characters for the whole message, no co-author trailers and no `Claude` or `anthropic` in the text.
- Work in a git worktree beside the clone (for example `../axiworker-worktrees/<branch-slug>`); the main working tree is read-only.
- Merge through GitHub (merge commit) so the merge is signed; commits are signed with the configured SSH key.
- Manage GitHub with `gh`, over HTTPS; never SSH.
- Changes that a user, an operator or Grafana can see (metrics, config keys, tables, units, dashboards, tool output) update `CHANGELOG.md` in the same commit.

## Invariants that must not break
- **The dispatcher decides how many requests are in the model**: `parallel` per queue (`MODEL_PARALLEL`, default 1) and it must equal `llama-server -np`. The model never gets more concurrent requests than slots; everything else waits in the dispatcher's fair queue.
- **The model stays on the GPU.** No silent CPU fallback; the unit refuses to start without a GPU.
- **Metadata only.** Logs, metrics, spool and database rows hold ids, times and counts, never prompts, answers, keys or tokens.
- **Secrets never in the repository or in output.** Keys are read from files at run time (systemd `LoadCredential=`), never printed.
- **Site-specific values** (host names, IPs, paths, user names, datasource uids) belong in configuration or environment, not in code.
- The MCP client's answers are unverified hints from a small model: it reports `no` as "not flagged", never as proof.

## Tests
- Dispatcher: `python3 -I -m unittest discover -s dispatcher/tests` (PostgreSQL tests use a throwaway local server).
- Quality benchmark (`dispatcher/tools/quality_bench.py`, its dataset and its pages; part of the dispatcher tests, no GPU): `python3 -I -m unittest discover -s dispatcher/tests -p test_quality_bench.py`. The datasets `dispatcher/tools/quality_data/v1` and `v2` are frozen: a changed item is a new version, never an edit.
- Exporter: `python3 -I exporter/test_axiworker_exporter.py`.
- The queue in front of a real engine you started (vLLM, SGLang, TensorRT-LLM, ...): `python3 -I dispatcher/tools/engine_check.py` (usage in its header; its own test, `test_engine_check.py`, uses a stand-in engine and is part of the dispatcher tests).
- Client (library and MCP server): `node mcp/test.cjs`; command line: `node mcp/test-cli.cjs`.
- Prometheus: `promtool check rules prometheus/rules/axiworker.yml` and `promtool test rules prometheus/test/axiworker.test.yml`.
- Dashboards: regenerate with the scripts in `grafana/` and check the JSON is unchanged; every PromQL expression must pass promtool.
- Installer: `bash deploy/test-installer.sh` and `python3 -I deploy/test_axiworker_config.py` (no root, no GPU).
- Shell: `shellcheck deploy/*.sh prometheus/*.sh`; commit-msg hook: `bash .githooks/test-commit-msg.sh`.
- Dashboards: `python3 -I grafana/tools/validate_dashboards.py [--sql]` (`--sql` needs `initdb` and `psql`).
- Grafana deploy script: `bash grafana/deploy/test-deploy.sh` (no root). Clean-room import test of the library dashboards: `python3 -I grafana/library/cleanroom/cleanroom.py` (needs Docker; not in CI).
- Secrets and quality gate: `python3 -I -m unittest discover -s scripts/tests`.
- CI skips the heavy jobs for a pull request that changes only Markdown files outside `mcp/` (`scripts/changed_files.py`, job "Changed files"); pushes and schedules run everything. Skip through a job `if`, never through `paths-ignore`: a workflow that never starts leaves its required checks pending.
- Public repository: before every push run the private-reference check (`scripts/check_private_refs.py`, once CI adds it) on the tree and on the commit messages; nothing site-specific is ever committed.
