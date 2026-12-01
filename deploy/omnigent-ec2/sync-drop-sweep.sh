#!/usr/bin/env bash
# Catch fork wiring an upstream merge silently dropped, and removed code it revived.
#
# Usage (repo root, after resolving the merge, before committing or pushing):
#   deploy/omnigent-ec2/sync-drop-sweep.sh <pre-merge-ref>     # e.g. origin/main
# Exits non-zero when anything was dropped or resurrected.
set -uo pipefail

base=${1:?usage: sync-drop-sweep.sh <pre-merge-ref>}
here=$(cd "$(dirname "$0")" && pwd)
symbols="$here/sync-drop-symbols.txt"
fail=0

count_at_ref() { git show "$base:$2" 2>/dev/null | grep -cF -- "$1" || true; }
count_in_tree() { grep -cF -- "$1" "$2" 2>/dev/null || true; }

echo "== fork symbols (counts must not drop vs $base) =="
while IFS='|' read -r sym file; do
  [[ -z "$sym" || "$sym" == \#* ]] && continue
  before=$(count_at_ref "$sym" "$file"); after=$(count_in_tree "$sym" "$file")
  before=${before:-0}; after=${after:-0}
  if (( after < before )); then
    printf 'DROPPED   %-46s %-50s %s -> %s\n' "$sym" "$file" "$before" "$after"; fail=1
  fi
done < "$symbols"

echo "== fork-only trees (files present at $base must still exist) =="
for tree in omnigent/airbrx tests/airbrx deploy/omnigent-ec2; do
  while read -r f; do
    [[ -e "$f" ]] || { echo "MISSING   $f"; fail=1; }
  done < <(git ls-tree -r --name-only "$base" -- "$tree")
done

echo "== zombies (removed from the fork; must stay gone) =="
for z in HostServiceConfig 'def install_service' 'def uninstall_service' '@host.command("install")'; do
  if grep -rqF -- "$z" omnigent/; then
    echo "ZOMBIE    $z"; grep -rnF -- "$z" omnigent/ | head -3; fail=1
  fi
done

echo "== leftover conflict markers =="
if git grep -nE '^(<<<<<<<|>>>>>>>) ' -- ':!*.md' ':!tests/inner/test_os_env_runtime_imports.py' >/dev/null; then
  git grep -nE '^(<<<<<<<|>>>>>>>) ' -- ':!*.md' ':!tests/inner/test_os_env_runtime_imports.py' | head; fail=1
fi

if (( fail )); then echo "SWEEP FAILED"; else echo "SWEEP CLEAN"; fi
exit "$fail"
