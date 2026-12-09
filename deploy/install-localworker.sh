#!/bin/bash
# install-localworker.sh: the local worker on the GPU, behind a LIGHT queue (dispatcher), with metrics for node_exporter.
#
#   sudo bash deploy/install-localworker.sh [--config FILE] [options]
#
# Every site-specific value (model file, engine binary, key files, ports, users, folders, GPU) comes from /etc/axiworker/axiworker.conf
# (see deploy/axiworker.conf.example, which documents every key and its default). The systemd units and the dispatcher config are
# templates in deploy/templates/, rendered from that file; nothing in the repository is tied to one machine.
#
# Steps (each can be skipped; the order matters: gpu -> dispatcher -> metrics -> clients):
#   gpu         unit localworker-llm: llama.cpp with every layer on the card (-ngl 99), MODEL_PARALLEL slots (default 1). The
#               worker stays on the GPU for good: the unit refuses to start without a GPU (no silent CPU fallback). If the probe fails, or the GPU decodes slower
#               than MIN_DECODE_TPS, the script puts everything back (as --rollback does), says loudly that the GPU rule is NOT
#               met, and exits non-zero: fix the cause (journalctl -u localworker-llm) and run it again.
#               ENGINE_KIND other than llamacpp (vllm, sglang, generic): this step is skipped by itself. The model unit starts llama.cpp's
#               llama-server only; run the other engine yourself on 127.0.0.1:MODEL_PORT (docs/install.md, "Other inference engines").
#   dispatcher  unit dispatcher: LIGHT-only queue on 127.0.0.1:QUEUE_PORT, code in DISPATCHER_DIR. An existing config.json in
#               DISPATCHER_CONF_DIR is kept as it is (--replace-config writes the rendered one, after a backup). With AUDIT=yes the
#               unit also hands the database password and CA to the service (docs/install.md, "With the audit log").
#   metrics     textfile exporter + unit localworker-metrics.timer every 15 s -> TEXTFILE_DIR/localworker.prom (node_exporter serves it).
#               It reads the engine of ENGINE_KIND (llamacpp by default) at ENGINE_URL.
#   clients     CLIENT_USER's ~/.config/localworker/config.json url -> http://127.0.0.1:QUEUE_PORT/v1 (new sessions then use the queue).
#
# Options:
#   --config FILE        config file (default $AXIWORKER_CONF or /etc/axiworker/axiworker.conf)
#   --dry-run            check everything and print what would change; needs no root and changes nothing
#   --render-to DIR      like --dry-run, and also leave the rendered units and config in DIR for you to read
#   --replace-config     overwrite an existing dispatcher config.json with the rendered one (it is backed up first)
#   --update-limits      keep an existing dispatcher config.json but set its limits (MAX_QUEUE ... MAX_CONNECTIONS_PER_KEY of the config
#                        file, and MODEL_PARALLEL as queues.LIGHT.parallel) in it; every other setting stays. A limit missing from the
#                        config file takes its default. Backed up first. Changing MODEL_PARALLEL also changes the model unit (-np and
#                        -c): run the installer without --skip-gpu too, or the dispatcher and the model disagree on the slots
#   --skip-gpu --skip-dispatcher --skip-metrics --skip-clients
#   --rollback DIR       undo one install run from its backup directory (printed at the end of an install)
#
# Keys are never printed. Before anything is replaced, the old file is copied to BACKUP_DIR/install-<time>/ (root-only).
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/.." && pwd)
TEMPLATES="$HERE/templates"
DISP_SRC="$REPO/dispatcher"
CONF=${AXIWORKER_CONF:-/etc/axiworker/axiworker.conf}
UNIT_DIR=/etc/systemd/system
PY=/usr/bin/python3
PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin"   # useradd and friends, also for a dry run as a normal user
DRY=0 RENDER_TO="" REPLACE_CONFIG=0 UPDATE_LIMITS=0 SKIP_GPU=0 SKIP_DISP=0 SKIP_METRICS=0 SKIP_CLIENTS=0 ROLLBACK=""

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --config) shift; CONF=${1:?--config needs a file} ;;
    --dry-run) DRY=1 ;;
    --render-to) shift; RENDER_TO=${1:?--render-to needs a directory}; DRY=1 ;;
    --replace-config) REPLACE_CONFIG=1 ;;
    --update-limits) UPDATE_LIMITS=1 ;;
    --skip-gpu) SKIP_GPU=1 ;;
    --skip-dispatcher) SKIP_DISP=1 ;;
    --skip-metrics) SKIP_METRICS=1 ;;
    --skip-clients) SKIP_CLIENTS=1 ;;
    --rollback) shift; ROLLBACK=${1:?--rollback needs the backup directory} ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
  shift
done

if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ]; then echo "run as root: sudo bash $0 (or add --dry-run to look without changing anything)" >&2; exit 1; fi
run() { if [ "$DRY" = 1 ]; then echo "  + $*"; else "$@"; fi; }
say() { echo "== $*"; }
PROBLEMS=0
problem() {   # a precondition is not met: stop, or in a dry run list it and go on
  if [ "$DRY" = 1 ]; then echo "  ! would stop here: $*" >&2; PROBLEMS=$((PROBLEMS + 1)); else echo "$*" >&2; exit 1; fi
}

# ---------------------------------------------------------------- rollback (needs no config: the backup says what to put back)
do_rollback() { # do_rollback BACKUP_DIR
  local b=$1 kind path
  [ -f "$b/manifest" ] || { echo "no such backup (no manifest): $b" >&2; return 1; }
  say "rollback from $b"
  while read -r kind path; do   # units this install created: stop them before their files go
    case "$kind:$path" in created:"$UNIT_DIR"/*.service|created:"$UNIT_DIR"/*.timer) run systemctl disable --now "$(basename "$path")" 2>/dev/null || true ;; esac
  done < "$b/manifest"
  while read -r kind path; do
    case "$kind" in
      restore) run cp -a "$b/files$path" "$path" ;;
      created) run rm -f "${path:?}" ;;
    esac
  done < "$b/manifest"
  run systemctl daemon-reload
  while read -r kind path; do   # units that existed before come back with their old files
    case "$kind:$path" in restore:"$UNIT_DIR"/*.service) run systemctl restart "$(basename "$path")" || true ;; esac
  done < "$b/manifest"
  echo "rolled back. Users, code folders, generated key files and the config file stay (harmless). Clients use the URL they had before."
}
if [ -n "$ROLLBACK" ]; then
  [ -d "$ROLLBACK" ] || { echo "no such backup directory: $ROLLBACK" >&2; exit 1; }
  do_rollback "$ROLLBACK"
  exit 0
fi

# ---------------------------------------------------------------- config and templates (all rendered before anything changes)
say "config: $CONF"
[ -r "$CONF" ] || { echo "cannot read $CONF: copy deploy/axiworker.conf.example there and edit it (docs/install.md)" >&2; exit 1; }
CONF_ENV=$($PY -I "$HERE/axiworker-config.py" "$CONF" --env) || exit 1
while IFS='=' read -r key value; do printf -v "$key" '%s' "$value"; done <<<"$CONF_ENV"

umask 077
if [ -n "$RENDER_TO" ]; then W=$RENDER_TO; mkdir -p "$W"; chmod 700 "$W"; else W=$(mktemp -d); trap 'rm -rf "${W:?}"' EXIT; fi
for t in localworker-llm.service dispatcher.service localworker-metrics.service dispatcher.config.json; do
  src="$TEMPLATES/$t.in"
  [ -r "$src" ] || { echo "missing template: $src" >&2; exit 1; }
  $PY -I "$HERE/axiworker-config.py" "$CONF" --render "$src" "$W/$t"
done
cp "$TEMPLATES/localworker-metrics.timer" "$W/localworker-metrics.timer"
[ -z "$RENDER_TO" ] || echo "rendered into $W"

# ---------------------------------------------------------------- another engine: only the metrics (and the queue) apply
ENGINE_TARGET=llama   # label of localworker_scrape_success for the engine target: llama for llamacpp, engine for the others
if [ "$ENGINE_KIND" != llamacpp ]; then
  ENGINE_TARGET=engine
  if [ "$SKIP_GPU" = 0 ]; then
    echo "   gpu step skipped: ENGINE_KIND=$ENGINE_KIND (the model unit starts llama.cpp only; run your engine yourself on 127.0.0.1:$MODEL_PORT)" >&2
    SKIP_GPU=1
  fi
fi

# ---------------------------------------------------------------- preconditions
say "preconditions"
if [ "$ENGINE_KIND" != llamacpp ] && { [ "$SKIP_DISP" = 0 ] || [ "$SKIP_METRICS" = 0 ]; }; then
  [ -s "$ENGINE_KEY_FILE" ] || problem "ENGINE_KIND=$ENGINE_KIND: ENGINE_KEY_FILE $ENGINE_KEY_FILE is missing or empty: create it yourself (root-only) with the key you gave the engine, or one line of text when the engine needs no key"
fi
for f in "$DISP_SRC/dispatcher.py" "$REPO/exporter/localworker_exporter.py"; do
  [ -r "$f" ] || { echo "missing or unreadable: $f" >&2; exit 1; }
done
$PY -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null || problem "$PY is missing or older than Python 3.11 (use the system /usr/bin/python3)"
for c in curl systemctl useradd getent; do command -v "$c" >/dev/null || problem "command not found: $c"; done
if [ "$SKIP_GPU" = 0 ]; then
  [ -r "$MODEL_FILE" ] || problem "model file not readable: $MODEL_FILE (MODEL_FILE in $CONF)"
  [ -x "$ENGINE_BIN" ] || problem "engine binary not executable: $ENGINE_BIN (ENGINE_BIN in $CONF)"
  if ! { command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; }; then problem "nvidia-smi fails: no usable GPU or driver"; fi
fi
if [ "$SKIP_METRICS" = 0 ]; then
  [ -d "$TEXTFILE_DIR" ] || problem "node_exporter textfile directory missing: $TEXTFILE_DIR (TEXTFILE_DIR in $CONF; see docs/install.md)"
fi
CLIENT_USER=${CLIENT_USER:-${SUDO_USER:-}}
if [ "$SKIP_CLIENTS" = 0 ] && [ -z "$CLIENT_USER" ]; then
  echo "   clients step skipped: no CLIENT_USER in $CONF and not started through sudo" >&2; SKIP_CLIENTS=1
fi
if [ "$SKIP_CLIENTS" = 0 ] && [ -z "$(getent passwd "$CLIENT_USER" | cut -d: -f6)" ]; then problem "CLIENT_USER $CLIENT_USER does not exist"; fi
if [ "$SKIP_DISP" = 0 ]; then
  CONFIG_JSON="$DISPATCHER_CONF_DIR/config.json"
  KEEP_CONFIG=0
  BLIND=0   # a dry run as a normal user cannot look into the root-only config folder: say so instead of reporting wrong problems
  if [ "$DRY" = 1 ] && [ "$(id -u)" != 0 ] && [ -d "$DISPATCHER_CONF_DIR" ] && [ ! -x "$DISPATCHER_CONF_DIR" ]; then
    BLIND=1
    echo "   note: $DISPATCHER_CONF_DIR is not readable as this user, so the kept config.json and the audit files are not checked: run the dry run with sudo for the exact picture" >&2
  fi
  if [ "$BLIND" = 0 ] && [ -e "$CONFIG_JSON" ] && [ "$REPLACE_CONFIG" = 0 ]; then
    KEEP_CONFIG=1
    # is audit on in the config that stays? (a dispatcher with audit on and a unit without the credentials would not start)
    # prints: audit yes|no|unknown, then the credential names it reads (the file names after ${CREDENTIALS_DIRECTORY}/)
    EXISTING=$($PY -I -c 'import json,sys
try:
    a = json.load(open(sys.argv[1])).get("audit", {})
    prefix = "$" + "{CREDENTIALS_DIRECTORY}/"
    cred = lambda k: str(a.get(k, "")).partition(prefix)[2] or "-"
    print("yes" if a.get("enabled") else "no", cred("password_file"), cred("sslrootcert"))
except Exception:
    print("unknown - -")' "$CONFIG_JSON" 2>/dev/null || echo "unknown - -")
    read -r EXISTING_AUDIT EXISTING_PASS_NAME EXISTING_CA_NAME <<<"$EXISTING"
    echo "   existing $CONFIG_JSON is kept (audit there: $EXISTING_AUDIT); use --replace-config to write the rendered one"
    if [ "$EXISTING_AUDIT" = yes ] && [ "$AUDIT" = yes ]; then
      # the unit hands the files over under their own names: the kept config must ask for exactly those names
      [ "$EXISTING_PASS_NAME" = "$(basename "$AUDIT_PASS_FILE")" ] || problem "the kept config reads the database password as \${CREDENTIALS_DIRECTORY}/$EXISTING_PASS_NAME, but AUDIT_PASS_FILE=$AUDIT_PASS_FILE would be handed over as $(basename "$AUDIT_PASS_FILE"): point AUDIT_PASS_FILE at the file that config names"
      [ "$EXISTING_CA_NAME" = "$(basename "$AUDIT_CA_FILE")" ] || problem "the kept config reads the database CA as \${CREDENTIALS_DIRECTORY}/$EXISTING_CA_NAME, but AUDIT_CA_FILE=$AUDIT_CA_FILE would be handed over as $(basename "$AUDIT_CA_FILE"): point AUDIT_CA_FILE at the file that config names"
    fi
    if [ "$EXISTING_AUDIT" = yes ] && [ "$AUDIT" = no ]; then
      problem "the existing dispatcher config has audit on, but AUDIT=no in $CONF: set AUDIT=yes and AUDIT_HOST there (the unit then hands the password and CA to the service), or pass --replace-config to switch audit off on purpose"
    fi
    if [ "$EXISTING_AUDIT" = no ] && [ "$AUDIT" = yes ]; then
      echo "   note: AUDIT=yes, but the existing config has audit off and stays as it is: edit it, or pass --replace-config" >&2
    fi
  fi
  if [ "$AUDIT" = yes ]; then
    $PY -I -c 'import psycopg' 2>/dev/null || problem "AUDIT=yes needs python3-psycopg for $PY"
    for f in "$AUDIT_PASS_FILE" "$AUDIT_CA_FILE"; do
      [ "$BLIND" = 1 ] || [ -r "$f" ] || problem "AUDIT=yes needs $f (root-only, mode 0600; AUDIT_PASS_FILE and AUDIT_CA_FILE in $CONF; see docs/install.md, \"With the audit log\")"
    done
  fi
fi
if [ "$PROBLEMS" -gt 0 ]; then echo "dry run: $PROBLEMS precondition(s) not met on this machine (listed above)" >&2; fi

# ---------------------------------------------------------------- helpers
authcurl() { # authcurl KEYFILE curl-args...: the key goes through a header file, never through the process list or the output
  local kf=$1; shift
  printf 'Authorization: Bearer %s\n' "$(head -n1 "$kf")" > "$W/h"
  curl -s -m 60 -H @"$W/h" "$@"
}
wait_health() { # wait_health PORT SECONDS
  for _ in $(seq 1 "$2"); do
    if curl -sf -m 2 -o /dev/null "http://127.0.0.1:$1/health"; then return 0; fi
    sleep 1
  done
  return 1
}
chat_probe() { # chat_probe PORT KEYFILE [extra curl args]: prints decode tok/s when it answered, nothing otherwise
  local port=$1 kf=$2; shift 2
  authcurl "$kf" "$@" -H 'Content-Type: application/json' \
    -d "{\"model\":\"$MODEL_ALIAS\",\"messages\":[{\"role\":\"user\",\"content\":\"Count from 1 to 40, separated by commas.\"}],\"max_tokens\":96,\"temperature\":0}" \
    "http://127.0.0.1:$port/v1/chat/completions" |
    $PY -I -c 'import json,sys
d=json.load(sys.stdin)
assert d["choices"][0]["message"]
print(round(d.get("timings",{}).get("predicted_per_second",0),1))' 2>/dev/null || true
}
ensure_user() { # ensure_user NAME: a system user without a login or a home
  getent passwd "$1" >/dev/null || run useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$1"
}

B="$BACKUP_DIR/install-$(date +%Y%m%d-%H%M%S)"
note() { [ "$DRY" = 1 ] || echo "$1" >> "$B/manifest"; }
backup_file() { # backup_file PATH: remember what PATH is now (or that it does not exist), so --rollback can put it back
  local f=$1
  if [ -e "$f" ] || [ -L "$f" ]; then
    run install -d -m 0700 "$B/files$(dirname "$f")"
    run cp -a "$f" "$B/files$f"
    note "restore $f"
  else
    note "created $f"
  fi
}
put() { # put MODE OWNER:GROUP SRC DEST: install a file, after backing up the old one
  backup_file "$4"
  run install -D -m "$1" -o "${2%:*}" -g "${2#*:}" "$3" "$4"
}
make_key() { # make_key FILE MODE: a random key (one line), only when FILE does not exist yet; never printed
  [ ! -e "$1" ] || return 0
  say "creating $1 (random key, mode $2)"
  run install -d -m 0755 "$(dirname "$1")"
  note "created $1"
  if [ "$DRY" = 0 ]; then $PY -I -c 'import secrets; print(secrets.token_urlsafe(36))' > "$1"; chmod "$2" "$1"; fi
}

say "backup in $B"
run install -d -m 0700 "$B"

# ---------------------------------------------------------------- gpu
if [ "$SKIP_GPU" = 0 ]; then
  say "gpu: unit localworker-llm on the card (the model loads in a few seconds; callers of port $MODEL_PORT wait or fail meanwhile)"
  ensure_user "$MODEL_USER"
  make_key "$ENGINE_KEY_FILE" 0600
  if [ -e "$UNIT_DIR/localworker-llm.service.d/gpu.conf" ]; then   # an older install used a drop-in: the full unit replaces it
    backup_file "$UNIT_DIR/localworker-llm.service.d/gpu.conf"
    run rm -f "$UNIT_DIR/localworker-llm.service.d/gpu.conf"
  fi
  put 0644 root:root "$W/localworker-llm.service" "$UNIT_DIR/localworker-llm.service"
  run systemctl daemon-reload
  run systemctl enable localworker-llm
  run systemctl restart localworker-llm
  if [ "$DRY" = 0 ]; then
    fail_gpu() { echo "GPU RULE NOT MET: $1; everything put back so the worker is not left half installed (journalctl -u localworker-llm shows why)" >&2; do_rollback "$B" >&2 || true; exit 1; }
    wait_health "$MODEL_PORT" 180 || fail_gpu "the model did not come up"
    chat_probe "$MODEL_PORT" "$ENGINE_KEY_FILE" >/dev/null   # warm-up
    TPS=$(chat_probe "$MODEL_PORT" "$ENGINE_KEY_FILE")
    PID=$(systemctl show -p MainPID --value localworker-llm)
    ONGPU=no; nvidia-smi --query-compute-apps=pid --format=csv,noheader | grep -qx "$PID" && ONGPU=yes
    echo "   decode ${TPS:-?} tok/s, process $PID on the GPU: $ONGPU"
    if [ -z "$TPS" ] || [ "$ONGPU" = no ] || ! $PY -I -c 'import sys; sys.exit(0 if float(sys.argv[1])>=float(sys.argv[2]) else 1)' "$TPS" "$MIN_DECODE_TPS"; then
      fail_gpu "probe failed, the process is not on the card, or decode is slower than $MIN_DECODE_TPS tok/s"
    fi
  fi
fi

# ---------------------------------------------------------------- dispatcher
if [ "$SKIP_DISP" = 0 ]; then
  say "dispatcher: LIGHT queue on 127.0.0.1:$QUEUE_PORT (audit log in PostgreSQL: $AUDIT)"
  ensure_user "$SERVICE_USER"
  make_key "$CLIENT_KEY_FILE" 0644
  run install -d -m 0755 "$DISPATCHER_DIR"
  for f in "$DISP_SRC"/*.py; do put 0644 root:root "$f" "$DISPATCHER_DIR/$(basename "$f")"; done
  run install -d -m 0750 -o root -g "$SERVICE_USER" "$DISPATCHER_CONF_DIR" "$DISPATCHER_CONF_DIR/keys"
  if [ "$KEEP_CONFIG" = 1 ]; then
    if [ "$UPDATE_LIMITS" = 1 ] && [ "$BLIND" = 0 ]; then
      $PY -I "$HERE/axiworker-config.py" "$CONF" --apply-limits "$CONFIG_JSON" "$W/dispatcher.config.limits.json" || exit 1
      put 0640 "root:$SERVICE_USER" "$W/dispatcher.config.limits.json" "$CONFIG_JSON"
      echo "   kept $CONFIG_JSON with the limits of $CONF"
      if [ "$SKIP_GPU" = 1 ]; then
        echo "   note: --skip-gpu leaves the model unit as it is: MODEL_PARALLEL must equal its -np (run the gpu step to change it)"
      fi
    else
      echo "   kept $CONFIG_JSON (the rendered default is not installed; --update-limits sets only its limits)"
    fi
  else
    put 0640 "root:$SERVICE_USER" "$W/dispatcher.config.json" "$CONFIG_JSON"
  fi
  # the sessions keep the key they have (same value), so nothing changes for them but the URL
  put 0640 "root:$SERVICE_USER" "$CLIENT_KEY_FILE" "$DISPATCHER_CONF_DIR/keys/claude.key"
  # the key the dispatcher uses toward the model; the unit reads it through LoadCredential, not as its own user
  put 0600 root:root "$ENGINE_KEY_FILE" "$DISPATCHER_CONF_DIR/up-light.key"
  put 0644 root:root "$W/dispatcher.service" "$UNIT_DIR/dispatcher.service"
  run systemctl daemon-reload
  run systemctl enable dispatcher
  run systemctl restart dispatcher
  if [ "$DRY" = 0 ]; then
    wait_health "$QUEUE_PORT" 30 || { echo "dispatcher does not answer /health: journalctl -u dispatcher -n 50 (SIGSYS = status 31/SYS: relax SystemCallFilter)" >&2; exit 1; }
    TPS=$(chat_probe "$QUEUE_PORT" "$CLIENT_KEY_FILE" -H 'X-Client-Id: install-probe')
    [ -n "$TPS" ] || { echo "a request through the dispatcher failed: journalctl -u dispatcher -n 50" >&2; exit 1; }
    echo "   request through the dispatcher answered (${TPS} tok/s)"
  fi
fi

# ---------------------------------------------------------------- metrics
if [ "$SKIP_METRICS" = 0 ]; then
  say "metrics: textfile exporter every 15 s -> $TEXTFILE_DIR/localworker.prom"
  run install -d -m 0755 "$EXPORTER_DIR"
  put 0644 root:root "$REPO/exporter/localworker_exporter.py" "$EXPORTER_DIR/localworker_exporter.py"
  put 0644 root:root "$W/localworker-metrics.service" "$UNIT_DIR/localworker-metrics.service"
  put 0644 root:root "$W/localworker-metrics.timer" "$UNIT_DIR/localworker-metrics.timer"
  run systemctl daemon-reload
  run systemctl enable --now localworker-metrics.timer
  if [ "$DRY" = 0 ]; then
    TEXTFILE=$TEXTFILE_DIR/localworker.prom
    sleep 20
    if [ -s "$TEXTFILE" ] && grep -q "^localworker_scrape_success{target=\"$ENGINE_TARGET\"} 1" "$TEXTFILE"; then
      echo "   $TEXTFILE: $(grep -c . "$TEXTFILE") lines, $ENGINE_KIND engine target ok; dispatcher series: $(grep -c '^dispatcher_' "$TEXTFILE")"
    else
      echo "metrics file missing or the engine target ($ENGINE_KIND) not ok: journalctl -u localworker-metrics -n 30" >&2; exit 1
    fi
  fi
fi

# ---------------------------------------------------------------- clients
if [ "$SKIP_CLIENTS" = 0 ]; then
  CLIENT_HOME=$(getent passwd "$CLIENT_USER" | cut -d: -f6)
  CLIENT_CFG="$CLIENT_HOME/.config/localworker/config.json"
  say "clients: $CLIENT_CFG -> http://127.0.0.1:$QUEUE_PORT/v1"
  backup_file "$CLIENT_CFG"
  if [ "$DRY" = 1 ]; then
    echo "  + set url in $CLIENT_CFG"
  else
    $PY -I - "$CLIENT_CFG" "$CLIENT_USER" "http://127.0.0.1:$QUEUE_PORT/v1" "$CLIENT_KEY_FILE" <<'PY'
import json, os, pwd, sys, tempfile
path, owner, url, key_file = sys.argv[1:5]
u = pwd.getpwnam(owner)
try:
    cfg = json.load(open(path))
except FileNotFoundError:
    cfg = {}
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    os.chown(os.path.dirname(path), u.pw_uid, u.pw_gid)
cfg["url"] = url
if key_file != "/etc/localworker/key":
    # the MCP client honours key_file from this file only under /etc/localworker or ~/.config/localworker
    if key_file.startswith("/etc/localworker/") or key_file.startswith(os.path.join(u.pw_dir, ".config", "localworker") + "/"):
        cfg["key_file"] = key_file
    else:
        print("   note: CLIENT_KEY_FILE %s is outside /etc/localworker: set LOCALWORKER_KEY_FILE for the sessions" % key_file)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=2); f.write("\n")
os.chmod(tmp, 0o600); os.chown(tmp, u.pw_uid, u.pw_gid)
os.replace(tmp, path)
PY
  fi
fi

say "done"
if [ "$DRY" = 1 ]; then
  echo "Dry run: nothing was changed. $PROBLEMS precondition(s) not met."
else
  echo "Backup: $B   Roll back with: sudo bash $0 --rollback $B"
  echo "New Claude sessions queue through the dispatcher. Sessions already open keep their old URL until they restart."
  echo "Dashboards: grafana/; alert rules: prometheus/ (docs/install.md, step 'Monitoring')."
fi
