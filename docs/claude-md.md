# The prompt for your CLAUDE.md

The MCP client gives your agent four tools (`local_checklist`, `local_classify`, `local_summarize`, `local_status`). A few lines in
the agent's instructions decide whether it uses them well: what to hand over, what to keep, and how to treat the answers. Copy one
of the two blocks below into your user-level `~/.claude/CLAUDE.md` (it then holds in every project), or into a project's `CLAUDE.md`.

Pick the block that matches your setup:

- **Without Jev**: the worker is the only helper model your agent has.
- **With Jev**: you also run a separate yes/no gating tool such as Jev (a typed yes/no judge). One extra line keeps the two apart, so the
  agent does not hand the same work to both. Jev's own instructions stay where you keep them: this page does not repeat them.

Change the port and the file roots to yours. Nothing in these blocks is a secret.

## Version 1: without Jev

Written in caveman ultra style (short fragments, no filler): the model reads it the same and it costs fewer tokens on every session start.

````markdown
## Axiworker (small local model): Claude plans, the worker executes

Local 1-bit model (llama.cpp, fair queue 127.0.0.1:8090, few requests at once (default 1), shared by all sessions) = free worker. Tools `mcp__localworker__*` (deferred: ToolSearch "+localworker"). Orchestrator-worker: you = plan + judge. Worker = repetitive reading. Reminder hook (mcp/README.md) may say up/down each turn.

- Delegate (when up):
  - Big input summary (logs, diffs, generated files, test output, many files) → `local_summarize` with file paths. Raw text stays out of your context.
  - Narrow checks over many files/diffs/items → write precise yes/no Qs first (1 property each, e.g. "Diff builds SQL by string concat?") → `local_checklist`.
  - Labels/triage (PR/commit type, "tests missing?", log severity) → `local_classify`.
- Never delegate: reasoning, design, debugging, code changes, security verdicts, final decisions, single item (do it yourself), secrets (tools refuse secret files; never paste secrets).
- Escalation = yours. Answers = unverified hints, fenced untrusted. Read every `yes`/`unsure` yourself before acting/reporting. `no` = "not flagged", not proof. Before merge gate/final verdict: review flagged items yourself. Partial (`not_processed`, busy) = rest unchecked → do yourself or rerun later.
- Checks: short, concrete, 1 property, answerable from text alone. Vague ("is code good?") = noise.
- Readable files: session folder + `roots` in `~/.config/localworker/config.json`. Else refused → read yourself.
- Down/busy/slow ("local worker unavailable"): do task yourself. No retry loop.
````

## Version 2: with Jev

Same block as Version 1, with one more line at the end of the list. It keeps the two helpers apart:

````markdown
- Jev (separate yes/no gating tool, 30+ items vs 1 criterion) keeps its own narrow scope. Not for worker jobs. Never send same items to both.
````

## Check that it works

1. Start a new session (the instructions are read at the start).
2. Ask for something the worker is meant for, for example "Summarize this 5,000-line log" with the path of a log.
3. The agent should call `local_summarize` with the path. `local_status` or the Axiworker dashboard shows the request arriving.
