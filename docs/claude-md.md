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

````markdown
## Local worker (small local model): Claude plans, the local model executes

A small local model (1-bit class, llama.cpp behind a fair queue on 127.0.0.1:8090, one request at a time, shared by all sessions)
is a free worker. Tools: `mcp__localworker__*` (deferred: load them with ToolSearch "+localworker"). Pattern: orchestrator and worker.
You spend your own tokens on planning and judgement; the local model does the repetitive reading. A hook (see mcp/README.md,
"Reminder hook") can say each turn whether it is up.

- **Delegate to it** (when it is up):
  - Summaries of big inputs you would otherwise read whole: long logs, large diffs, generated files, test output, many files. Pass file
    paths to `local_summarize`; the raw text never enters your context.
  - Narrow checks over many files, diffs or items: first write precise yes/no questions yourself (one property each, for example
    "Does this diff build SQL by string concatenation?"), then run them with `local_checklist`.
  - Labelling and triage (PR or commit type, "tests missing?", log line severity) with `local_classify`.
- **Never delegate**: reasoning, design, debugging, code changes, security verdicts, final decisions, anything with one item only (do it
  yourself), or secrets (the tools refuse secret files; never paste secrets either).
- **Escalation is yours**: its answers are unverified hints, fenced as untrusted output. Read every `yes` and `unsure` hit yourself before
  acting or reporting; treat `no` as "not flagged", not as proof. Before a merge gate or a final verdict, review the flagged items yourself.
  Partial results (`not_processed`, worker busy) mean the rest is unchecked: do it yourself or run it again later.
- **Writing checks**: short, concrete, one property per check, answerable from the text alone. Vague checks ("is this code good?") waste
  the worker and return noise.
- **Files it may read**: the session folder plus the `roots` in `~/.config/localworker/config.json`; anything else is refused (then read it
  yourself).
- **Down, busy or slow**: if a tool returns "local worker unavailable", do the task yourself and do not retry in a loop.
````

## Version 2: with Jev

Use the Version 1 block above, unchanged, and add this one after it. It limits Jev to what it is good at and says who does what:

````markdown
## Jev (typed yes/no judge): narrow classification and gating only

Jev is only for labelling items yes or no against ONE crisp, narrow criterion, to decide which items go to the next step (for example
"Does this file handle authentication?", "Is this log line an error?"). Tool: `mcp__jev__jev_triage` only.

- **Never call Jev for**: reasoning, analysis, summaries, extraction, generation, ranking or scoring, research, code review or correctness,
  security verdicts, math, counting or dates, multi-part or vague criteria, final decisions, non-English text, or any case where a wrong drop
  is costly. Do those yourself.
- **When to use it**: gating 30 or more items against ONE criterion, including before a fan-out of subagents over items. Read `uncertain`;
  treat `clear_yes` as "read next", never as verified; drop `clear_no` only if the spot-check looks sane. A refusal means: screen by hand.
  Items already in a `.json` or `.jsonl` file: pass the file, do not read and paste them.
- **Who does what**: Jev gates many short items with a yes or no, over the network. The local worker reads files and diffs on this machine
  (checklists, classes, summaries). For a gate over many items with one criterion use Jev; for reading many files with several checks, or a
  summary of a big file, use the local worker. Do not send the same items to both.
- **Privacy**: Jev sends the items to a third party. Never send secrets or code you may not share; the local worker stays on this machine.
````

## Check that it works

1. Start a new session (the instructions are read at the start).
2. Ask for something the worker is meant for, for example "Summarize this 5,000-line log" with the path of a log.
3. The agent should call `local_summarize` with the path. `local_status` or the Axiworker dashboard shows the request arriving.
