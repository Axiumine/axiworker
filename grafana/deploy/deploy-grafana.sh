#!/bin/bash
# Deploy the local worker's Grafana pieces to a Grafana host, here or over SSH: the read-only PostgreSQL datasource (and, if you
# ask for it, the Prometheus one), the reader's password file, the database CA, and the two dashboards (docs/audit.md has the whole
# picture). Needs bash, install, tar and python3 here; curl on the target only for --health-url.
#
# Usage: deploy-grafana.sh [options]            (run as root on the Grafana host, or use --ssh-target)
#        deploy-grafana.sh --rollback BACKUP_DIR [options]       undo a files-mode run
#        deploy-grafana.sh --rollback-api DIR [options]          put back the dashboards an API-mode run replaced
#   --config FILE            KEY=VALUE file (keys are the option names in capitals, for example PG_URL); default: the first of
#                            ~/.config/axiworker/grafana-deploy.conf and /etc/axiworker/grafana-deploy.conf that exists
#   --pg-url HOST[:PORT]     the PostgreSQL server of the request log, as Grafana reaches it (required; port default 5432)
#   --pg-user USER           reader login (default grafana_llm_read, see deploy/grafana-reader.sql)
#   --pg-database NAME       database (default llm_dispatcher)
#   --pg-sslmode MODE        require, verify-ca or verify-full (default verify-full; never plain text)
#   --pg-version NNNN        PostgreSQL major version times 100 (default 1600)
#   --pg-uid UID             datasource uid (default axiworker-pg; the dashboard must be generated with the same uid)
#   --pg-password-file FILE  the reader's password, one line; copied to SECRETS_DIR/axiworker-pg.pass (0640). Without it the file
#                            must already be on the Grafana host; the password itself is never printed or put on a command line
#   --ca-file FILE           the CA or server certificate that signed the PostgreSQL certificate; copied to SECRETS_DIR/axiworker-pg-ca.crt
#                            (0644). A file with a private key in it is refused. Without it the file must already be on the host
#   --prom-url URL           also provision the Prometheus datasource at this URL (omit it when you already have one)
#   --prom-uid UID           its uid (default axiworker-prometheus; give your own datasource's uid when you skip --prom-url)
#   --provisioning-dir DIR   Grafana's provisioning directory (default /etc/grafana/provisioning)
#   --secrets-dir DIR        where the password and the CA go (default /etc/grafana/secrets)
#   --dashboards-dir DIR     files mode: where the dashboard JSON goes (default /var/lib/grafana/dashboards/axiworker)
#   --dashboards-src DIR     where localworker.json and localworker-requests.json (and localworker-engine.json) are (default ../dashboards beside this script)
#   --dashboards-mode MODE   files (default: a provisioning provider reads the JSON from --dashboards-dir) or api (POST to Grafana)
#   --folder NAME            Grafana folder for the dashboards (default Local worker)
#   --api-url URL            api mode: Grafana's base URL, for example https://grafana.example.com
#   --api-token-file FILE    api mode: a service-account token, one line. Read here and sent in a header; never printed
#   --api-ca-file FILE       api mode: CA file for an https Grafana with a private CA
#   --api-backup-dir DIR     api mode: where the replaced dashboards are saved (default ~/.local/state/axiworker/grafana-backup)
#   --file-owner USER, --file-group GROUP   owner of the installed files (default root and grafana)
#   --reload-cmd CMD         makes Grafana read the new files (default: systemctl restart grafana-server)
#   --health-url URL         after the reload wait for this URL to answer, else roll back (for example http://127.0.0.1:3000/api/health)
#   --health-timeout SEC     how long to wait for it (default 30)
#   --backup-dir DIR         where replaced files are kept, in a new sub-folder per run (default /var/backups/axiworker/grafana)
#   --ssh-target USER@HOST   deploy on that host instead of this one (needs ssh and tar here)
#   --ssh-port PORT          SSH port of the target (default 22)
#   --priv-cmd CMD           runs the deploy as root on the target (default sudo; use "" when you log in as root)
#   --engine-dashboard       also install the dashboard "Axiworker (other engines)" (localworker-engine.json, for vLLM, SGLang, ...;
#                            generate it with make-localworker-dashboard.py --engine normalized). Default: only Axiworker and
#                            Axiworker: every request
#   --skip-datasources, --skip-dashboards     do only the other part
#   --dry-run                check everything and print what would change; change nothing
# Every option can also come from the environment as AXIWORKER_GRAFANA_<NAME in capitals>, for example AXIWORKER_GRAFANA_PG_URL.
# Order of precedence: option, environment, config file, default.
# Files that are already identical are left alone. A file that is replaced is first copied to BACKUP_DIR/deploy-<time>/ (mode 0700,
# it can hold the password file) with a manifest; if the reload or the health check fails, the run is rolled back by itself.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
KEYS="PROVISIONING_DIR SECRETS_DIR DASHBOARDS_DIR DASHBOARDS_SRC DASHBOARDS_MODE FOLDER FILE_OWNER FILE_GROUP RELOAD_CMD HEALTH_URL
HEALTH_TIMEOUT BACKUP_DIR PG_URL PG_USER PG_DATABASE PG_SSLMODE PG_VERSION PG_UID PG_PASSWORD_FILE CA_FILE PROM_URL PROM_UID API_URL
API_TOKEN_FILE API_CA_FILE API_BACKUP_DIR SSH_TARGET SSH_PORT PRIV_CMD ENGINE_DASHBOARD"

PROVISIONING_DIR=/etc/grafana/provisioning
SECRETS_DIR=/etc/grafana/secrets
DASHBOARDS_DIR=/var/lib/grafana/dashboards/axiworker
DASHBOARDS_SRC="$HERE/../dashboards"
DASHBOARDS_MODE=files
FOLDER="Local worker"
FILE_OWNER=root
FILE_GROUP=grafana
RELOAD_CMD="systemctl restart grafana-server"
HEALTH_URL=
HEALTH_TIMEOUT=30
BACKUP_DIR=/var/backups/axiworker/grafana
PG_URL=
PG_USER=grafana_llm_read
PG_DATABASE=llm_dispatcher
PG_SSLMODE=verify-full
PG_VERSION=1600
PG_UID=axiworker-pg
PG_PASSWORD_FILE=
CA_FILE=
PROM_URL=
PROM_UID=axiworker-prometheus
API_URL=
API_TOKEN_FILE=
API_CA_FILE=
API_BACKUP_DIR="${HOME:-/root}/.local/state/axiworker/grafana-backup"
SSH_TARGET=
SSH_PORT=22
PRIV_CMD=sudo
ENGINE_DASHBOARD=no
SKIP_DATASOURCES=0
SKIP_DASHBOARDS=0
DRY=0
ROLLBACK=
ROLLBACK_API=
STAGE=
CONFIG=
STAGE_OWNED=0
COUNT=0
REMOTE_DIR=

die() { echo "error: $*" >&2; exit 1; }
usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

# ---- configuration: defaults above, then the config file, then the environment, then the options ------------------------------
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [ "${args[i]}" = "--config" ]; then CONFIG=${args[i + 1]:-}; [ -n "$CONFIG" ] || die "--config needs a file"; fi
done
if [ -z "$CONFIG" ]; then
  for f in "${HOME:-/nonexistent}/.config/axiworker/grafana-deploy.conf" /etc/axiworker/grafana-deploy.conf; do
    if [ -r "$f" ]; then CONFIG=$f; break; fi
  done
elif [ ! -r "$CONFIG" ]; then
  die "cannot read the config file $CONFIG"
fi
if [ -n "$CONFIG" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in '' | '#'*) continue ;; esac
    key=${line%%=*}
    [[ "$line" == *=* && "$key" =~ ^[A-Z_]+$ ]] || die "$CONFIG: not a KEY=VALUE line: ${line:0:40}"
    case " ${KEYS//$'\n'/ } " in *" $key "*) ;; *) die "$CONFIG: unknown key $key" ;; esac
    printf -v "$key" '%s' "${line#*=}"
  done < "$CONFIG"
fi
for key in $KEYS; do
  env_name=AXIWORKER_GRAFANA_$key
  if [ -n "${!env_name+x}" ]; then printf -v "$key" '%s' "${!env_name}"; fi
done

while [ $# -gt 0 ]; do
  case "$1" in
    --config) shift ;;
    --pg-url) PG_URL=${2:?--pg-url needs HOST[:PORT]}; shift ;;
    --pg-user) PG_USER=${2:?--pg-user needs a name}; shift ;;
    --pg-database) PG_DATABASE=${2:?--pg-database needs a name}; shift ;;
    --pg-sslmode) PG_SSLMODE=${2:?--pg-sslmode needs a mode}; shift ;;
    --pg-version) PG_VERSION=${2:?--pg-version needs a number}; shift ;;
    --pg-uid) PG_UID=${2:?--pg-uid needs a uid}; shift ;;
    --pg-password-file) PG_PASSWORD_FILE=${2:?--pg-password-file needs a file}; shift ;;
    --ca-file) CA_FILE=${2:?--ca-file needs a file}; shift ;;
    --prom-url) PROM_URL=${2:?--prom-url needs a URL}; shift ;;
    --prom-uid) PROM_UID=${2:?--prom-uid needs a uid}; shift ;;
    --provisioning-dir) PROVISIONING_DIR=${2:?--provisioning-dir needs a directory}; shift ;;
    --secrets-dir) SECRETS_DIR=${2:?--secrets-dir needs a directory}; shift ;;
    --dashboards-dir) DASHBOARDS_DIR=${2:?--dashboards-dir needs a directory}; shift ;;
    --dashboards-src) DASHBOARDS_SRC=${2:?--dashboards-src needs a directory}; shift ;;
    --dashboards-mode) DASHBOARDS_MODE=${2:?--dashboards-mode needs files or api}; shift ;;
    --folder) FOLDER=${2:?--folder needs a name}; shift ;;
    --api-url) API_URL=${2:?--api-url needs a URL}; shift ;;
    --api-token-file) API_TOKEN_FILE=${2:?--api-token-file needs a file}; shift ;;
    --api-ca-file) API_CA_FILE=${2:?--api-ca-file needs a file}; shift ;;
    --api-backup-dir) API_BACKUP_DIR=${2:?--api-backup-dir needs a directory}; shift ;;
    --file-owner) FILE_OWNER=${2:?--file-owner needs a user}; shift ;;
    --file-group) FILE_GROUP=${2:?--file-group needs a group}; shift ;;
    --reload-cmd) RELOAD_CMD=${2:?--reload-cmd needs a command}; shift ;;
    --health-url) HEALTH_URL=${2:?--health-url needs a URL}; shift ;;
    --health-timeout) HEALTH_TIMEOUT=${2:?--health-timeout needs seconds}; shift ;;
    --backup-dir) BACKUP_DIR=${2:?--backup-dir needs a directory}; shift ;;
    --ssh-target) SSH_TARGET=${2:?--ssh-target needs USER@HOST}; shift ;;
    --ssh-port) SSH_PORT=${2:?--ssh-port needs a port}; shift ;;
    --priv-cmd) PRIV_CMD=${2-}; shift ;;
    --engine-dashboard) ENGINE_DASHBOARD=yes ;;
    --skip-datasources) SKIP_DATASOURCES=1 ;;
    --skip-dashboards) SKIP_DASHBOARDS=1 ;;
    --rollback) ROLLBACK=${2:?--rollback needs a backup folder}; shift ;;
    --rollback-api) ROLLBACK_API=${2:?--rollback-api needs a folder}; shift ;;
    --stage) STAGE=${2:?}; shift ;; # internal: apply an already prepared stage folder (used over SSH)
    --dry-run) DRY=1 ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

# ---- validation: nothing odd reaches sed, a path or a command line --------------------------------------------------------------
need_match() { # need_match NAME VALUE REGEX
  [[ "$2" =~ $3 ]] || die "$1 has an unusable value (allowed: $3)"
}
PATH_RE='^/[A-Za-z0-9._/@+-]+$'
NAME_RE='^[A-Za-z0-9_.-]+$'
for v in PROVISIONING_DIR SECRETS_DIR DASHBOARDS_DIR BACKUP_DIR; do need_match "$v" "${!v}" "$PATH_RE"; done
for v in PG_USER PG_DATABASE PG_UID PROM_UID FILE_OWNER FILE_GROUP; do need_match "$v" "${!v}" "$NAME_RE"; done
need_match PG_VERSION "$PG_VERSION" '^[0-9]{3,5}$'
need_match HEALTH_TIMEOUT "$HEALTH_TIMEOUT" '^[0-9]{1,4}$'
need_match SSH_PORT "$SSH_PORT" '^[0-9]{1,5}$'
need_match FOLDER "$FOLDER" '^[A-Za-z0-9 _.-]+$'
case "$PG_SSLMODE" in require | verify-ca | verify-full) ;; *) die "PG_SSLMODE must be require, verify-ca or verify-full" ;; esac
case "$DASHBOARDS_MODE" in files | api) ;; *) die "DASHBOARDS_MODE must be files or api" ;; esac
case "$ENGINE_DASHBOARD" in yes | no) ;; *) die "ENGINE_DASHBOARD must be yes or no" ;; esac
[ -z "$PG_URL" ] || need_match PG_URL "$PG_URL" '^[A-Za-z0-9._-]+(:[0-9]{1,5})?$'
[ -z "$PROM_URL" ] || need_match PROM_URL "$PROM_URL" '^https?://[A-Za-z0-9._:/-]+$'
[ -z "$API_URL" ] || need_match API_URL "$API_URL" '^https?://[A-Za-z0-9._:/-]+$'
[ -z "$HEALTH_URL" ] || need_match HEALTH_URL "$HEALTH_URL" '^(https?|file)://[A-Za-z0-9._:/?=&-]+$'
[ -z "$SSH_TARGET" ] || need_match SSH_TARGET "$SSH_TARGET" '^[A-Za-z0-9._@-]+$'
if [ -n "$PG_URL" ] && [[ "$PG_URL" != *:* ]]; then PG_URL="$PG_URL:5432"; fi
[ "$PG_URL" != "db.example.com:5432" ] || die "db.example.com is the placeholder of the example files: give your own server with --pg-url"

stamp=$(date +%Y%m%d-%H%M%S)
SSH=(ssh -p "$SSH_PORT")

# ---- the apply side (runs on the Grafana host, as root) ----------------------------------------------------------------------
run_reload() {
  echo "reload: $RELOAD_CMD"
  bash -c "$RELOAD_CMD"
}

wait_healthy() {
  [ -n "$HEALTH_URL" ] || return 0
  local i
  for ((i = 0; i < HEALTH_TIMEOUT || i == 0; i++)); do
    if curl -fsS --max-time 5 -o /dev/null "$HEALTH_URL" 2>/dev/null; then echo "healthy: $HEALTH_URL"; return 0; fi
    sleep 1
  done
  return 1
}

rollback_from() { # rollback_from BACKUP_DIR: put replaced files back, remove created ones, reload
  local dir=$1 kind dest
  [ -r "$dir/manifest" ] || die "$dir has no manifest: not a backup of this script"
  while read -r kind dest; do
    case "$kind" in
      restore) cp -p "$dir/files$dest" "$dest"; echo "restored $dest" ;;
      created) rm -f -- "$dest"; echo "removed $dest" ;;
      createddir) ;; # folders stay (harmless, may hold other files)
    esac
  done < "$dir/manifest"
  run_reload
}

apply_plan() { # apply_plan STAGE
  local stage=$1 kind mode src dest backup="" changed=0
  umask 022
  getent group "$FILE_GROUP" > /dev/null || die "group $FILE_GROUP does not exist on this host (--file-group)"
  id -u "$FILE_OWNER" > /dev/null 2>&1 || die "user $FILE_OWNER does not exist on this host (--file-owner)"
  while read -r kind mode src dest; do
    if [ "$kind" = need ] && [ ! -r "$dest" ]; then
      die "$dest is missing on this host: give --pg-password-file / --ca-file or create it first (docs/audit.md)"
    fi
    if [ "$kind" = needdir ] && [ ! -d "$dest" ]; then
      die "$dest is not a directory on this host: is Grafana installed here? (--provisioning-dir)"
    fi
  done < "$stage/plan"
  if [ "$DRY" = 1 ]; then
    while read -r kind mode src dest; do
      case "$kind" in
        need) echo "  = $dest exists" ;;
        needdir) ;;
        dir)
          if [ -d "$dest" ]; then echo "  = $dest exists"; else echo "  + install -d -m $mode -o $FILE_OWNER -g $FILE_GROUP $dest"; fi ;;
        file)
          if [ -e "$dest" ] && cmp -s "$stage/$src" "$dest"; then echo "  = $dest is unchanged"
          elif [ -e "$dest" ]; then echo "  + replace $dest (old one saved first), mode $mode"
          else echo "  + install -m $mode -o $FILE_OWNER -g $FILE_GROUP $dest"; fi ;;
      esac
    done < "$stage/plan"
    echo "dry run: then run: $RELOAD_CMD${HEALTH_URL:+, wait for $HEALTH_URL}; nothing was changed"
    return 0
  fi
  backup="$BACKUP_DIR/deploy-$stamp"
  install -d -m 0700 "$BACKUP_DIR" "$backup"
  : > "$backup/manifest"
  while read -r kind mode src dest; do
    case "$kind" in
      dir)
        if [ ! -d "$dest" ]; then
          install -d -m "$mode" -o "$FILE_OWNER" -g "$FILE_GROUP" "$dest"
          echo "createddir $dest" >> "$backup/manifest"
        fi ;;
      file)
        if [ -e "$dest" ] && cmp -s "$stage/$src" "$dest"; then echo "unchanged $dest"; continue; fi
        if [ -e "$dest" ]; then
          install -d -m 0700 "$backup/files$(dirname "$dest")"
          cp -p "$dest" "$backup/files$dest"
          echo "restore $dest" >> "$backup/manifest"
        else
          echo "created $dest" >> "$backup/manifest"
        fi
        install -m "$mode" -o "$FILE_OWNER" -g "$FILE_GROUP" "$stage/$src" "$dest"
        echo "installed $dest"
        changed=1 ;;
    esac
  done < "$stage/plan"
  if [ "$changed" = 0 ]; then
    echo "nothing changed: every file was already in place (no reload)"
    return 0
  fi
  if run_reload && wait_healthy; then
    echo "DEPLOYED (files saved in $backup; undo with --rollback $backup)"
  else
    echo "the reload or the health check failed: rolling back" >&2
    rollback_from "$backup" || echo "WARNING: the rollback reload failed too, check Grafana by hand" >&2
    die "rolled back; the old files are back (saved in $backup)"
  fi
}

cleanup() {
  if [ "$STAGE_OWNED" = 1 ]; then rm -rf "${STAGE:?}"; fi
  if [ -n "$REMOTE_DIR" ]; then "${SSH[@]}" "$SSH_TARGET" "rm -rf $(printf %q "$REMOTE_DIR")" || true; fi
}
trap cleanup EXIT

if [ -n "$ROLLBACK" ]; then
  if [ -z "$SSH_TARGET" ]; then
    rollback_from "$ROLLBACK"
  else
    REMOTE_DIR=$("${SSH[@]}" "$SSH_TARGET" 'umask 077; mktemp -d')
    [ -n "$REMOTE_DIR" ] || die "cannot create a temporary directory on $SSH_TARGET"
    "${SSH[@]}" "$SSH_TARGET" "cat > $(printf %q "$REMOTE_DIR")/deploy-grafana.sh" < "$0"
    cmd=$(printf '%q ' bash "$REMOTE_DIR/deploy-grafana.sh" --rollback "$ROLLBACK" --reload-cmd "$RELOAD_CMD")
    # shellcheck disable=SC2029
    "${SSH[@]}" -t "$SSH_TARGET" "$PRIV_CMD $cmd"
  fi
  exit 0
fi

if [ -n "$ROLLBACK_API" ]; then
  [ -n "$API_URL" ] && [ -n "$API_TOKEN_FILE" ] || die "--rollback-api needs --api-url and --api-token-file"
  api_args=(restore --url "$API_URL" --token-file "$API_TOKEN_FILE")
  [ -z "$API_CA_FILE" ] || api_args+=(--ca-file "$API_CA_FILE")
  exec python3 -I "$HERE/grafana_api.py" "${api_args[@]}" "$ROLLBACK_API"
fi

if [ -n "$STAGE" ]; then # internal: we are on the target, the files are staged
  apply_plan "$STAGE"
  exit 0
fi

# ---- the prepare side (here): render everything into a private stage folder ---------------------------------------------------------
add_dir() { printf 'dir %s - %s\n' "$1" "$2" >> "$STAGE/plan"; }          # add_dir MODE DEST (created when missing)
add_need() { printf 'need - - %s\n' "$1" >> "$STAGE/plan"; }                # add_need DEST (a file that must exist on the target)
add_needdir() { printf 'needdir - - %s\n' "$1" >> "$STAGE/plan"; }         # add_needdir DEST (a folder that must exist on the target)
add_file() { # add_file MODE DEST SRC
  COUNT=$((COUNT + 1))
  cp "$3" "$STAGE/files/$COUNT"
  printf 'file %s files/%s %s\n' "$1" "$COUNT" "$2" >> "$STAGE/plan"
}

# has_line FILE TEXT: a line that is TEXT, or starts with TEXT and a space (a trailing comment)
has_line() { awk -v w="$2" 'BEGIN { r = 1 } $0 == w || index($0, w " ") == 1 { r = 0 } END { exit r }' "$1"; }

# check_dashboard FILE UID...: valid JSON, and every datasource uid it names is one of the given uids
check_dashboard() {
  python3 -I - "$@" << 'PY'
import json, sys
path, allowed = sys.argv[1], set(sys.argv[2:])
with open(path, encoding="utf-8") as f:
    doc = json.load(f)
found = set()
def walk(x):
    if isinstance(x, dict):
        ds = x.get("datasource")
        if isinstance(ds, dict) and ds.get("uid"):
            found.add(ds["uid"])
        for v in x.values():
            walk(v)
    elif isinstance(x, list):
        for v in x:
            walk(v)
walk(doc)
bad = sorted(found - allowed - {"grafana", "-- Grafana --"})
if bad:
    sys.exit(f"{path} points at datasource uid {', '.join(bad)}, but the datasources are {', '.join(sorted(allowed))}: "
             "pass --pg-uid / --prom-uid, or regenerate the dashboard with the uid you use")
PY
}

umask 077
STAGE=$(mktemp -d)
STAGE_OWNED=1
mkdir "$STAGE/files"
: > "$STAGE/plan"
RENDER="$STAGE/render"
mkdir "$RENDER"
PROV_SRC="$HERE/../provisioning"
command -v python3 > /dev/null || die "python3 is needed here (to check the dashboard JSON)"

if [ "$SKIP_DATASOURCES" = 0 ]; then
  [ -n "$PG_URL" ] || die "--pg-url is required (the PostgreSQL server of the request log, as Grafana reaches it)"
  [ -r "$PROV_SRC/datasource-localworker-pg.yaml" ] || die "cannot read $PROV_SRC/datasource-localworker-pg.yaml"
  sed -e "s|^\(    uid: \).*|\1$PG_UID|" \
    -e "s|^\(    url: \).*|\1$PG_URL|" \
    -e "s|^\(    user: \).*|\1$PG_USER|" \
    -e "s|^\(    database: \).*|\1$PG_DATABASE|" \
    -e "s|^\(      sslmode: \)[a-z-]*|\1$PG_SSLMODE|" \
    -e "s|^\(      postgresVersion: \)[0-9]*|\1$PG_VERSION|" \
    -e "s|/etc/grafana/secrets|$SECRETS_DIR|g" \
    "$PROV_SRC/datasource-localworker-pg.yaml" > "$RENDER/pg.yaml"
  for want in "    uid: $PG_UID" "    url: $PG_URL" "    user: $PG_USER" "    database: $PG_DATABASE" "      sslmode: $PG_SSLMODE" \
    "      postgresVersion: $PG_VERSION"; do
    has_line "$RENDER/pg.yaml" "$want" || die "the datasource template changed shape: no line '$want' after rendering"
  done
  add_needdir "$PROVISIONING_DIR"
  add_dir 0755 "$PROVISIONING_DIR/datasources"
  add_file 0640 "$PROVISIONING_DIR/datasources/datasource-localworker-pg.yaml" "$RENDER/pg.yaml"
  add_dir 0750 "$SECRETS_DIR"
  if [ -n "$PG_PASSWORD_FILE" ]; then
    [ -s "$PG_PASSWORD_FILE" ] || die "cannot read $PG_PASSWORD_FILE or it is empty"
    add_file 0640 "$SECRETS_DIR/axiworker-pg.pass" "$PG_PASSWORD_FILE"
  else
    add_need "$SECRETS_DIR/axiworker-pg.pass"
  fi
  if [ -n "$CA_FILE" ]; then
    [ -s "$CA_FILE" ] || die "cannot read $CA_FILE or it is empty"
    grep -q 'BEGIN CERTIFICATE' "$CA_FILE" || die "$CA_FILE holds no PEM certificate"
    if grep -q 'PRIVATE KEY' "$CA_FILE"; then die "$CA_FILE holds a private key: give only the public certificate"; fi
    add_file 0644 "$SECRETS_DIR/axiworker-pg-ca.crt" "$CA_FILE"
  else
    add_need "$SECRETS_DIR/axiworker-pg-ca.crt"
  fi
  if [ -n "$PROM_URL" ]; then
    sed -e "s|^\(    uid: \).*|\1$PROM_UID|" -e "s|^\(    url: \).*|\1$PROM_URL|" \
      "$PROV_SRC/datasource-localworker-prometheus.yaml" > "$RENDER/prom.yaml"
    has_line "$RENDER/prom.yaml" "    url: $PROM_URL" || die "the Prometheus datasource template changed shape"
    add_file 0644 "$PROVISIONING_DIR/datasources/datasource-localworker-prometheus.yaml" "$RENDER/prom.yaml"
  fi
fi

DASH_FILES=()
if [ "$SKIP_DASHBOARDS" = 0 ]; then
  DASH_NAMES="localworker localworker-requests"
  [ "$ENGINE_DASHBOARD" = no ] || DASH_NAMES="$DASH_NAMES localworker-engine"
  for name in $DASH_NAMES; do
    [ -r "$DASHBOARDS_SRC/$name.json" ] || die "cannot read $DASHBOARDS_SRC/$name.json (regenerate with grafana/make-*.py)"
    check_dashboard "$DASHBOARDS_SRC/$name.json" "$PG_UID" "$PROM_UID"
    DASH_FILES+=("$DASHBOARDS_SRC/$name.json")
  done
  if [ "$DASHBOARDS_MODE" = files ]; then
    sed -e "s|^\(      path: \).*|\1$DASHBOARDS_DIR|" -e "s|^\(  - name: \).*|\1$FOLDER|" -e "s|^\(    folder: \).*|\1$FOLDER|" \
      "$PROV_SRC/dashboards-localworker.yaml" > "$RENDER/provider.yaml"
    has_line "$RENDER/provider.yaml" "      path: $DASHBOARDS_DIR" || die "the dashboard provider template changed shape"
    add_needdir "$PROVISIONING_DIR"
    add_dir 0755 "$PROVISIONING_DIR/dashboards"
    add_file 0644 "$PROVISIONING_DIR/dashboards/dashboards-localworker.yaml" "$RENDER/provider.yaml"
    add_dir 0755 "$(dirname "$DASHBOARDS_DIR")"
    add_dir 0755 "$DASHBOARDS_DIR"
    for f in "${DASH_FILES[@]}"; do add_file 0644 "$DASHBOARDS_DIR/$(basename "$f")" "$f"; done
  else
    [ -n "$API_URL" ] && [ -n "$API_TOKEN_FILE" ] || die "--dashboards-mode api needs --api-url and --api-token-file"
    [ -s "$API_TOKEN_FILE" ] || die "cannot read $API_TOKEN_FILE or it is empty"
  fi
fi

[ -s "$STAGE/plan" ] || [ "$DASHBOARDS_MODE" = api ] || die "nothing to do (--skip-datasources and --skip-dashboards both given?)"

# ---- apply: here or over SSH ---------------------------------------------------------------------------------------------------------
if [ ! -s "$STAGE/plan" ]; then
  echo "no files to install (dashboards go through the API)"
elif [ -z "$SSH_TARGET" ]; then
  [ "$DRY" = 1 ] || [ "$(id -u)" = 0 ] || echo "note: not running as root; the install may fail on /etc paths" >&2
  apply_plan "$STAGE"
else
  REMOTE_DIR=$("${SSH[@]}" "$SSH_TARGET" 'umask 077; mktemp -d')
  [ -n "$REMOTE_DIR" ] || die "cannot create a temporary directory on $SSH_TARGET"
  cp "$0" "$STAGE/deploy-grafana.sh"
  tar -C "$STAGE" -cf - . | "${SSH[@]}" "$SSH_TARGET" "tar -C $(printf %q "$REMOTE_DIR") -xf -"
  cmd=$(printf '%q ' bash "$REMOTE_DIR/deploy-grafana.sh" --stage "$REMOTE_DIR" --backup-dir "$BACKUP_DIR" --file-owner "$FILE_OWNER" \
    --file-group "$FILE_GROUP" --reload-cmd "$RELOAD_CMD" --health-timeout "$HEALTH_TIMEOUT")
  [ -z "$HEALTH_URL" ] || cmd+=$(printf '%q ' --health-url "$HEALTH_URL")
  [ "$DRY" = 0 ] || cmd+="--dry-run"
  # shellcheck disable=SC2029
  "${SSH[@]}" -t "$SSH_TARGET" "$PRIV_CMD $cmd"
fi

# ---- dashboards through the API (runs here, against the Grafana URL) -----------------------------------------------------------------
if [ "$SKIP_DASHBOARDS" = 0 ] && [ "$DASHBOARDS_MODE" = api ]; then
  api_args=(deploy --url "$API_URL" --token-file "$API_TOKEN_FILE" --folder "$FOLDER" --backup-dir "$API_BACKUP_DIR/$stamp")
  [ -z "$API_CA_FILE" ] || api_args+=(--ca-file "$API_CA_FILE")
  [ "$DRY" = 0 ] || api_args+=(--dry-run)
  python3 -I "$HERE/grafana_api.py" "${api_args[@]}" "${DASH_FILES[@]}"
fi
