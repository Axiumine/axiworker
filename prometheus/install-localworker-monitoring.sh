#!/bin/bash
# Install the local worker alert rules (rules/localworker.yml) on a Prometheus server, here or over SSH.
# No scrape job is needed: the dispatcher, llama.cpp and exporter series reach Prometheus through the textfile of the node_exporter
# job you already have. The rules select by metric name only, so they work with any job and instance names.
#
# Usage: install-localworker-monitoring.sh [options]
#   --rules-dir DIR        directory Prometheus reads rule files from (default /etc/prometheus/rules)
#   --config FILE          prometheus.yml, checked with the new rule file in place (default /etc/prometheus/prometheus.yml)
#   --reload-cmd CMD       command that makes Prometheus re-read its configuration (default: systemctl reload prometheus)
#   --ssh-target USER@HOST install on that host instead of this one (needs ssh and tar here, and promtool there)
#   --ssh-port PORT        SSH port of the target (default 22)
#   --priv-cmd CMD         command that runs the install as root on the target (default sudo; use "" when already root)
#   --rules-file FILE      rule file to install (default: rules/localworker.yml beside this script)
#   --dry-run              check the rule file and print what would change; change nothing
# Every option can also come from the environment: AXIWORKER_PROM_RULES_DIR, AXIWORKER_PROM_CONFIG, AXIWORKER_PROM_RELOAD_CMD,
# AXIWORKER_PROM_SSH_TARGET, AXIWORKER_PROM_SSH_PORT, AXIWORKER_PROM_PRIV_CMD.
# The rule file goes in only if promtool accepts it and the whole configuration; otherwise the previous file is put back (or the new
# one removed) and nothing changes. A rule file that was already there is kept as localworker.yml.bak-<date> (the first time only).
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
RULES_FILE="$HERE/rules/localworker.yml"
RULES_DIR=${AXIWORKER_PROM_RULES_DIR:-/etc/prometheus/rules}
CONFIG=${AXIWORKER_PROM_CONFIG:-/etc/prometheus/prometheus.yml}
RELOAD_CMD=${AXIWORKER_PROM_RELOAD_CMD:-systemctl reload prometheus}
SSH_TARGET=${AXIWORKER_PROM_SSH_TARGET:-}
SSH_PORT=${AXIWORKER_PROM_SSH_PORT:-22}
PRIV=${AXIWORKER_PROM_PRIV_CMD-sudo}
DRY=0

die() { echo "error: $*" >&2; exit 1; }
usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --rules-dir) RULES_DIR=${2:?--rules-dir needs a directory}; shift ;;
    --config) CONFIG=${2:?--config needs a file}; shift ;;
    --reload-cmd) RELOAD_CMD=${2:?--reload-cmd needs a command}; shift ;;
    --ssh-target) SSH_TARGET=${2:?--ssh-target needs USER@HOST}; shift ;;
    --ssh-port) SSH_PORT=${2:?--ssh-port needs a port}; shift ;;
    --priv-cmd) PRIV=${2-}; shift ;;
    --rules-file) RULES_FILE=${2:?--rules-file needs a file}; shift ;;
    --dry-run) DRY=1 ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

[ -r "$RULES_FILE" ] || die "cannot read the rule file $RULES_FILE"

install_here() {
  local promtool target backup="" had_rule=0 stamp
  promtool=$(command -v promtool) || die "promtool not found in PATH"
  target="$RULES_DIR/localworker.yml"
  "$promtool" check rules "$RULES_FILE"
  if [ "$DRY" = 1 ]; then
    echo "dry run: would install $RULES_FILE as $target, check $CONFIG with promtool, then run: $RELOAD_CMD"
    return 0
  fi
  [ -d "$RULES_DIR" ] || die "$RULES_DIR does not exist (set --rules-dir to the directory your rule_files entry reads)"
  if [ -e "$target" ]; then
    had_rule=1
    backup=$(mktemp)
    cp -p "$target" "$backup"
    stamp=$(date +%Y%m%d)
    [ -e "$target.bak-$stamp" ] || cp -p "$target" "$target.bak-$stamp"
  fi
  install -m 0644 "$RULES_FILE" "$target"
  if "$promtool" check config "$CONFIG"; then
    # RELOAD_CMD is a command line on purpose (for example "systemctl reload prometheus" or "rc-service prometheus reload")
    # shellcheck disable=SC2086
    $RELOAD_CMD
    echo "DEPLOYED $target (prometheus.yml untouched)"
  else
    if [ "$had_rule" = 1 ]; then install -m 0644 "$backup" "$target"; else rm -f "$target"; fi
    [ -z "$backup" ] || rm -f "$backup"
    die "configuration check failed: nothing changed"
  fi
  [ -z "$backup" ] || rm -f "$backup"
}

if [ -z "$SSH_TARGET" ]; then
  install_here
  exit 0
fi

# Remote: copy this script and the rule file to a private directory on the target, run the script there as root, remove the directory.
SSH=(ssh -p "$SSH_PORT")
remote_dir=$("${SSH[@]}" "$SSH_TARGET" 'umask 077; mktemp -d')
[ -n "$remote_dir" ] || die "cannot create a temporary directory on $SSH_TARGET"
stage=$(mktemp -d)
cleanup() {
  rm -rf "${stage:?}"
  "${SSH[@]}" "$SSH_TARGET" "rm -rf $(printf %q "$remote_dir")" || true
}
trap cleanup EXIT
cp "$0" "$stage/install.sh"
cp "$RULES_FILE" "$stage/localworker.yml"
tar -C "$stage" -cf - . | "${SSH[@]}" "$SSH_TARGET" "tar -C $(printf %q "$remote_dir") -xf -"
cmd=$(printf '%q ' bash "$remote_dir/install.sh" --rules-file "$remote_dir/localworker.yml" --rules-dir "$RULES_DIR" --config "$CONFIG" \
  --reload-cmd "$RELOAD_CMD")
[ "$DRY" = 0 ] || cmd+="--dry-run"
"${SSH[@]}" -t "$SSH_TARGET" "$PRIV $cmd"
