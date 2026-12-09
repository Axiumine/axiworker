# The prompt for your CLAUDE.md

The MCP client gives your agent four tools (`local_checklist`, `local_classify`, `local_summarize`, `local_status`). A few lines in
the agent's instructions decide whether it uses them well: what to hand over, what to keep, and how to treat the answers. Copy one
of the two blocks below into your user-level `~/.claude/CLAUDE.md` (it then holds in every project), or into a project's `CLAUDE.md`.

Pick the block that matches your setup:

- **Without Jev**: the worker is the only helper model your agent has.
- **With Jev**: you also run a separate yes/no gating tool such as Jev (a typed yes/no judge). The second block keeps the two apart, so the
  agent does not hand the same work to both.

Change the port and the file roots to yours. Nothing in these blocks is a secret.

## Version 1: without Jev

Written in caveman ultra style (short fragments, no filler): the model reads it the same and it costs fewer tokens on every session start.

````markdown
## Local worker (small local model): Claude plans, worker executes

Local 1-bit model (llama.cpp, fair queue 127.0.0.1:8090, 1 req at a time, shared by all sessions) = free worker. Tools `mcp__localworker__*` (deferred: ToolSearch "+localworker"). Orchestrator-worker: you = plan + judge. Worker = repetitive reading. Reminder hook (mcp/README.md) may say up/down each turn.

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

Use the Version 1 block, unchanged, and add this one after it:

````markdown
## Jev (typed yes/no judge): narrow gating only

Jev = yes/no label of items vs ONE crisp narrow criterion, to gate next step ("File handles auth?", "Log line = error?"). Tool `mcp__jev__jev_triage` only.

- Never Jev for: reasoning, analysis, summary, extraction, generation, ranking/scoring, research, code review/correctness, security verdicts, math/count/dates, multi-part/vague criteria, final decisions, non-English text, any case where wrong drop is costly. Do yourself.
- Use when: gating 30+ items vs ONE criterion (also before subagent fan-out). Read `uncertain`. `clear_yes` = read next, never verified. Drop `clear_no` only if spot-check sane. Refused = screen by hand. Items already in .json/.jsonl → pass file, don't paste.
- Split of work: Jev = many short items, yes/no, over network. Local worker = read files/diffs on this machine (checklists, classes, summaries). Gate over many items, 1 criterion → Jev. Many files, several checks, or big-file summary → worker. Never send same items to both.
- Privacy: Jev sends items to third party. No secrets, no code you may not share. Worker stays local.
````

## Check that it works

1. Start a new session (the instructions are read at the start).
2. Ask for something the worker is meant for, for example "Summarize this 5,000-line log" with the path of a log.
3. The agent should call `local_summarize` with the path. `local_status` or the Axiworker dashboard shows the request arriving.
