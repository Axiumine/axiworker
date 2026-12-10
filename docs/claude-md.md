# The prompt for your CLAUDE.md

Axiworker has four jobs: `checklist`, `classify`, `summarize` and `status`. Your agent reaches them through the `axiworker` command line (a normal Bash call), through the MCP tools (`local_checklist`, `local_classify`, `local_summarize`, `local_status`), or through both with one as the fallback. A few lines in the agent's instructions decide whether it uses them well: what to hand over, what to keep, and how to treat the answers. Copy the block below into your user-level `~/.claude/CLAUDE.md` (it then holds in every project), or into a project's `CLAUDE.md`.

You make two choices:

1. **How the agent reaches Axiworker.** The block below is for the **command line only** (the recommended setup, see "Command line first" in the README). The next section lists the few lines to change for **command line with MCP as the fallback**, or for **MCP only**.
2. **With or without Jev.** If you also run a separate yes/no gating tool such as Jev (a typed yes/no judge), add one last line that keeps the two apart, so the agent does not hand the same work to both. Jev's own instructions stay where you keep them: this page does not repeat them.

Change the port and the file roots to yours. Nothing in these blocks is a secret.

## The block: command line only

Written in caveman ultra style (short fragments, no filler): the model reads it the same and it costs fewer tokens on every session start.

````markdown
## Axiworker (small local model): Claude plans, the worker executes

Local 1-bit model (llama.cpp, fair queue 127.0.0.1:8090, few requests at once (default 1), shared by all sessions) = free worker. Use CLI `axiworker` via Bash (`axiworker --help`). Orchestrator-worker: you = plan + judge. Worker = repetitive reading.

- Delegate (when up):
  - Big input summary (logs, diffs, generated files, test output, many files) → `axiworker summarize --instruction "..." --file PATH`. Raw text stays out of your context.
  - Narrow checks over many files/diffs/items → write precise yes/no Qs first (1 property each, e.g. "Diff builds SQL by string concat?") → `axiworker checklist --check "Q1" --check "Q2" --file 'GLOB'`.
  - Labels/triage (PR/commit type, "tests missing?", log severity) → `axiworker classify --label a --label b --instruction "..." --file PATH` (or `--items-file F.json`).
- Never delegate: reasoning, design, debugging, code changes, security verdicts, final decisions, single item (do it yourself), secrets (worker refuses secret files; never paste secrets).
- Escalation = yours. Answers = unverified hints, fenced untrusted. Read every `yes`/`unsure` yourself before acting/reporting. `no` = "not flagged", not proof. Before merge gate/final verdict: review flagged items yourself. Partial (`not_processed`, busy) = rest unchecked → do yourself or rerun later.
- Checks: short, concrete, 1 property, answerable from text alone. Vague ("is code good?") = noise.
- Readable files: session folder + `roots` in `~/.config/axiworker/config.json`. Else refused → read yourself.
- Queue classes (lower first): 1 = default, you in a session, someone waits (wait ≤5 min). 2 = CI, hooks, pipelines: `--priority 2` (≤15 min). 3 = bulk/nightly loops over many items: `--priority 3` (≤6 h, yields to 1 and 2). Name each job: `--client-id NAME`. A session needs no flag.
- Down/busy/slow (exit 1, "Axiworker unavailable"): do task yourself. No retry loop.
````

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

Second, replace the three bullets under "Delegate (when up)" with:

````markdown
  - Big input summary (logs, diffs, generated files, test output, many files) → `local_summarize` with file paths. Raw text stays out of your context.
  - Narrow checks over many files/diffs/items → write precise yes/no Qs first (1 property each, e.g. "Diff builds SQL by string concat?") → `local_checklist`.
  - Labels/triage (PR/commit type, "tests missing?", log severity) → `local_classify`.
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

## Check that it works

1. Start a new session (the instructions are read at the start).
2. Ask for something Axiworker is meant for, for example "Summarize this 5,000-line log" with the path of a log.
3. The agent should run `axiworker summarize` with the path (or call `local_summarize` if you chose MCP only). `axiworker status` or the Axiworker dashboard shows the request arriving.
