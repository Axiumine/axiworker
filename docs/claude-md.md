# The prompt for your CLAUDE.md

Axiworker has four jobs: `checklist`, `classify`, `summarize` and `status`. Your agent reaches them through the `axiworker` command line (a normal Bash call), through the MCP tools (`local_checklist`, `local_classify`, `local_summarize`, `local_status`), or through both with one as the fallback. A few lines in the agent's instructions decide whether it uses them well: what to hand over, what to keep, and how to treat the answers. Copy the block below into your user-level `~/.claude/CLAUDE.md` (it then holds in every project), or into a project's `CLAUDE.md`.

You make two choices:

1. **How the agent reaches Axiworker.** The block in install.md is for the **command line only** (the recommended setup, see "Command line first" in the README). The sections below list the few lines to change for **command line with MCP as the fallback**, or for **MCP only**.
2. **With or without Jev.** If you also run a separate yes/no gating tool such as Jev (a typed yes/no judge), add one last line that keeps the two apart, so the agent does not hand the same work to both. Jev's own instructions stay where you keep them: this page does not repeat them.

Change the port and the file roots to yours. Nothing in these blocks is a secret.

## The block: command line only

It is in [install.md, step 8](install.md#8-connect-your-agent-claude-code-shown), next to the install of the command, so that the install steps and the prompt stay together. The sections below change it for the other setups.

## Other setups: change only these lines

### Command line with MCP as the fallback

Replace the first paragraph (the one that starts with "Local 1-bit model") with:

````markdown
Local 1-bit model (llama.cpp, fair queue 127.0.0.1:8090, few requests at once (default 1), shared by all sessions) = free worker. Default: CLI `axiworker` via Bash (`axiworker --help`). Fallback: MCP tools `mcp__axiworker__*` (deferred: ToolSearch "+axiworker") if CLI missing. Orchestrator-worker: you = plan + judge. Worker = repetitive reading.
````

### MCP only

The agent has no shell access to Axiworker, or you prefer tools. Make three changes. First, replace the first paragraph with:

````markdown
Local 1-bit model (llama.cpp, fair queue 127.0.0.1:8090, few requests at once (default 1), shared by all sessions) = free worker. Tools `mcp__axiworker__*` (deferred: ToolSearch "+axiworker"). Orchestrator-worker: you = plan + judge. Worker = repetitive reading.
````

Second, in the "Trigger" line write `local_summarize` in place of `axiworker`, and replace the five bullets under "Delegate (when up)" with:

````markdown
  - Big input summary (logs, diffs, generated files, test output, many files) → `local_summarize` with file paths. Raw text stays out of your context.
  - Find 1 value in long file → `local_summarize`, `max_words` 30, instruction "What is X? Reply with the value only, or NOT FOUND if the text does not say it."
  - Extract a list from long text (failed tests, names, URLs) → `local_summarize`, `max_words` 400, instruction "List every X, one per line, exactly as written. Nothing else." Fixed pattern → `grep` instead. Before acting: `grep` the items in the source.
  - Narrow checks over many files/diffs/items → write precise yes/no Qs first (1 property each, e.g. "Diff builds SQL by string concat?") → `local_checklist`.
  - Labels/triage (issue kind, file kind, log cause, review-comment kind) → `local_classify`. Not reliable: commit type from subject line alone, semver bump.
````

Third, delete the line that starts with "Queue classes" (client ids and priority classes are options of the command line) and replace the last line with:

````markdown
- Down/busy/slow ("Axiworker unavailable"): do task yourself. No retry loop.
````

### With Jev (any setup)

Add this line at the end of the list:

````markdown
- Jev (separate yes/no gating tool, 30+ items vs 1 criterion) keeps its own narrow scope. Not for worker jobs. Never send same items to both.
````

## Which jobs to hand over, and how well they score

A job belongs in the block only when its score is safe. The scores are of Ternary-Bonsai-2.5-27B with thinking off; with another model, look at [its page](benchmarks/README.md) first, because smaller models score much lower.

| Job | Command | Score | Measured with | In the block |
|---|---|---|---|---|
| Yes/no checks | `checklist` | catches 98.6% of the `yes` answers; 96.5% of its `yes` answers are right | dataset v2, 645 questions | yes |
| Summary of a big input | `summarize` | keeps 94.8% of the facts; about 9% of the names and numbers it writes are not in the text | dataset v2, 32 texts | yes; check names and numbers |
| Find one value in a long file | `summarize` | 125 of 125: 46 values found, 79 absent values answered NOT FOUND | dataset v2, "not found" items | yes |
| | | 6 of 6: 3 found, 3 absent | small trial, one text of 34,000 characters | |
| Extract a list (failed tests, names) | `summarize` | 43 of 43 items, none invented | small trial, 5 texts up to 24,000 characters | yes, with a `grep` check before acting |
| Labels | `classify` | 95.8% right over ten label sets | dataset v2, 672 items | yes |
| Semver bump | `classify` | 85% right, "minor" only 56% | dataset v2, 48 items | no, not reliable |
| Commit type from the subject line alone | `classify` | 8 of 24 right, 9 `unsure`, 7 wrong | small trial, real commits of another repository | no, not reliable |

The small trials ran on the live worker on 2026-12-22, once, with answers known in advance (a generated test log, the names a parser finds in a source file, values planted in a real changelog). They are not part of the frozen datasets, and extraction has no benchmark set yet: its score is a good sign, not a measured rate. That is why the block asks for a `grep` of the items first.

**Why the block has a size trigger.** "Big input" without a number was not enough: on one machine the worker was up and healthy, but sessions gave it about two real jobs in ten days, while they read about 5,200 tool results over 12,000 characters. Part of that text was needed exactly, for example to edit it, so not all of it could go to the worker. 12,000 characters is about 3,000 to 4,000 tokens: below that, reading the text yourself costs little.

**Subagents.** Most subagents read your `CLAUDE.md`, so they get the block too. The built-in `Explore` and `Plan` agents do not. The [reminder hook](../mcp/README.md#reminder-hook-optional) covers them.

## Check that it works

1. Start a new session (the instructions are read at the start).
2. Ask for something Axiworker is meant for, for example "Summarize this 5,000-line log" with the path of a log.
3. The agent should run `axiworker summarize` with the path (or call `local_summarize` if you chose MCP only). `axiworker status` or the Axiworker dashboard shows the request arriving.
