# Quality gates and secrets

This page covers `scripts/secrets.py` (how scripts read secrets), `scripts/quality.py` (quality gates) and `qodana.yaml` (static analysis with Qodana).

## How a script reads a secret

`scripts/secrets.py` resolves one secret by name, in this order:

1. **Infisical**, when it is configured. An Infisical value always wins.
2. The process **environment**.
3. The **`.env`** file at the repository root (or the file named in `AXIWORKER_ENV_FILE`).

```mermaid
flowchart TD
    ASK["Script asks for a secret by name"] --> CFG{"Infisical configured?<br/>(any of the 5 required settings set)"}
    CFG -->|yes| INF["Ask Infisical"]
    INF -->|"value"| WIN["Use it (always wins)"]
    INF -->|"unreachable, identity refused,<br/>secret missing, not allowed"| FAIL["Fail with the cause<br/>(never fall back)"]
    CFG -->|no| ENV{"In the process environment?"}
    ENV -->|yes| USE["Use it"]
    ENV -->|no| DOT{"In .env at the repository root?"}
    DOT -->|yes| USE
    DOT -->|no| MISS["Fail: secret not found"]
```

Steps 2 and 3 are used only when Infisical is **not configured**. If Infisical is configured but cannot answer (server unreachable, identity refused, secret missing, token not allowed to read it), the call **fails with the cause**. It never falls back to the environment or to `.env`, because that would hide a broken setup and let a stale value win silently.

An empty value counts as not set, in all three places.

The value is never printed or logged, never appears in an error message, and reaches a child process only through that process's environment. The Infisical connection settings are removed from the environment of the child, so a child cannot reuse the machine identity.

### Connection settings (once per machine)

Infisical is configured when any of the five required settings is present. Then all five must be present, or the call fails and names the missing ones.

| Setting | Required | Meaning |
|---|---|---|
| `INFISICAL_URL` | yes | Base URL, for example `https://infisical.example.com`. `https` only; `http` is accepted on loopback (`127.0.0.1`, `localhost`, `::1`) for tests. |
| `INFISICAL_CLIENT_ID` | yes | Machine identity client id (universal auth). |
| `INFISICAL_CLIENT_SECRET` | yes | Machine identity client secret. |
| `INFISICAL_PROJECT_ID` | yes | Project id. |
| `INFISICAL_ENV` | yes | Environment slug, for example `prod`. |
| `INFISICAL_SECRET_PATH` | no | Folder of the secrets. Default `/`. |
| `INFISICAL_CA_FILE` | no | PEM file with the CA that signs the server certificate (private CA). |
| `INFISICAL_API_VERSION` | no | `v4` (default) or `v3` for an older server. |
| `INFISICAL_TIMEOUT` | no | Seconds per request. Default 10. |

They come from the process environment or from a user-level file **outside the repository**:

```
~/.config/axiworker/infisical.env      (or $XDG_CONFIG_HOME/axiworker/infisical.env)
```

The file holds `KEY=VALUE` lines, must be a regular file owned by you and **mode 600**; the script refuses a file that group or others can read. A value in the environment overrides the same key in the file. `AXIWORKER_INFISICAL_FILE` names another path.

```
install -d -m 700 ~/.config/axiworker
umask 077
cat > ~/.config/axiworker/infisical.env <<'EOF2'
INFISICAL_URL=https://infisical.example.com
INFISICAL_CLIENT_ID=<machine identity client id>
INFISICAL_CLIENT_SECRET=<machine identity client secret>
INFISICAL_PROJECT_ID=<project id>
INFISICAL_ENV=prod
INFISICAL_SECRET_PATH=/
EOF2
```

Do not put these settings in the repository or in `.env`.

### Check it

```
python3 -I scripts/secrets.py status            # how secrets will be resolved (no values)
python3 -I scripts/secrets.py check QODANA_TOKEN  # "QODANA_TOKEN: ok (infisical)" or the cause
python3 -I scripts/secrets.py run -s QODANA_TOKEN -- some-command   # the value goes to some-command's environment only
```

Use `-I` (isolated mode) so a stray file in the current directory cannot shadow a standard library module.

### Use it from Python

The file is named `secrets.py`, like a standard library module, so do not `import secrets`. Load it by path, as `scripts/quality.py` does:

```python
import importlib.util, sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("axiworker_secrets", Path("scripts/secrets.py"))
module = importlib.util.module_from_spec(spec)
sys.modules["axiworker_secrets"] = module
spec.loader.exec_module(module)

store = module.SecretStore()
env = store.child_env(["QODANA_TOKEN"])       # copy of os.environ plus the value, without INFISICAL_*
```

`SecretStore.resolve(name)` returns the value with its source (`infisical`, `environment` or `.env`); printing the result shows `value=<hidden>`. `SecretError.kind` is one of `config`, `unreachable`, `auth`, `denied`, `missing`, `server`.

## The Qodana gate

```
python3 -I scripts/quality.py gate qodana                 # scan the repository
python3 -I scripts/quality.py gate qodana --dry-run       # resolve the token, show the command, run nothing
python3 -I scripts/quality.py gate qodana --linter qodana-python -- --baseline results.sarif
```

The gate reads `QODANA_TOKEN` through `scripts/secrets.py` and passes it to the `qodana` CLI **only in the process environment**: never on a command line, never printed. Every line Qodana prints is filtered, so the value cannot reach the gate's output even if Qodana echoed it. Qodana runs in a container; the CLI forwards the token to it from its own environment.

| Exit code | Meaning |
|---|---|
| 0 | The gate passed. |
| 1 | Qodana ran and reported problems at or above the thresholds in `qodana.yaml`. |
| 2 | The token or the configuration is unusable (the message gives the cause). Qodana was not started. |
| 3 | The `qodana` program is not installed. |

Requirements: the [Qodana CLI](https://www.jetbrains.com/help/qodana/qodana-cli.html) and Docker.

### Which linter

`qodana.yaml` uses **`qodana-python-community`**: it is free and covers Python, which is most of the code (`dispatcher/`, `exporter/`, `scripts/`). A community linter needs no licence; the token only lets the results upload to the Qodana Cloud project.

It does **not** analyse JavaScript, so `mcp/` is outside Qodana's view. The only single linter for both languages is the paid `qodana-python` (Python, JavaScript, TypeScript); `qodana-js` is paid and JavaScript only. JavaScript is covered meanwhile by CodeQL (`javascript-typescript`) and the MCP tests. To use the paid linter, change `linter:` in `qodana.yaml` to `qodana-python` and make sure the Qodana Cloud project has the licence.

The gate fails on any `critical` or `high` problem (`failureConditions` in `qodana.yaml`). Do not raise those numbers to make a run pass; fix the problem, or record existing problems in a baseline (`--baseline`).

### Fresh worktree, no `.env`

A new git worktree has no untracked `.env`. With Infisical configured on the machine, `gate qodana` needs nothing in the worktree: the token comes from Infisical. Without Infisical, the token must be in the environment or in a `.env` in that worktree.

## Owner steps

These need the owner; the scripts and tests do not.

1. Create the project in Qodana Cloud and copy its project token.
2. In Infisical, add a secret named `QODANA_TOKEN` in the project, environment and folder that the connection settings point to.
3. Create a machine identity with universal auth and give it **read** access to that project and environment (read only, nothing else).
4. Write `~/.config/axiworker/infisical.env` (above) on every machine that runs the gate, mode 600.
5. Check: `python3 -I scripts/secrets.py check QODANA_TOKEN`, then `python3 -I scripts/quality.py gate qodana`.

Never paste a token or client secret into a chat, an issue, a pull request or a commit.

## Troubleshooting

| Message | Cause |
|---|---|
| `config: incomplete settings, missing ...` | Some `INFISICAL_*` settings are set but not all five required ones. |
| `config: ... must not be readable by group or others` | `chmod 600` the connection file. |
| `auth: login refused` | Wrong `INFISICAL_CLIENT_ID` or `INFISICAL_CLIENT_SECRET`, or the identity has no universal auth. |
| `denied: identity may not read this secret` | The identity lacks read access to that project, environment or folder. |
| `missing: not found in Infisical` | No secret of that name in that project, environment and folder (check `INFISICAL_ENV` and `INFISICAL_SECRET_PATH`). |
| `unreachable: cannot reach ...` | Server down, wrong URL, TLS certificate not trusted (set `INFISICAL_CA_FILE`), or the timeout was reached. |
| `server: unexpected redirect` | `INFISICAL_URL` points at a redirect; use the final URL. Redirects are never followed, so the token cannot travel to another host. |

## Tests

```
python3 -I -m unittest discover -s scripts/tests
```

The tests run a fake Infisical server on `127.0.0.1` and a fake `qodana` program. They cover login, secret fetch (API v4 and v3), wrong identity, unreachable server, timeout, missing secret, no fallback, precedence over the environment and `.env`, connection file permissions, and that no secret value appears in output, error text or tracebacks. They never contact a real server and never run Qodana.
