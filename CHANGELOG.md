# Changelog

Everything a user, an operator or Grafana can see: tools, metrics, config keys, tables, units, dashboards.

## Unreleased
### Added
- Optional parallel slots: `MODEL_PARALLEL` in `axiworker.conf` (1 to 16, default 1) sets `llama-server -np` and the dispatcher's `parallel` queue key together; `MODEL_CONTEXT` is the context per slot; new gauge `dispatcher_queue_parallel`; the model-busy alert and panels divide by it. With more than 1 slot there is no burst hold. Measured in `docs/benchmarks/`: long answers gain about 17 to 29% at 3 to 4 slots, yes/no checks nothing.
- `docs/benchmarks/`: one page per benchmark (slots for yes/no checks, slots for long answers), `dispatcher/tools/slot_bench.py` to repeat them on any GPU (tested without a GPU in `dispatcher/tests/test_slot_bench.py`), an issue form to send results, and a credits list in the README.
- `.githooks/commit-msg`: commit message format (`<type>(<scope>): <subject>`, 150 characters, no AI attribution), enabled with `git config core.hooksPath .githooks`; test `.githooks/test-commit-msg.sh` runs in CI.
- The two dashboards are published on grafana.com: "Axiworker" (ID 26189) and "Axiworker: every request" (ID 26190), revision 1.
- `dispatcher/tools/repo_audit_load.py`: gentle, useful load for the queue (simulated `batch:` sessions, one request in flight each, a pause between requests) that audits the tracked files of a repository with yes/no questions and writes a report of file, line range and answer. For demos, screenshots and soak tests.
- `CONTRIBUTING.md` and `docs/best-practices.md` (OpenSSF Best Practices evidence list).
- Public baseline: AGPL-3.0 license, security policy, CodeQL and OpenSSF Scorecard workflows, Dependabot for GitHub Actions, CODEOWNERS, pull request template.
- Installer configuration file `/etc/axiworker/axiworker.conf` (documented in `deploy/axiworker.conf.example`); systemd units and the dispatcher config are templates in `deploy/templates/` rendered by the installer.
- `docs/install.md`: install on a clean machine (requirements, llama.cpp with CUDA, config, dry run, verification, rollback, move from the older layout).
- Installer: `--config`, `--render-to DIR`; `--dry-run` works as a normal user; an existing dispatcher `config.json` is kept (`--replace-config` overwrites it after a backup); optional audit log in PostgreSQL through `AUDIT=yes` and `AUDIT_*` keys; tests `deploy/test-installer.sh` and `deploy/test_axiworker_config.py`.
- MCP client: `deny` (config file) and `LOCALWORKER_DENY` name extra folders that are never read; `LOCALWORKER_NODE` selects node for the reminder hook.
- Dispatcher per-request log: metrics `dispatcher_prompt_tokens_total`, `dispatcher_prompt_cached_tokens_total`, `dispatcher_completion_tokens_total`, `dispatcher_timings_missing_total`, histograms `dispatcher_prefill_tokens_per_second`, `dispatcher_decode_tokens_per_second`, `dispatcher_request_total_seconds`; table `dispatcher.request_log` (metadata only, `audit.request_log`, default false). `dispatcher/dispatcher.service`: example systemd unit with the sandbox settings.
- Dashboards select metrics by name only (no job or instance filter) and have an `instance` variable (All by default). Generators take `--prom-uid`, `--pg-uid` (defaults `axiworker-prometheus`, `axiworker-pg`), `--out` and `--no-gpu`; `--library` writes grafana.com / import-page files (`__inputs`, `__requires`, `${DS_...}`) to `grafana/dashboards/library/`.
- `prometheus/install-localworker-monitoring.sh` installs the rules on any Prometheus server, here or over SSH. Grafana provisioning examples for the Prometheus and PostgreSQL datasources and the dashboard provider. `grafana/tools/validate_dashboards.py` checks every PromQL expression with promtool and every SQL statement on a throwaway PostgreSQL.
- `scripts/secrets.py`: named secrets from Infisical first, then the environment, then `.env`; an Infisical value always wins; a configured but unusable Infisical fails with the cause (no silent fallback); values are never printed or logged. `scripts/quality.py gate qodana` runs Qodana with `QODANA_TOKEN` read through the loader. `qodana.yaml`, `.env.example` (names only), `docs/quality.md`.
- `grafana/deploy/deploy-grafana.sh` deploys the PostgreSQL datasource, the reader's password and CA, and the dashboards to a Grafana host (local or SSH; files or HTTP API), with backup, health check and rollback; tests in `grafana/deploy/`.
- `dispatcher/tools/check_request_log.py` sends N test requests and checks one sane `dispatcher.request_log` row for each (or the dispatcher counters with `--metrics-only`). `docs/audit.md`: end-to-end guide to the audit log and the per-request log.
- Clean-room test for the library dashboards (`grafana/library/cleanroom/`): imports both files into a throwaway Grafana 12/13 with synthetic Prometheus and PostgreSQL data and checks every panel. grafana.com listing text, screenshots and upload checklist (`grafana/library/`, `docs/grafana-com.md`).
- Installer keys `AUDIT_PASS_FILE` and `AUDIT_CA_FILE` (default `<DISPATCHER_CONF_DIR>/dispatcher-pg.pass` and `db-ca.crt`): the root-only files the dispatcher unit hands to the service, each under its own file name.
- CI: workflow `CI` with seven required checks (Dispatcher tests with a throwaway PostgreSQL 16 with TLS, Exporter tests, MCP client tests, Prometheus rules with a pinned promtool, Dashboards regenerate clean in default and library mode, Shellcheck, Private references scan). `scripts/check_private_refs.py` scans tracked files and commit messages for private addresses, host names, paths, e-mail addresses, keys and tokens, and the lines of an untracked per-machine denylist (`.git/info/denylist`); `# private-refs: ignore` marks a documented false positive.
### Changed
- Removed: REVIEW queue example, PR-Agent YAML repair (`reviewfix.py`, `yaml_repair.py`, metrics `dispatcher_yaml_repair*`, header `X-Dispatcher-Yaml-Repaired`; the config key `yaml_repair` is accepted and ignored), the python3-yaml dependency; the project is the 1-bit worker only. Default client prefix of class 2 is `job:` (was `ci:`; a configured prefix keeps working). New databases get a generic check on the `queue` column (`schema.sql`); older databases keep theirs, no migration. Dashboard descriptions no longer mention a review queue or CI.
- Documentation describes agents and inference engines generically (Claude Code and llama.cpp are the reference setup); the dispatcher README has an "Engines" note on what is tested.
- Documentation uses Mermaid diagrams (README, dispatcher request lifecycle, scheduling and audit pipeline, installer flow, audit data flow, runbook, MCP client, secrets lookup, dashboard generation, branch flow).
- grafana.com listings use screenshots of the real dashboards at 1920x1080 over five minutes of load (`screenshots/local-worker/`, `screenshots/every-request/`).
- Dashboards describe the engine generically ("inference engine", llama.cpp is the reference setup); `grafana/README.md` says how another engine maps its metrics.
- Everything site-specific became configuration or a placeholder (`example.com`, `192.0.2.x`, `/opt/axiworker`, `/etc/axiworker`): dispatcher example config, `schema.sql`, tests, README, runbook, known issues, dashboards.
- `localworker-llm.service` is installed as a full unit (the model key is passed with `LoadCredential=`) instead of a drop-in; the old `gpu.conf` drop-in is replaced (backed up first). Unit names are unchanged.
- Installer backups go to `BACKUP_DIR/install-<time>` with a manifest; `--rollback` restores or removes exactly what the run changed; a failed GPU probe rolls the run back. Installer defaults follow the dispatcher layout: service user `llmdisp`, state in `/var/lib/axiworker/dispatcher`.
- Alert rules no longer filter by job or instance; `LocalWorkerDown` and `LocalWorkerMetricsStale` name the host from the instance label.
- `schema.sql` no longer grants CONNECT to a site-specific backup role (commented template instead). The MCP reminder hook finds node with `command -v node`; the built-in quarantine path was removed in favour of `deny`.
- The installer stops before changing anything when a kept dispatcher `config.json` reads other credential names than the unit hands over; a dry run as a normal user says to use sudo when it cannot read the config folder.
- "Local worker: every request" dashboard: wider token columns, so that the headers are not cut off.
### Fixed
- `scripts/check_private_refs.py` accepts the `support@github.com` address of Dependabot's `Signed-off-by` line, so Dependabot pull requests pass the scan.
- The installer now installs every dispatcher module (`timings.py` was missing from its file list).
- The dispatcher no longer warns that the audit password file can be read by other users when the file is in systemd's private credentials directory (`$CREDENTIALS_DIRECTORY`).
### Earlier
- First import of the working setup (2026-12-08): MCP client, dispatcher with a LIGHT queue, GPU unit and installer, metrics exporter, Grafana dashboards, Prometheus rules.
- MCP client tests no longer depend on the ambient TMPDIR (75 of 75).
