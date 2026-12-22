# OpenSSF Best Practices (passing level): answers and evidence

Project entry: https://www.bestpractices.dev/projects/17793. The passing level was reached on 2026-12-11 (100%); the release criteria are answered with the tags `v0.3.0` and `v0.3.1`. One suggested criterion stays unmet: `test_most` (code coverage is not measured). This page is the evidence list.
Status words: **Met** = evidence exists in the repository today; **Todo** = needs a step that is not done yet.

## Basics
| Criterion | Answer | Evidence |
|---|---|---|
| Description of what the software does | Met | `README.md` |
| How to obtain, give feedback, contribute | Met | `README.md` (install), GitHub issues, `CONTRIBUTING.md` |
| Contribution process and requirements | Met | `CONTRIBUTING.md`, `AGENTS.md`, `.github/PULL_REQUEST_TEMPLATE.md` |
| FLOSS license, published in a standard place | Met | `LICENSE` (AGPL-3.0, OSI approved) |
| Documentation of the basics, interface and reference | Met | `README.md`, `docs/install.md`, `docs/runbook.md`, `mcp/README.md`, `dispatcher/README.md`, `grafana/README.md` |
| Project site over HTTPS, content in English | Met | the GitHub repository |

## Change control
| Criterion | Answer | Evidence |
|---|---|---|
| Public version-controlled repository (git, GitHub) | Met | https://github.com/Axiumine/axiworker |
| Unique version number per release (SemVer) | Todo | first tag `v0.1.0` on `main` |
| Release notes that list fixes and CVEs | Todo | `CHANGELOG.md` has an "Unreleased" section; a release entry is written at tagging |
| Interim versions (not only releases) are public | Met | the `main` branch and the pull request branches are public |

## Reporting
| Criterion | Answer | Evidence |
|---|---|---|
| Bug-report process, issue tracker, searchable | Met | GitHub issues (`SECURITY.md` for vulnerabilities) |
| Respond to bug reports in 14 days | Met | `SECURITY.md` states the 14-day response time |
| Vulnerability reporting process, private channel | Met | `SECURITY.md`, GitHub private vulnerability reporting enabled |
| Initial response to vulnerability reports within 14 days | Met | `SECURITY.md` states the 14-day response time |

## Quality
| Criterion | Answer | Evidence |
|---|---|---|
| Working build system | Met | no compile step; install with `deploy/install-axiworker.sh` (`docs/install.md`) |
| Automated test suite, standard invocation | Met | `AGENTS.md` "Tests"; CI workflow `.github/workflows/ci.yml` |
| Tests added with new functionality (policy and evidence) | Met | `CONTRIBUTING.md` ("needs a test"); the test files per folder |
| Compiler warnings / linters | Met | `shellcheck` on all shell files, `promtool check`, CodeQL |
| Secure development knowledge | Met | `AGENTS.md` invariants; maintainers apply them in review |
| Crypto: no own crypto, TLS verified | Met | no cryptography is implemented; TLS to PostgreSQL requires `verify-ca` or `verify-full` (`dispatcher/README.md`) |
| Delivery over HTTPS / signed commits | Met | GitHub over HTTPS; commits signed; rulesets require signatures |
| No known unpatched medium+ vulnerabilities | Met | Dependabot alerts and security updates, CodeQL on every release tag and weekly |
| No leaked credentials in the repository | Met | secret scanning with push protection; `pre-push` hook and CI job "Private references scan" |

## Analysis
| Criterion | Answer | Evidence |
|---|---|---|
| Static code analysis before a release | Met | CodeQL (python, javascript-typescript, actions) runs on every release tag and weekly; `publish-npm.yml` waits for a green run |
| Fix medium+ analysis findings | Met | rulesets block high-severity code scanning alerts |
| Dynamic analysis | Not required at passing level (suggested) | the dispatcher tests run the real process; the CI job starts a throwaway PostgreSQL |

## Notes for the submitter
- Answer "Met" only after the evidence file is on `main`; "Todo" rows turn into "Met" with the first release.
- The badge is in `README.md`.
