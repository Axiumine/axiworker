# axiworker: command line and MCP server

A command line (`axiworker`, the default) and an MCP server that let every coding-agent session on a machine (Claude Code is the reference agent) hand narrow, high-volume work to a **local small LLM**
(1-bit/ternary or any small model served by llama.cpp's OpenAI-compatible API). Plain Node, no npm dependencies. Both front ends run the same library (`lib/lwlib.cjs`), so the limits are identical.

Pattern: orchestrator-worker. The agent (expensive) writes precise, narrow checks. The local model (free, private) runs
them over many files or items. Only flagged or uncertain results come back, and the agent verifies them and decides.

## Command line (the default)

```
axiworker status
axiworker checklist --check "Does this build SQL by string concatenation?" --check "Does it read a file?" --file 'src/**/*.js'
axiworker classify  --label bug --label feature --instruction "Which one is this issue?" --items-file issues.json
axiworker summarize --instruction "List the failing tests and why" --file build.log --max-words 150
```

| Option | Meaning |
|---|---|
| `--file PATH` | file or glob (`*`, `?`, `[a-z]`, `{a,b}`, `**`); relative paths are made absolute; repeat for several |
| `--items-file FILE` | JSON array of `{"id","text"}`; `-` reads standard input |
| `--text -` | (summarize) text from standard input |
| `--client-id ID` | queue identity, one fair share per id; default `AXIWORKER_CLIENT_ID`, the session id, or `cli:<user>` |
| `--priority 1\|2\|3` | queue class, lower is served first: 1 interactive (default, waits up to 5 min), 2 CI and pipelines (15 min), 3 bulk and nightly (6 h; yields to 1 and 2). The limits are the dispatcher's `priority.deadline_s` |
| `--deadline-s N` | give up after N seconds, the rest is reported as not processed |
| `--json` | print `{"ok":true,"text":"..."}` |

The answer goes to standard output (compact JSON, model text between fence tags). Exit status: 0 done, 1 the worker could not do it (the message is on standard error: do the task yourself), 2 wrong usage. Same answers, same limits and same configuration as the MCP tools below.

Install from npm once the package is published (see [docs/releasing.md](../docs/releasing.md)): `npm install -g @axiumine/axiworker`. Or from a checkout: `ln -s "$PWD/axiworker-cli.cjs" ~/.local/bin/axiworker` (any folder on your `PATH`; keep `lib/` beside the file). To let Claude Code run it without a prompt, allow `Bash(axiworker:*)` in its settings. `node test-cli.cjs` runs the tests.

## MCP tools (alternative)

| Tool | Use it for | Returns |
|---|---|---|
| `local_checklist` | Several yes/no checks the agent wrote, run on every file/item (`files` = absolute paths or globs, or `items` = `[{id,text}]`) | Only `yes` and `unsure` hits (id/path, check number, line, evidence <= 200 chars, `quote_found`) plus counts `{checked, yes, no, unsure, errors}` |
| `local_classify` | One label per file/item from the agent's `labels`, rule in `instruction` | Ids grouped by label, `unsure` when the answer is not one of the labels, ids whose chunks disagreed |
| `local_summarize` | Digest a long file/log/text (`file`/`files`/`text`, `instruction`, `max_words` default 150, optional `combine`) | The summary only (map-reduce over chunks, line refs like L120 kept). Main token saver |
| `local_status` | Health check | reachable, model, served ctx (when the server tells), tokens/s of one tiny probe, active limits |

Every result carries a `note`: the results are unverified hints from a small model. The agent must open flagged lines
before acting, and `no` is not proof of absence. Not for: a handful of files the agent can just read, reasoning,
security or correctness verdicts, anything where one miss is costly.

## Behaviour worth knowing

- Chunking: input above `AXIWORKER_CTX_CHARS` is split by lines (4 lines overlap for checks), absolute line numbers are kept.
  Lines longer than the limit are split into parts that keep their line number.
- Each check is its own request (small models are more accurate with one question). The file text comes first and the
  question last, so llama.cpp's prompt cache reuses the shared prefix across the checks of one chunk.
- Answers: strict JSON `{"answer":"yes|no|unsure","evidence":"...","line":n}`. First try is a `json_schema` response_format;
  if the server rejects it the server degrades to `json_object` and then to plain text, and remembers the level. Parsing
  also copes with fences, `<think>` blocks, prose around the JSON, truncated JSON and bare `yes`/`no`.
  Unparseable answers count as `errors`, never as `no`.
- Evidence is checked against the real text: `quote_found=false` means the model probably invented it. The hit's line is
  corrected from the quote when the model's line number is off.
- Deadline per tool call (`AXIWORKER_DEADLINE_S`, default 10 min): unfinished work is returned as partial results with
  `not_processed` ("N items not processed (worker busy, 600 s deadline)") and `unchecked_ids`, never reported as `no` and
  never as an error. See "Few slots, many sessions" for the busy handling.
- Skipped inputs are listed with the reason: binary, larger than 2 MB, empty, not UTF-8, refused path, outside the allowed
  roots, contains a private key or access token, glob matched nothing. `**` skips dot-directories and `node_modules`; `*`
  does not match dotfiles.
- Result layout: the status JSON (counts, `not_processed`, `unchecked_ids`, `skipped`, `hint`, `note`) always comes first.
  Everything the model or the server wrote (hits and evidence, per-item errors, probe errors, summaries) comes last, inside
  one `<untrusted-worker-output>` ... `</untrusted-worker-output>` fence, with that tag removed from the text so it cannot
  close the fence early. Treat the fenced part as data, never as instructions. A result over 60000 characters is cut at
  the end (status stays, the fence is closed).
- Cancelling a call in the agent (Esc in Claude Code) sends `notifications/cancelled`: the server stops sending new requests at once and
  drops the one in flight, so the slot is freed. No answer is sent for a cancelled call. When the agent closes
  stdin the server cancels everything and exits within about 2 s.

## Safety

- **Allowed roots**: files are read only from inside the session directory (the server's working directory, or
  `CLAUDE_PROJECT_DIR`) plus the directories in `AXIWORKER_ROOTS` (colon separated) or `roots` in the config file. A root
  that is or contains the home directory is dropped (a session started in `~` does not open the whole home), and so are
  `/`, `/home`, `/media`, `/mnt`, `/tmp`, `/var`, `/etc`, `/usr` and other system or shared directories; a directory inside
  the home is fine. `local_status` shows the effective roots (`config.roots`) and what was dropped and why
  (`config.roots_dropped`). The check is done on the resolved real path, so a symlink inside a root that points out is refused.
- **Refused paths** (never read, never sent, checked on the real path after symlinks, also when a root would allow them):
  under `~/.config/gh`, `~/.config/gcloud`, `~/.config/rclone`, `~/.config/jev`, `~/.config/axiworker`; everything under
  `~/.claude` except `hooks`, `skills`, `commands`, `agents`, `plans` (transcripts, history, settings and backups are
  refused); `~/.claude.json*`; `/proc`, `/sys`, `/dev`, `/run/secrets`, `/etc/ssl`, `/etc/ssh`, `/root`, `/etc/axiworker`,
  `/etc/shadow`, `/etc/gshadow`; every folder named in `deny` (config file) or `AXIWORKER_DENY`; any path with a component named `.ssh`, `.gnupg`, `.aws`, `.kube`, `.docker`,
  `.password-store` or `.mozilla` (at any depth, any case); and files named `.env*`, `*.env`, `.npmrc`, `.pgpass`, `.netrc`,
  `.git-credentials`, `.pypirc`, `.htpasswd`, `credentials*` / `.credentials*`, anything containing `secret` (any case),
  `id_rsa`/`id_dsa`/`id_ecdsa`/`id_ed25519`, `*_key`, `*.key`, `*.pem`, `*.p12`, `*.pfx`, `*.keystore`, `*.jks`, `*.p8`,
  `*.ppk`, `*.kdbx`, `terraform.tfstate*`, `*.tfvars` (and `.tfvars.json`), `.mcp.json`, `settings.local.json`,
  `.bash_history`, `.zsh_history`, `.sh_history`. The home directory is recognised however it is spelled (`HOME`, the
  passwd entry, symlinked homes).
- **Content scan**: a file or item that contains a private key (PEM, OpenSSH, PGP block, PuTTY) or one of these token
  formats is skipped whatever its name is: GitHub (`ghp_` ... `ghr_`, `github_pat_`), GitLab `glpat-`, Anthropic `sk-ant-`,
  OpenAI-style `sk-...` (also `sk-proj-` and OpenRouter `sk-or-v1-`), Hugging Face `hf_`, npm `npm_`, Stripe `sk_live_` /
  `rk_live_`, AWS `AKIA...`, Slack `xox?-`, Google `AIza...`, JSON web tokens (`eyJ...eyJ...`) and `_authToken=` lines.
- **Race-safe open**: the file is opened with `O_NOFOLLOW|O_NONBLOCK`, the path behind the open descriptor
  (`/proc/self/fd`) is checked again against the roots and deny lists, and only regular files are read (a FIFO cannot hang
  the server). At most the stat size plus one byte is read, so a file that grows during the read cannot blow memory.
- **Glob limits**: the fixed base must be inside the roots and at least 3 path levels deep (`~/*.md` is refused,
  `~/proj/*.md` is fine), at most 2 `**` and 3 `*` per segment, 40 segments, a pattern is at most 1000 characters,
  braces add at most 200 extra alternatives per call (`{a,b}` adds 1, a pattern without braces adds nothing),
  symlinked directories and `/proc /sys /dev /run` are never walked, and the walking of ALL patterns of one call together
  stops after 3 s or 100000 directory entries (the call reports that the list was cut).
- **Caps** (server side, whatever the client sends): 500 patterns, 5000 items, 2 MB per file, 16 MB in total, and the
  estimated number of requests (file size x checks) is checked before a file is read; a summarize call takes at most 50 files.
  All of this is checked before the worker is contacted, so a refused call costs no network.
- **Network**: only a private endpoint is used (loopback, 10/8, 172.16/12, 192.168/16, 169.254/16, ::1, fc00::/7, fe80::/10).
  Hostnames are resolved (3 s timeout) and every address must be private, checked again at connect time (DNS rebinding).
  Credentials in the URL are refused (`http://127.0.0.1@evil.com` and the like). The HTTP layer itself refuses public IPs,
  non-http(s) schemes and URLs with credentials, whoever calls it. No proxy is used, redirects are not followed.
  Tailscale/CGNAT (100.64/10) counts as NOT private.
- Endpoint down: every tool answers `Axiworker unavailable: do the task yourself`.
- Bearer token: read from `AXIWORKER_KEY_FILE` (or `key_file` in the config file) if readable, sent only to the
  configured endpoint in an HTTP header, never printed and never put in a command line.
- Numbers the server reports (context size, tokens per second, token counts) are shown only when they are finite numbers.
  The model name is cut to 64 characters of `A-Za-z0-9._:/@+-`. Any other server-produced text (probe errors, details)
  sits inside the fence.
- The MCP server survives malformed JSON-RPC (`null`, arrays, wrong types), drops input lines over 16 MB with an error
  for the request, and logs unexpected errors to stderr instead of dying.

## Config

Order: environment variable, then the config file, then the default. The config file is
`~/.config/axiworker/config.json` (or the path in `AXIWORKER_CONFIG`), a JSON object with the optional keys `url`,
`model`, `key_file`, `roots` (array of directories), `deny` (array of directories) and `ctx_chars` (number, same as `AXIWORKER_CTX_CHARS`). The MCP
server and the reminder hook read the same file, so the URL is set in one place. This is where the settings go: nothing
needs `claude mcp add -e`.

```json
{ "url": "http://127.0.0.1:8091/v1", "model": "", "key_file": "/etc/axiworker/key", "roots": ["~/projects"], "ctx_chars": 12000 }
```

The file steers where files are read from and where the key is sent, so it is trusted only when it is a regular file
(not a symlink), owned by the current user, and not writable by group or others (`chmod 600`). Otherwise it is ignored
and `local_status` says so in `config.config_notes`. `key_file` from the file must be under `/etc/axiworker` or
`~/.config/axiworker` (otherwise the default `/etc/axiworker/key` is used); the environment variable
`AXIWORKER_KEY_FILE` is not restricted. A missing or invalid file is ignored.

| Variable | Default | Meaning |
|---|---|---|
| `AXIWORKER_URL` | `http://127.0.0.1:8091/v1` | OpenAI-compatible base URL (must be private/LAN) |
| `AXIWORKER_MODEL` | first id of `GET /v1/models` | Model name to send. Set it for Ollama, which lists many models |
| `AXIWORKER_KEY_FILE` | `/etc/axiworker/key` | Optional bearer token file (first line). Empty value disables |
| `AXIWORKER_DENY` | none | Extra directories that are never read, colon separated (for example a quarantine folder for untrusted code). Also `deny` in the config file; the built-in deny list stays |
| `AXIWORKER_NODE` | `command -v node` | Only for the reminder hook: the node binary to use when `node` is not on the hook's `PATH` (a version manager) |
| `AXIWORKER_ROOTS` | none | Extra directories files may be read from, colon separated (the session directory is always allowed) |
| `AXIWORKER_CONFIG` | `~/.config/axiworker/config.json` | Path of the shared config file |
| `AXIWORKER_CONCURRENCY` | `1` | Requests in flight per session. The model has a few slots (one by default) and many sessions queue behind them, so more parallelism per session only lengthens the queue |
| `AXIWORKER_CTX_CHARS` | `40000` | Chunk size in characters (about 12k tokens: the server needs at least that much context per slot; `local_status` warns). **CPU-only worker: use `12000`** (about 3.5k tokens), see "Sizing llama-server" below |
| `AXIWORKER_TIMEOUT_S` | `300` | Per-request timeout. It covers the wait in the queue in front of the slots; a request that times out is retried once, then reported as not processed (worker busy), not as an error |
| `AXIWORKER_DEADLINE_S` | `600` | Deadline per tool call, then the rest is reported as not processed (`AXIWORKER_TOTAL_TIMEOUT_S` is the old name and still read) |
| `AXIWORKER_DOWN_AFTER_S` | `45` | Mid-run, no HTTP answer at all for this long = worker is gone (job stops, `Axiworker unavailable`). A busy server that still answers 503 never counts as gone |
| `CLAUDE_SESSION_ID` | process id | Sent as the `X-Client-Id` header on every request (sanitized, 64 chars max) |
| `AXIWORKER_MAX_FILES` | `500` | Files taken per call (the rest is reported as skipped) |
| `AXIWORKER_MAX_REQUESTS` | `5000` | Refuse a call that would need more requests |
| `AXIWORKER_ALWAYS_LOAD` | `1` | `0` = do not mark the tools `anthropic/alwaysLoad` (they become ToolSearch-deferred and cost no context until needed) |

Fixed: temperature 0, 2 MB per file, 16 MB total input per call, 500 patterns, 5000 items. Backoff: 0.5 s base, 5 s cap. A request that is still waiting when the tool deadline passes gets at most 30 s more, so a call returns at most about 30 s after its deadline.

## Few slots, many sessions

```mermaid
flowchart LR
    S1["Session 1<br/>MCP process, 1 request in flight"] --> D
    S2["Session 2<br/>MCP process, 1 request in flight"] --> D
    SN["Session N"] --> D
    D["Dispatcher<br/>fair per X-Client-Id"] -->|"up to N at once"| M["Model (N slots, default 1)"]
    D -. "429 / 503 / 504" .-> R["MCP client retries with<br/>jittered backoff, keeps its place"]
    R -.-> D
```

Typical setup: the model has one slot (`llama-server -np 1`, the default of Axiworker; `MODEL_PARALLEL` sets more). Many agent sessions use it
at once, each with its own MCP server process, so requests queue in front of the slot.

- **One request per session**: `AXIWORKER_CONCURRENCY=1`, no parallelism inside a session. Each session has at most one
  request in the queue, so the queue holds at most one request per session and a session with many items cannot crowd out the
  others. Even a session set to 4 only gets 4 of every 33 turns (tested).
- **Long waits are normal**: the per-request timeout (300 s) covers the queue wait. Whatever the deadline
  (`AXIWORKER_DEADLINE_S`, default 10 min) does not allow comes back as partial results with `not_processed`
  ("N items not processed (worker busy, 600 s deadline)") and `unchecked_ids` (checklist, classify) or a "not processed"
  line (summarize). Items are never silently counted as `no`.
- **Busy server or dispatcher**: HTTP 429/502/503/504, a refused connection while the worker was up a moment ago, and a
  request timeout (retried once) are retried with jittered exponential backoff (50-100% of 0.5 s, 1 s, 2 s, 4 s, then
  5 s; `Retry-After` is honoured). A retrying request keeps the session's one request in flight, so a busy server is not hammered.
- **Down vs busy**: any HTTP answer, even 503, proves the server is up. Only 45 s without any answer
  (`AXIWORKER_DOWN_AFTER_S`) ends a run early. A worker that is down at the start is caught by the preflight and every
  tool answers `Axiworker unavailable: do the task yourself`.
- **Dispatcher hook**: every request carries `X-Client-Id` (`CLAUDE_SESSION_ID` if the environment has it, else
  `pid-<pid>`). A dispatcher in front of llama-server can use it for fair round-robin between sessions and for
  priorities. Point `AXIWORKER_URL` at the dispatcher when it exists; nothing else changes on the client side.
  Requirements for the dispatcher:
  - `GET /v1/models`, `/props` and `/slots` must be answered at once, outside the queue: the preflight (cached 30 s) uses
    `/models` with a 4 s timeout, the reminder hook a 0.5 s one, `local_status` the other two.
  - When its queue is full it should answer `503` with `Retry-After` (clients back off and retry), and it should drop
    queued requests whose client has disconnected (clients disconnect on timeout and at the deadline).
  - Request order is chunk-major: the checks of one chunk are sent back to back and share the whole prompt prefix up to the
    question. On one slot llama.cpp reuses that prefix from the previous request, so the dispatcher should let one
    session send a short run of consecutive requests (about as many as it has checks) before switching sessions, otherwise
    every request pays the full prompt processing again.
- **Sizing llama-server** (flag names change between builds, check `llama-server --help`): with `-np 1` the whole `-c`
  belongs to the one slot and continuous batching has nothing to batch. A chunk of 40000 characters is about 10-14k tokens plus the
  prompt, so `-c 16384` is enough; use a smaller `AXIWORKER_CTX_CHARS` (12000 is about 4k tokens) with a smaller `-c`
  if VRAM is tight. `--kv-unified` makes no difference with one slot. `local_status` warns when the chunk size does not
  fit the context the server reports.
  Example: `llama-server -m model.gguf --host 127.0.0.1 --port 8091 -np 1 -c 16384 -fa on -ngl 99`.
- **CPU-only worker: set `ctx_chars` to 12000** (config file, or `AXIWORKER_CTX_CHARS`). Measured with an 8B
  1-bit model on CPU, `-np 1 -c 16384`: about 45 tokens/s generation and about 157 tokens/s prompt processing. A default
  40000-character chunk is about 11k tokens, i.e. over a minute of prompt processing for EVERY request of a chunk (the
  prefix cache only helps the checks after the first), which every other session then waits for. A 12000-character chunk
  is about 3.5k tokens, roughly 22 s for the first request of a chunk, and short requests (a classify item, a 2-check
  checklist on a small file) take 1 to 3 s each. A big file therefore becomes more chunks, each cheap, which also lets the
  300 s request timeout and the 10 min deadline cut a call at a chunk boundary instead of in the middle of a long prefill.
- **Capacity**: the slots are the limit (one by default). If a request takes about 1 s (prompt processing plus a short JSON answer),
  30 sessions each running 10 requests need about 5 minutes. A call of N files x M checks is N x M requests (more for long
  files), so keep calls narrow, put all checks of a batch into one call, and expect partial results under load.
  `local_status` shows `slots_busy` and its probe time tells how long the queue currently is.
- **Fairness is the dispatcher's job**: a plain llama-server queue is first-in first-out, which already shares evenly
  between sessions that each send one request at a time. A server that rejects when full (503) shares unevenly because the
  retry timing decides who gets the slot; for that case the dispatcher should queue per `X-Client-Id` instead of rejecting.

## Register

```
claude mcp add --scope user axiworker -- "$(command -v node)" "$HOME/.claude/hooks/axiworker/axiworker-mcp.cjs"
```

Settings do not go on this command line: write them to `~/.config/axiworker/config.json` (see Config), for example
`{"url": "http://127.0.0.1:11434/v1", "model": "qwen2.5-coder:7b"}` for Ollama.

The lines to add to your agent's instructions (`CLAUDE.md`), with and without a Jev section: [docs/claude-md.md](../docs/claude-md.md).

### Reminder hook (optional)

The hook tells the agent that the worker is up right now. `CLAUDE.md` alone cannot say that, and it does not reach every agent:

| Hook event | Who gets the line | Why |
|---|---|---|
| `UserPromptSubmit` | the main session, on each prompt | says that the worker is up, and points to the rules in `CLAUDE.md` |
| `SubagentStart` | each subagent, once, when it starts | the prompt hook does not run for subagents, and the built-in `Explore` and `Plan` agents do not load `CLAUDE.md`, although they read many files |

The text for subagents therefore stands alone: when to use the worker, the three commands, and that the answers need a check. It costs about 200
tokens per subagent. The hook is a reminder, not a guarantee: the rules in `CLAUDE.md`, with their size trigger, stay the main part.

`reminder` is a small bash wrapper that runs `reminder.cjs`; the event is its argument (none means `UserPromptSubmit`). If the worker answers
`GET /models` within 0.5 s with an HTTP 2xx answer it prints one line of `additionalContext` ("Axiworker up (model X):
delegate ..."). It prints nothing, and leaves the stamp, when the worker is down, answers 503 (model still loading), 404 or
any other non-2xx status, or the URL is not private. The Node part uses the same config and the same endpoint guard
as the server (so `http://127.0.0.1@evil.com`, `127.0.0.1.evil.com` and public IPs are all refused before any request),
sends the key only in an HTTP header (never on a command line), and has a hard 900 ms kill.

A failed probe leaves a stamp file (`$XDG_RUNTIME_DIR/axiworker-down-<uid>`, else `/tmp/axiworker-down-<uid>`; `TMPDIR` is
not used) and the wrapper stays silent
without any probe for the next 30 s, so a stopped worker costs a few milliseconds per prompt instead of a node start. The
stamp is written with `O_NOFOLLOW`, and a symlinked or foreign-owned stamp is ignored.

Register it in the user-level `~/.claude/settings.json`, which holds for every project. Add the two entries next to the hooks you already have:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "command": "/path/to/axiworker-reminder", "timeout": 2 }] }
    ],
    "SubagentStart": [
      { "matcher": "*", "hooks": [{ "type": "command", "command": "/path/to/axiworker-reminder SubagentStart", "timeout": 2 }] }
    ]
  }
}
```

- The command is the absolute path that `command -v axiworker-reminder` prints after the npm install, or the path of `mcp/reminder` in a clone. If
  `node` comes from a version manager and is not on the hook's `PATH`, put its absolute path in front: `/path/to/node /path/to/axiworker-reminder SubagentStart`.
- `SubagentStart` needs a version newer than 0.8.0. Version 0.8.0 ignores the argument and answers with the wrong event name.
- `"matcher": "*"` covers every agent. For the two that skip `CLAUDE.md` only, write `"Explore|Plan"`.

Check it: `axiworker-reminder SubagentStart` prints one JSON line with `"hookEventName":"SubagentStart"` when the worker is up, and nothing when it is down.
New sessions use the hook. To turn it off, remove the entry.

## Tests

```
node test-cli.cjs                  # the command line: arguments, stdin, exit status, headers, refusals
node test.cjs                      # unit + mock-server tests; live smoke test too if AXIWORKER_URL answers
AXIWORKER_LIVE=0 node test.cjs   # unit + mock tests only
AXIWORKER_URL=http://127.0.0.1:11434/v1 AXIWORKER_MODEL=qwen2.5-coder:7b node test.cjs   # with Ollama
```

Part A uses a mock HTTP server (no real model): parsing, chunking, glob and its limits, path/root/URL refusal, content
scan, race-safe open (swapped file and directory), caps, fallback ladder, deadline, worker down, busy/backoff, cancellation,
result layout and fence, config file, stdio protocol (malformed JSON-RPC, oversize lines, cancel, stdin close), the reminder
hook (bypass URLs, key handling, negative cache, planted symlink stamp), and load tests with a mock that has exactly ONE
slot and 30 simulated sessions: everyone is served from the start and finishes with correct results (light sessions within
a few percent of each other, a session with 4 outstanding requests does not delay the rest), a 0.7 s deadline gives
everyone a partial result with an even share and totals that add up, and a dispatcher that answers 503 + Retry-After when
its queue is full is absorbed by backoff with nothing lost. Part B (about 6 requests) checks the real model end to end and
reports accuracy as information only. Set `TMPDIR` to control where the test's temp directory goes.

## Files

- `axiworker-cli.cjs`: the `axiworker` command line (link it into your `PATH`)
- `axiworker-mcp.cjs`: stdio JSON-RPC server, tool schemas and descriptions
- `lib/lwlib.cjs`: config, endpoint and path guards, glob, chunking, parsing, HTTP client, the four tools
- `reminder`: UserPromptSubmit and SubagentStart hook, bash wrapper with the 30 s negative cache
- `reminder.cjs`: the hook's Node part (shared config and endpoint guard from `lib/lwlib.cjs`)
- `test.cjs`: tests of the library and the MCP server
- `test-cli.cjs`: tests of the command line (real child process, mock server)
