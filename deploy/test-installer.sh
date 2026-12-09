#!/bin/bash
# Tests of install-localworker.sh that touch nothing on the machine: rendering, dry run, rollback listing, and the scrub of the output.
# Run from anywhere:   bash deploy/test-installer.sh
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/.." && pwd)
INSTALL="$HERE/install-localworker.sh"
T=$(mktemp -d)
trap 'rm -rf "${T:?}"' EXIT
pass=0; fail=0
ok() { pass=$((pass + 1)); echo "  ok   $1"; }
bad() { fail=$((fail + 1)); echo "  FAIL $1"; }
check() { # check NAME COMMAND...: the command must succeed
  local name=$1; shift
  if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi
}
check_not() { # check_not NAME COMMAND...: the command must fail
  local name=$1; shift
  if "$@" >/dev/null 2>&1; then bad "$name"; else ok "$name"; fi
}

# a fixture machine: every path lives under $T
mkdir -p "$T/engine" "$T/conf/keys" "$T/textfile"
printf '#!/bin/sh\n' > "$T/engine/llama-server"; chmod 755 "$T/engine/llama-server"
: > "$T/model.gguf"; echo test-key-0123456789abcdef > "$T/conf/keys/claude.key"; echo test-key-0123456789abcdef > "$T/conf/up-light.key"
cat > "$T/axiworker.conf" <<CONF
MODEL_FILE=$T/model.gguf
ENGINE_BIN=$T/engine/llama-server
ENGINE_KEY_FILE=$T/engine.key
MODEL_PORT=18091
QUEUE_PORT=18090
MODEL_ALIAS=test-model
DISPATCHER_CONF_DIR=$T/conf
DISPATCHER_DIR=$T/code/dispatcher
EXPORTER_DIR=$T/code/exporter
TEXTFILE_DIR=$T/textfile
CLIENT_KEY_FILE=$T/client.key
BACKUP_DIR=$T/backups
CLIENT_USER=nobody
CONF

echo "render"
check "--render-to writes the five files" bash -c "bash '$INSTALL' --render-to '$T/out' --config '$T/axiworker.conf' && [ \$(ls '$T/out' | wc -l) -ge 5 ]"
check_not "no @PLACEHOLDER@ is left in the rendered files" grep -rE '@[A-Z][A-Z0-9_]*@' "$T/out"
check "ports and names from the config reach the units" bash -c "grep -q -- '--port 18091' '$T/out/localworker-llm.service' && grep -q -- '--alias test-model' '$T/out/localworker-llm.service' && grep -q 'http://127.0.0.1:18090' '$T/out/localworker-metrics.service'"
check "the rendered dispatcher config is JSON" python3 -c "import json,sys; json.load(open(sys.argv[1]))" "$T/out/dispatcher.config.json"
check "the dispatcher accepts the rendered config" env CREDENTIALS_DIRECTORY="$T/conf" /usr/bin/python3 "$REPO/dispatcher/dispatcher.py" "$T/out/dispatcher.config.json" --check-config
if command -v systemd-analyze >/dev/null; then
  mkdir -p "$T/units"
  for u in localworker-llm.service dispatcher.service localworker-metrics.service localworker-metrics.timer; do cp "$T/out/$u" "$T/units/axtest-$u"; done
  sed -i 's/^Unit=.*//' "$T/units/axtest-localworker-metrics.timer"
  check_not "systemd-analyze finds no syntax problem in the units" bash -c "systemd-analyze verify '$T/units'/axtest-* 2>&1 | grep -Ei 'unknown (key|section)|invalid|failed to parse|bad (unit|syntax)|missing .=.'"
else
  echo "  skip systemd-analyze not installed"
fi
check_not "the rendered files hold no private reference" grep -rnEI '(192\.168\.|\b10\.[0-9]+\.[0-9]+\.[0-9]+|\.l[a]n\b|/media/(ai|nvme|hdd)|/home/[a-z]+)' "$T/out" "$HERE/templates" "$HERE/axiworker.conf.example"
check "the default renders one slot: -c 16384 -np 1, and the dispatcher gets parallel 1" bash -c "grep -q -- '-c 16384 -np 1 -ngl 99' '$T/out/localworker-llm.service' && python3 -c \"import json,sys; sys.exit(json.load(open(sys.argv[1]))['queues']['LIGHT']['parallel'] != 1)\" '$T/out/dispatcher.config.json'"
{ cat "$T/axiworker.conf"; printf 'MODEL_CONTEXT=8192\nMODEL_PARALLEL=4\n'; } > "$T/par.conf"
check "MODEL_PARALLEL=4 renders -c 32768 -np 4 (the context is per slot) and parallel 4 in the dispatcher config" bash -c "bash '$INSTALL' --render-to '$T/out-par' --config '$T/par.conf' >/dev/null 2>&1 && grep -q -- '-c 32768 -np 4 -ngl 99' '$T/out-par/localworker-llm.service' && python3 -c \"import json,sys; sys.exit(json.load(open(sys.argv[1]))['queues']['LIGHT']['parallel'] != 4)\" '$T/out-par/dispatcher.config.json'"
check "the dispatcher accepts the config rendered with parallel 4" env CREDENTIALS_DIRECTORY="$T/conf" /usr/bin/python3 "$REPO/dispatcher/dispatcher.py" "$T/out-par/dispatcher.config.json" --check-config
{ cat "$T/axiworker.conf"; printf 'MODEL_PARALLEL=17\n'; } > "$T/par-bad.conf"
check_not "MODEL_PARALLEL=17 is refused" bash "$INSTALL" --dry-run --config "$T/par-bad.conf"
check "the installer help says MODEL_PARALLEL also needs the gpu step" bash -c "sed -n 1,45p '$INSTALL' | grep -q 'without --skip-gpu'"

check "the metrics unit reads the llama.cpp engine by default" grep -q -- '--engine llamacpp' "$T/out/localworker-metrics.service"
echo "another engine: only the queue and the metrics apply"
printf 'ENGINE_KEY_FILE=%s/engine.key\nMODEL_PORT=18000\nENGINE_KIND=vllm\nQUEUE_PORT=18090\nDISPATCHER_CONF_DIR=%s/conf\nDISPATCHER_DIR=%s/code/dispatcher\nEXPORTER_DIR=%s/code/exporter\nTEXTFILE_DIR=%s/textfile\nCLIENT_KEY_FILE=%s/client.key\nBACKUP_DIR=%s/backups\nCLIENT_USER=nobody\n' "$T" "$T" "$T" "$T" "$T" "$T" "$T" > "$T/vllm.conf"
check "ENGINE_KIND=vllm needs neither MODEL_FILE nor ENGINE_BIN (render works)" bash "$INSTALL" --render-to "$T/out-vllm" --config "$T/vllm.conf"
check "the metrics unit gets --engine vllm and the URL of MODEL_PORT" bash -c "grep -q -- '--engine vllm' '$T/out-vllm/localworker-metrics.service' && grep -q -- '--engine-url http://127.0.0.1:18000' '$T/out-vllm/localworker-metrics.service'"
check_not "no @PLACEHOLDER@ is left in the vllm files" grep -rE '@[A-Z][A-Z0-9_]*@' "$T/out-vllm"
echo test-key-0123456789abcdef > "$T/engine.key"
bash "$INSTALL" --dry-run --config "$T/vllm.conf" > "$T/vllm-dry.txt" 2>&1 || true
check "the dry run skips the gpu step by itself and says why" grep -q 'gpu step skipped: ENGINE_KIND=vllm' "$T/vllm-dry.txt"
check_not "and plans no model unit" grep -q 'localworker-llm' "$T/vllm-dry.txt"
check "the dispatcher and metrics steps are still planned" bash -c "grep -q '^== dispatcher' '$T/vllm-dry.txt' && grep -q '^== metrics' '$T/vllm-dry.txt'"
rm -f "$T/engine.key"
bash "$INSTALL" --dry-run --config "$T/vllm.conf" > "$T/vllm-nokey.txt" 2>&1 || true
check "without ENGINE_KEY_FILE a non-llama.cpp install says to create it" grep -q 'ENGINE_KIND=vllm: ENGINE_KEY_FILE' "$T/vllm-nokey.txt"
check_not "an unknown ENGINE_KIND is refused" bash -c "{ cat '$T/axiworker.conf'; echo ENGINE_KIND=trtllm; } > '$T/badkind.conf'; bash '$INSTALL' --dry-run --config '$T/badkind.conf'"

echo "dry run"
if bash "$INSTALL" --dry-run --config "$T/axiworker.conf" > "$T/dry.txt" 2>&1; then ok "--dry-run exits 0 as a normal user"; else bad "--dry-run exits 0 as a normal user"; fi
check "the dry run lists the steps" grep -q '^== dispatcher' "$T/dry.txt"
check "the dry run says nothing was changed" grep -q 'nothing was changed' "$T/dry.txt"
check "the dry run lists every dispatcher module (timings.py too)" grep -q 'dispatcher/timings.py' "$T/dry.txt"
check_not "the dry run created no backup folder" test -e "$T/backups"
check_not "the dry run created no key file" test -e "$T/engine.key"
check_not "the dry run printed no key value" grep -q 'test-key-0123' "$T/dry.txt"
check_not "with every step skipped the dry run plans no change" bash -c "bash '$INSTALL' --dry-run --skip-gpu --skip-dispatcher --skip-metrics --skip-clients --config '$T/axiworker.conf' | grep -E '^  \+ (install|systemctl|useradd|cp|rm) ' | grep -v 'install -d -m 0700 $T/backups'"

echo "an existing dispatcher config is kept; the audit variant"
cp "$T/axiworker.conf" "$T/kept.conf"; echo '{"audit": {"enabled": false}}' > "$T/conf/config.json"
bash "$INSTALL" --dry-run --config "$T/kept.conf" > "$T/kept.txt" 2>&1 || true
check "an existing config.json is kept" grep -q 'is kept (audit there: no)' "$T/kept.txt"
check_not "the dry run plans no write of config.json" grep -qE '^  \+ install .*/conf/config.json$' "$T/kept.txt"
cp "$T/axiworker.conf" "$T/lim.conf"; echo "CLIENT_MAX_QUEUE=5" >> "$T/lim.conf"
echo '{"audit": {"enabled": false}, "queues": {"LIGHT": {"client_max_queue": 32}}}' > "$T/conf/config.json"
bash "$INSTALL" --dry-run --update-limits --config "$T/lim.conf" > "$T/lim.txt" 2>&1 || true
check "--update-limits keeps the config and writes only its limits" grep -q 'kept .*/conf/config.json with the limits of' "$T/lim.txt"
check "--update-limits backs the old config up" grep -qE '^  \+ cp -a .*/conf/config.json ' "$T/lim.txt"
{ cat "$T/axiworker.conf"; printf 'MODEL_PARALLEL=3\n'; } > "$T/limpar.conf"
check "--update-limits sets queues.LIGHT.parallel from MODEL_PARALLEL" bash -c "bash '$INSTALL' --dry-run --update-limits --config '$T/limpar.conf' 2>&1 | grep -q 'queues.LIGHT.parallel: default -> 3'"
check "--update-limits with --skip-gpu says the model unit is not touched" bash -c "bash '$INSTALL' --dry-run --update-limits --skip-gpu --config '$T/limpar.conf' 2>&1 | grep -q 'MODEL_PARALLEL must equal its -np'"
check "without --update-limits the limits stay as they are" bash -c "bash '$INSTALL' --dry-run --config '$T/lim.conf' 2>&1 | grep -q 'sets only its limits'"
bash "$INSTALL" --dry-run --replace-config --config "$T/kept.conf" > "$T/repl.txt" 2>&1 || true
check "--replace-config backs the old config up" grep -qE '^  \+ cp -a .*/conf/config.json ' "$T/repl.txt"
check "--replace-config writes the rendered config" grep -qE '^  \+ install .*/conf/config.json$' "$T/repl.txt"
echo '{"audit": {"enabled": true}}' > "$T/conf/config.json"
bash "$INSTALL" --dry-run --config "$T/kept.conf" > "$T/kept2.txt" 2>&1 || true
check "a kept config with audit on and AUDIT=no is a problem (the unit would lack the credentials)" grep -q 'would stop here: the existing dispatcher config has audit on' "$T/kept2.txt"
echo test-key-0123456789abcdef > "$T/conf/dispatcher-pg.pass"; echo cert > "$T/conf/db-ca.crt"; chmod 600 "$T/conf/dispatcher-pg.pass" "$T/conf/db-ca.crt" "$T/conf/keys/claude.key" "$T/conf/up-light.key"
{ cat "$T/axiworker.conf"; printf 'AUDIT=yes\nAUDIT_HOST=192.0.2.10\nAUDIT_REQUEST_LOG=yes\n'; } > "$T/audit.conf"
bash "$INSTALL" --dry-run --config "$T/audit.conf" > "$T/kept3.txt" 2>&1 || true
check_not "with AUDIT=yes the same kept config is no problem" grep -q 'has audit on, but AUDIT=no' "$T/kept3.txt"
echo "an older layout: the kept config names other credential files"
cat > "$T/conf/config.json" <<'JSON'
{"audit": {"enabled": true, "password_file": "${CREDENTIALS_DIRECTORY}/dispatcher-pg.pass", "sslrootcert": "${CREDENTIALS_DIRECTORY}/server-ca.crt"}}
JSON
bash "$INSTALL" --dry-run --config "$T/audit.conf" > "$T/names1.txt" 2>&1 || true
check "a kept config that reads server-ca.crt, with the default db-ca.crt, is a problem" grep -q 'kept config reads the database CA as .*server-ca.crt' "$T/names1.txt"
check_not "the matching password name is no problem" grep -q 'kept config reads the database password' "$T/names1.txt"
cp "$T/conf/db-ca.crt" "$T/conf/server-ca.crt"
{ cat "$T/audit.conf"; printf 'AUDIT_CA_FILE=%s/conf/server-ca.crt\n' "$T"; } > "$T/audit-old.conf"
bash "$INSTALL" --dry-run --config "$T/audit-old.conf" > "$T/names2.txt" 2>&1 || true
check_not "with AUDIT_CA_FILE on that file the kept config is no problem" grep -q 'would stop here' "$T/names2.txt"
check "the unit hands the CA over under the name the kept config reads" bash -c "bash '$INSTALL' --render-to '$T/out-old' --config '$T/audit-old.conf' >/dev/null 2>&1 && grep -q 'LoadCredential=server-ca.crt:$T/conf/server-ca.crt' '$T/out-old/dispatcher.service'"
rm -f "$T/conf/config.json" "$T/conf/server-ca.crt"
check "AUDIT=yes renders the credentials and the database address into the unit" bash -c "bash '$INSTALL' --render-to '$T/out-audit' --config '$T/audit.conf' >/dev/null 2>&1 && grep -q 'LoadCredential=dispatcher-pg.pass:' '$T/out-audit/dispatcher.service' && grep -q 'IPAddressAllow=192.0.2.10' '$T/out-audit/dispatcher.service'"
check "the dispatcher accepts the rendered audit config" env CREDENTIALS_DIRECTORY="$T/conf" STATE_DIRECTORY="$T/state" /usr/bin/python3 "$REPO/dispatcher/dispatcher.py" "$T/out-audit/dispatcher.config.json" --check-config
check_not "AUDIT=no renders no database credentials" grep -q 'dispatcher-pg.pass' "$T/out/dispatcher.service"
printf 'MODEL_FILE=/x/m.gguf\nENGINE_BIN=/x/e\nENGINE_KEY_FILE=/x/k\nAUDIT=yes\n' > "$T/noaudithost.conf"
check_not "AUDIT=yes without AUDIT_HOST is refused" bash "$INSTALL" --dry-run --config "$T/noaudithost.conf"

if [ "$(id -u)" != 0 ]; then
  echo "a dry run as a normal user cannot see a root-only config folder"
  mkdir -p "$T/closed"; chmod 000 "$T/closed"
  sed "s#^DISPATCHER_CONF_DIR=.*#DISPATCHER_CONF_DIR=$T/closed#" "$T/audit.conf" > "$T/blind.conf"
  bash "$INSTALL" --dry-run --config "$T/blind.conf" > "$T/blind.txt" 2>&1 || true
  check "it says so instead of listing missing audit files" grep -q 'run the dry run with sudo' "$T/blind.txt"
  check_not "and it reports no missing audit file" grep -q 'AUDIT=yes needs' "$T/blind.txt"
  chmod 700 "$T/closed"
fi

echo "config errors stop before any change"
printf 'MODEL_FILE=/x/m.gguf\nENGINE_BIN=/x/e\nENGINE_KEY_FILE=/x/k\nTYPO_KEY=1\n' > "$T/typo.conf"
check_not "an unknown key is refused" bash "$INSTALL" --dry-run --config "$T/typo.conf"
printf 'ENGINE_BIN=/x/e\nENGINE_KEY_FILE=/x/k\n' > "$T/missing.conf"
check_not "a missing required key is refused" bash "$INSTALL" --dry-run --config "$T/missing.conf"
printf 'MODEL_FILE=/x/m.gguf\nENGINE_BIN=/x/e\nENGINE_KEY_FILE=/x/k\nQUEUE_PORT=99999\n' > "$T/port.conf"
check_not "a port out of range is refused" bash "$INSTALL" --dry-run --config "$T/port.conf"
check_not "a missing config file is refused" bash "$INSTALL" --dry-run --config "$T/nope.conf"
check_not "an unknown option is refused" bash "$INSTALL" --frobnicate

echo "rollback"
check_not "--rollback of a folder that does not exist fails" bash "$INSTALL" --rollback "$T/nope"
mkdir -p "$T/bk/files/etc/systemd/system"
echo old > "$T/bk/files/etc/systemd/system/dispatcher.service"
printf 'restore /etc/systemd/system/dispatcher.service\ncreated /etc/systemd/system/localworker-metrics.timer\n' > "$T/bk/manifest"
if bash "$INSTALL" --dry-run --rollback "$T/bk" > "$T/rb.txt" 2>&1; then ok "rollback listing exits 0"; else bad "rollback listing exits 0"; fi
check "rollback restores the old unit" grep -q "cp -a $T/bk/files/etc/systemd/system/dispatcher.service /etc/systemd/system/dispatcher.service" "$T/rb.txt"
check "rollback stops and removes a unit the install created" bash -c "grep -q 'systemctl disable --now localworker-metrics.timer' '$T/rb.txt' && grep -q 'rm -f /etc/systemd/system/localworker-metrics.timer' '$T/rb.txt'"
check "rollback restarts a unit that existed before" grep -q 'systemctl restart dispatcher.service' "$T/rb.txt"

echo
echo "installer tests: $pass passed, $fail failed"
[ "$fail" = 0 ]
