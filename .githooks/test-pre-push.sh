#!/usr/bin/env bash
# Tests of .githooks/pre-push: a clean push passes, a private reference in a file or in a commit message blocks,
# a deletion pushes nothing. Runs in a throwaway repository, no network.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP:?}"' EXIT
pass=0
fail=0
ZERO=0000000000000000000000000000000000000000

# A private host name is built from parts, so that this file holds none.
PRIVATE_HOST="db1.example.$(printf 'l%s' an)"

git init -q -b main "$TMP/repo"
cd "$TMP/repo"
git config user.email test@example.com
git config user.name test
git config commit.gpgsign false
mkdir scripts .githooks
cp "$SRC/scripts/check_private_refs.py" scripts/
cp "$SRC/.githooks/pre-push" .githooks/
echo "hello" > file.txt
git add -A
git commit -q -m "docs: first"
base="$(git rev-parse HEAD)"

# check <expected exit code> <name> <stdin line for the hook>
check() {
  local want="$1" name="$2" line="$3" got=0
  printf '%s\n' "$line" | bash .githooks/pre-push origin https://example.com/x.git > "$TMP/out" 2>&1 || got=$?
  if [ "$got" -eq "$want" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL: $name (exit $got, wanted $want)"
    sed 's/^/    /' "$TMP/out"
  fi
}

check 0 "a clean new branch" "refs/heads/x $base refs/heads/x $ZERO"
check 0 "a deletion pushes nothing" "refs/heads/x $ZERO refs/heads/x $base"

echo "see $PRIVATE_HOST" > leak.txt
git add leak.txt
git commit -q -m "docs: add a note"
tip="$(git rev-parse HEAD)"
check 1 "a private host name in a tracked file" "refs/heads/x $tip refs/heads/x $base"

git rm -q leak.txt
git commit -q -m "docs: drop the note"
clean_tip="$(git rev-parse HEAD)"
check 0 "a new branch with no origin/main checks the tree and the newest message" "refs/heads/x $clean_tip refs/heads/x $ZERO"
check 0 "the range after the leaking commit is clean" "refs/heads/x $clean_tip refs/heads/x $tip"

git commit -q --allow-empty -m "docs: see $PRIVATE_HOST"
msg_tip="$(git rev-parse HEAD)"
check 1 "a private host name in a commit message" "refs/heads/x $msg_tip refs/heads/x $clean_tip"

echo "pre-push hook tests: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
