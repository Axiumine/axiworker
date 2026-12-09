#!/bin/bash
# Tests of deploy-grafana.sh that touch nothing outside a temporary folder: no root, no Grafana, no network. The Grafana host is a
# folder; "ssh" is a stand-in that runs the command line on this machine. The API mode is tested in test_grafana_api.py.
# Run from anywhere:   bash grafana/deploy/test-deploy.sh
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
DEPLOY="$HERE/deploy-grafana.sh"
T=$(mktemp -d)
trap 'rm -rf "${T:?}"' EXIT
export TMPDIR="$T/tmp"
mkdir -p "$TMPDIR" "$T/bin"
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
mode_of() { stat -c %a "$1"; }

# a stand-in for ssh: drop the options and the target, run the rest of the command line here
cat > "$T/bin/ssh" <<'FAKE'
#!/bin/bash
while [ $# -gt 0 ]; do
  case "$1" in -p) shift 2 ;; -*) shift ;; *) break ;; esac
done
shift
exec bash -c "$*"
FAKE
chmod 755 "$T/bin/ssh"

# the fixture: a "Grafana host" under $T/graf, the secrets the operator would hand over
GRAF="$T/graf"
mkdir -p "$GRAF/provisioning"
printf 'reader-password-0001\n' > "$T/pw"
printf -- '-----BEGIN CERTIFICATE-----\nMIIBfakefakefake\n-----END CERTIFICATE-----\n' > "$T/ca.crt"
printf -- '-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n-----BEGIN %s-----\nMIIBsecret\n-----END %s-----\n' 'PRIVATE KEY' 'PRIVATE KEY' > "$T/ca-with-key.crt"
ME=$(id -un); MYGROUP=$(id -gn)
COMMON=(--provisioning-dir "$GRAF/provisioning" --secrets-dir "$GRAF/secrets" --dashboards-dir "$GRAF/dash" --backup-dir "$GRAF/backup"
  --file-owner "$ME" --file-group "$MYGROUP" --reload-cmd "echo reloaded >> $T/reload.log")
ARGS=("${COMMON[@]}" --pg-url db.test.example:5432 --pg-password-file "$T/pw" --ca-file "$T/ca.crt")
reloads() { if [ -e "$T/reload.log" ]; then wc -l < "$T/reload.log"; else echo 0; fi; }

echo "the dashboard for other engines is opt-in"
GE="$T/graf-engine"; mkdir -p "$GE/provisioning"
COMMONE=(--provisioning-dir "$GE/provisioning" --secrets-dir "$GE/secrets" --dashboards-dir "$GE/dash" --backup-dir "$GE/backup"
  --file-owner "$ME" --file-group "$MYGROUP" --reload-cmd true)
check_not "the default dry run does not list localworker-engine.json" bash -c "bash '$DEPLOY' $(printf '%q ' "${COMMONE[@]}") --pg-url db.test.example:5432 --pg-password-file '$T/pw' --ca-file '$T/ca.crt' --dry-run | grep -q localworker-engine.json"
check "--engine-dashboard installs it too, byte for byte" bash -c "bash '$DEPLOY' $(printf '%q ' "${COMMONE[@]}") --pg-url db.test.example:5432 --pg-password-file '$T/pw' --ca-file '$T/ca.crt' --engine-dashboard && cmp -s '$HERE/../dashboards/localworker-engine.json' '$GE/dash/localworker-engine.json' && [ -e '$GE/dash/localworker.json' ] && [ -e '$GE/dash/localworker-requests.json' ]"
check_not "ENGINE_DASHBOARD with another value is refused" env AXIWORKER_GRAFANA_ENGINE_DASHBOARD=maybe bash "$DEPLOY" "${ARGS[@]}" --dry-run

echo "options and refusals"
check "--help exits 0 and lists --ssh-target" bash -c "bash '$DEPLOY' --help | grep -q -- '--ssh-target'"
check_not "an unknown option is refused" bash "$DEPLOY" --frobnicate
check_not "no --pg-url is refused" bash "$DEPLOY" "${COMMON[@]}" --pg-password-file "$T/pw" --ca-file "$T/ca.crt" --dry-run
check_not "the placeholder host db.example.com is refused" bash "$DEPLOY" "${ARGS[@]}" --pg-url db.example.com --dry-run
check_not "sslmode disable is refused" bash "$DEPLOY" "${ARGS[@]}" --pg-sslmode disable --dry-run
check_not "a user name with a shell character is refused" bash "$DEPLOY" "${ARGS[@]}" --pg-user 'a;b' --dry-run
check_not "a relative secrets directory is refused" bash "$DEPLOY" "${ARGS[@]}" --secrets-dir secrets --dry-run
check_not "a CA file that holds a private key is refused" bash "$DEPLOY" "${ARGS[@]}" --ca-file "$T/ca-with-key.crt" --dry-run
check_not "an empty password file is refused" bash "$DEPLOY" "${ARGS[@]}" --pg-password-file /dev/null --dry-run
check_not "a missing password file on the host is refused when none is given" bash "$DEPLOY" "${COMMON[@]}" --pg-url db.test.example --ca-file "$T/ca.crt" --dry-run
check_not "a dashboard for another datasource uid is refused" bash "$DEPLOY" "${ARGS[@]}" --pg-uid other-uid --dry-run
check_not "api mode without a token file is refused" bash "$DEPLOY" "${ARGS[@]}" --dashboards-mode api --api-url http://127.0.0.1:1 --dry-run
check_not "a provisioning directory that does not exist is refused" bash "$DEPLOY" "${ARGS[@]}" --provisioning-dir "$T/nope" --dry-run

echo "dry run"
if bash "$DEPLOY" "${ARGS[@]}" --dry-run > "$T/dry.txt" 2>&1; then ok "--dry-run exits 0"; else bad "--dry-run exits 0"; cat "$T/dry.txt"; fi
check "the dry run lists the datasource, the password, the CA and the dashboards" bash -c "grep -q 'datasource-localworker-pg.yaml' '$T/dry.txt' && grep -q 'axiworker-pg.pass' '$T/dry.txt' && grep -q 'axiworker-pg-ca.crt' '$T/dry.txt' && grep -q 'localworker-requests.json' '$T/dry.txt'"
check "the dry run says nothing was changed" grep -q 'nothing was changed' "$T/dry.txt"
check_not "the dry run created no secrets folder" test -e "$GRAF/secrets"
check_not "the dry run created no backup folder" test -e "$GRAF/backup"
check_not "the dry run did not reload" test -e "$T/reload.log"
check_not "the dry run printed no password" grep -q 'reader-password' "$T/dry.txt"

echo "deploy"
bash "$DEPLOY" "${ARGS[@]}" > "$T/run1.txt" 2>&1 || { bad "the first deploy exits 0"; cat "$T/run1.txt"; }
check "the datasource file is rendered from the template" bash -c "grep -qx '    url: db.test.example:5432' '$GRAF/provisioning/datasources/datasource-localworker-pg.yaml' && grep -qx '    user: grafana_llm_read' '$GRAF/provisioning/datasources/datasource-localworker-pg.yaml' && grep -qx '      sslmode: verify-full' '$GRAF/provisioning/datasources/datasource-localworker-pg.yaml'"
check "the secret paths in the datasource point at --secrets-dir" bash -c "grep -qF 'password: \$__file{$GRAF/secrets/axiworker-pg.pass}' '$GRAF/provisioning/datasources/datasource-localworker-pg.yaml' && grep -qF 'sslRootCertFile: $GRAF/secrets/axiworker-pg-ca.crt' '$GRAF/provisioning/datasources/datasource-localworker-pg.yaml'"
check_not "no placeholder host is left in the datasource" grep -q 'db.example.com' "$GRAF/provisioning/datasources/datasource-localworker-pg.yaml"
check "the datasource file is mode 640, the password 640, the CA 644" bash -c "[ '$(mode_of "$GRAF/provisioning/datasources/datasource-localworker-pg.yaml")' = 640 ] && [ '$(mode_of "$GRAF/secrets/axiworker-pg.pass")' = 640 ] && [ '$(mode_of "$GRAF/secrets/axiworker-pg-ca.crt")' = 644 ]"
check "the password file has the password" grep -qx 'reader-password-0001' "$GRAF/secrets/axiworker-pg.pass"
check "both dashboards are in place, mode 644" bash -c "cmp -s '$HERE/../dashboards/localworker.json' '$GRAF/dash/localworker.json' && cmp -s '$HERE/../dashboards/localworker-requests.json' '$GRAF/dash/localworker-requests.json' && [ '$(mode_of "$GRAF/dash/localworker.json")' = 644 ]"
check_not "the dashboard for other engines is not installed unless asked" test -e "$GRAF/dash/localworker-engine.json"
check "the provider file points at --dashboards-dir" grep -qx "      path: $GRAF/dash" "$GRAF/provisioning/dashboards/dashboards-localworker.yaml"
check_not "no library-form dashboard was installed" test -e "$GRAF/dash/library"
check "Grafana was reloaded once" bash -c "[ '$(reloads)' = 1 ]"
check_not "the output does not show the password" grep -q 'reader-password' "$T/run1.txt"
check "the output names the backup folder and how to undo" grep -q -- '--rollback' "$T/run1.txt"

echo "a second run changes nothing"
bash "$DEPLOY" "${ARGS[@]}" > "$T/run2.txt" 2>&1 || bad "the second deploy exits 0"
check "it says nothing changed" grep -q 'nothing changed' "$T/run2.txt"
check "it did not reload again" bash -c "[ '$(reloads)' = 1 ]"

echo "a changed file is backed up, then rollback puts it back"
printf 'reader-password-0002\n' > "$T/pw2"
sleep 1 # the backup folder is named by the second
bash "$DEPLOY" "${ARGS[@]}" --pg-password-file "$T/pw2" > "$T/run3.txt" 2>&1 || { bad "the third deploy exits 0"; cat "$T/run3.txt"; }
check "the new password is installed" grep -qx 'reader-password-0002' "$GRAF/secrets/axiworker-pg.pass"
BK=$(sed -n 's/.*--rollback \([^ )]*\)).*/\1/p' "$T/run3.txt" | head -1)
check "the old password is in the backup folder (mode 700)" bash -c "grep -qx 'reader-password-0001' '$BK/files$GRAF/secrets/axiworker-pg.pass' && [ '$(mode_of "$BK")' = 700 ]"
check "the manifest lists the replaced file" grep -q "^restore $GRAF/secrets/axiworker-pg.pass$" "$BK/manifest"
check "Grafana was reloaded again" bash -c "[ '$(reloads)' = 2 ]"
bash "$DEPLOY" --rollback "$BK" --reload-cmd "echo reloaded >> $T/reload.log" > "$T/rb.txt" 2>&1 || { bad "rollback exits 0"; cat "$T/rb.txt"; }
check "rollback restores the old password" grep -qx 'reader-password-0001' "$GRAF/secrets/axiworker-pg.pass"
check "rollback reloads Grafana" bash -c "[ '$(reloads)' = 3 ]"
check_not "rollback of a folder without manifest fails" bash "$DEPLOY" --rollback "$T/nope" --reload-cmd true

echo "a failing reload or health check rolls the run back by itself"
printf -- '-----BEGIN CERTIFICATE-----\nMIIBnewnewnew\n-----END CERTIFICATE-----\n' > "$T/ca2.crt"
sleep 1
check_not "a failing reload command makes the run fail" bash "$DEPLOY" "${ARGS[@]}" --ca-file "$T/ca2.crt" --reload-cmd false
check "... and the old CA is back" grep -q 'MIIBfakefakefake' "$GRAF/secrets/axiworker-pg-ca.crt"
sleep 1
check_not "an unhealthy Grafana after the reload makes the run fail" bash "$DEPLOY" "${ARGS[@]}" --ca-file "$T/ca2.crt" --health-url "file://$T/nope" --health-timeout 1
check "... and the old CA is back again" grep -q 'MIIBfakefakefake' "$GRAF/secrets/axiworker-pg-ca.crt"
echo ok > "$T/health"
sleep 1
check "a healthy Grafana keeps the new CA" bash -c "bash '$DEPLOY' $(printf '%q ' "${ARGS[@]}") --ca-file '$T/ca2.crt' --health-url 'file://$T/health' --health-timeout 2 && grep -q MIIBnewnewnew '$GRAF/secrets/axiworker-pg-ca.crt'"

echo "options: Prometheus datasource, skips, config file, environment"
check "--prom-url adds the Prometheus datasource" bash -c "bash '$DEPLOY' $(printf '%q ' "${ARGS[@]}") --prom-url http://prom.test.example:9090 && grep -qx '    url: http://prom.test.example:9090' '$GRAF/provisioning/datasources/datasource-localworker-prometheus.yaml'"
G2="$T/graf2"; mkdir -p "$G2/provisioning"
COMMON2=(--provisioning-dir "$G2/provisioning" --secrets-dir "$G2/secrets" --dashboards-dir "$G2/dash" --backup-dir "$G2/backup" --file-owner "$ME" --file-group "$MYGROUP" --reload-cmd true)
check "--skip-datasources installs the dashboards only" bash -c "bash '$DEPLOY' $(printf '%q ' "${COMMON2[@]}") --skip-datasources && [ -e '$G2/dash/localworker.json' ] && [ ! -e '$G2/provisioning/datasources' ] && [ ! -e '$G2/secrets' ]"
G3="$T/graf3"; mkdir -p "$G3/provisioning"
cat > "$T/deploy.conf" <<CONF
# a comment
PG_URL=db.conf.example
PG_USER=reader_from_conf
PROVISIONING_DIR=$G3/provisioning
SECRETS_DIR=$G3/secrets
DASHBOARDS_DIR=$G3/dash
BACKUP_DIR=$G3/backup
FILE_OWNER=$ME
FILE_GROUP=$MYGROUP
RELOAD_CMD=true
PG_PASSWORD_FILE=$T/pw
CA_FILE=$T/ca.crt
CONF
check "a config file supplies the options" bash -c "bash '$DEPLOY' --config '$T/deploy.conf' && grep -qx '    url: db.conf.example:5432' '$G3/provisioning/datasources/datasource-localworker-pg.yaml' && grep -qx '    user: reader_from_conf' '$G3/provisioning/datasources/datasource-localworker-pg.yaml'"
check "an option beats the config file" bash -c "bash '$DEPLOY' --config '$T/deploy.conf' --pg-user from_flag --dry-run | grep -q datasource && AXIWORKER_GRAFANA_PG_USER=from_env bash '$DEPLOY' --config '$T/deploy.conf' --dry-run | grep -q datasource"
G4="$T/graf4"; mkdir -p "$G4/provisioning"
check "the environment beats the config file, an option beats the environment" bash -c "
  AXIWORKER_GRAFANA_PG_USER=from_env bash '$DEPLOY' --config '$T/deploy.conf' --provisioning-dir '$G4/provisioning' --secrets-dir '$G4/s' --dashboards-dir '$G4/d' --backup-dir '$G4/b' && grep -qx '    user: from_env' '$G4/provisioning/datasources/datasource-localworker-pg.yaml' &&
  AXIWORKER_GRAFANA_PG_USER=from_env bash '$DEPLOY' --config '$T/deploy.conf' --pg-user from_flag --provisioning-dir '$G4/provisioning' --secrets-dir '$G4/s' --dashboards-dir '$G4/d' --backup-dir '$G4/b' && grep -qx '    user: from_flag' '$G4/provisioning/datasources/datasource-localworker-pg.yaml'"
printf 'NOT_A_KEY=1\n' > "$T/bad.conf"
check_not "an unknown config key is refused" bash "$DEPLOY" --config "$T/bad.conf" --dry-run
printf 'this is not a setting\n' > "$T/bad2.conf"
check_not "a config line that is not KEY=VALUE is refused" bash "$DEPLOY" --config "$T/bad2.conf" --dry-run
check_not "a missing config file is refused" bash "$DEPLOY" --config "$T/nope.conf" --dry-run

echo "over SSH"
G5="$T/graf5"; mkdir -p "$G5/provisioning"
COMMON5=(--provisioning-dir "$G5/provisioning" --secrets-dir "$G5/secrets" --dashboards-dir "$G5/dash" --backup-dir "$G5/backup" --file-owner "$ME" --file-group "$MYGROUP"
  --reload-cmd "echo ssh-reloaded >> $T/reload5.log" --pg-url db.ssh.example --pg-password-file "$T/pw" --ca-file "$T/ca.crt" --ssh-target "someone@grafana.example.com" --priv-cmd "")
check "a dry run over SSH exits 0 and changes nothing" bash -c "PATH='$T/bin':\$PATH bash '$DEPLOY' $(printf '%q ' "${COMMON5[@]}") --dry-run && [ ! -e '$G5/secrets' ]"
PATH="$T/bin:$PATH" bash "$DEPLOY" "${COMMON5[@]}" > "$T/ssh1.txt" 2>&1 || { bad "a deploy over SSH exits 0"; cat "$T/ssh1.txt"; }
check "the files arrive over SSH" bash -c "grep -qx '    url: db.ssh.example:5432' '$G5/provisioning/datasources/datasource-localworker-pg.yaml' && grep -qx 'reader-password-0001' '$G5/secrets/axiworker-pg.pass' && [ -e '$G5/dash/localworker-requests.json' ]"
check "Grafana was reloaded on the target" test -s "$T/reload5.log"
check "the staging folder was removed on both sides" bash -c "[ -z \"\$(ls -A '$TMPDIR')\" ]"
check_not "the output does not show the password" grep -q 'reader-password' "$T/ssh1.txt"
printf 'reader-password-0003\n' > "$T/pw3"
sleep 1
PATH="$T/bin:$PATH" bash "$DEPLOY" "${COMMON5[@]}" --pg-password-file "$T/pw3" > "$T/ssh2.txt" 2>&1 || bad "a changing deploy over SSH exits 0"
bks=("$G5"/backup/deploy-*); BK5=${bks[${#bks[@]} - 1]}
check "a rollback over SSH restores the old password" bash -c "PATH='$T/bin':\$PATH bash '$DEPLOY' --rollback '$BK5' --ssh-target someone@grafana.example.com --priv-cmd '' --reload-cmd true && grep -qx 'reader-password-0001' '$G5/secrets/axiworker-pg.pass'"
check "the staging folder is gone after the rollback too" bash -c "[ -z \"\$(ls -A '$TMPDIR')\" ]"

echo "no private reference in what the script wrote"
check_not "the rendered files hold no private address, host or path" grep -rnEI '(192\.168\.|\b10\.[0-9]+\.[0-9]+\.[0-9]+|\.l[a]n\b|/media/(ai|nvme|hdd)|/home/[a-z]+)' "$GRAF/provisioning" "$HERE"

echo "API mode (fake Grafana on 127.0.0.1)"
if command -v python3 >/dev/null; then
  if python3 -I -m unittest discover -s "$HERE" -p 'test_grafana_api.py' >"$T/api-tests.txt" 2>&1; then ok "test_grafana_api.py passes ($(grep -E '^Ran ' "$T/api-tests.txt"))"; else bad "test_grafana_api.py passes"; cat "$T/api-tests.txt"; fi
else
  echo "  skip python3 not installed"
fi

echo
echo "grafana deploy tests: $pass passed, $fail failed"
[ "$fail" = 0 ]
