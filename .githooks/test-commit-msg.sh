#!/usr/bin/env bash
# Tests of .githooks/commit-msg: format, banned words, length, merge and revert commits.
set -euo pipefail
HOOK="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/commit-msg"
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP:?}"' EXIT
pass=0
fail=0

# check <expected exit code> <name> <message>
check() {
  local want="$1" name="$2" msg="$3" got=0
  printf '%s\n' "$msg" > "$TMP/msg"
  "$HOOK" "$TMP/msg" > "$TMP/out" 2>&1 || got=$?
  if [ "$got" -eq "$want" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL: $name (exit $got, wanted $want)"
    sed 's/^/    /' "$TMP/out"
  fi
}

check 0 "type, scope and subject" "feat(dispatcher): add the request log"
check 0 "scope is optional" "docs: describe the audit log"
check 0 "robot prefix is not refused" "🤖 chore(ci): pin the actions"
check 0 "merge commit" "Merge pull request #12 from Axiumine/docs/x"
check 0 "revert commit" 'Revert "feat: x"'
check 1 "unknown type" "update: something"
check 1 "no type" "just a sentence"
check 1 "missing subject" "feat:"
check 1 "banned word: trailer" $'feat: x\n\nCo-Authored-By: Someone <a@example.com>'
check 1 "banned word: tool name" "docs: written with Claude"
check 0 "model names are allowed" "docs: compare Sonnet and Opus speed"
check 1 "banned word: vendor" "docs: anthropic notes"
check 1 "banned word applies to merge commits" "Merge branch 'claude-work'"
check 0 "150 characters exactly" "docs: $(printf 'a%.0s' $(seq 1 144))"
check 1 "151 characters" "docs: $(printf 'a%.0s' $(seq 1 145))"
check 0 "comment lines do not count" $'docs: short\n# '"$(printf 'x%.0s' $(seq 1 300))"
check 1 "body counts" $'docs: short\n\n'"$(printf 'y%.0s' $(seq 1 200))"

echo "commit-msg hook tests: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
