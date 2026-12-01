#!/usr/bin/env bash
# After resolving an upstream merge, fail if fork wiring was dropped or removed code came back.
# Usage: deploy/omnigent-ec2/sync-drop-sweep.sh <pre-merge-ref> [upstream-ref (default upstream/main)]
set -uo pipefail

base=${1:?usage: sync-drop-sweep.sh <pre-merge-ref> [upstream-ref]}
upstream=${2:-upstream/main}
cd "$(git rev-parse --show-toplevel)" || exit 2
symbols=deploy/omnigent-ec2/sync-drop-symbols.txt
[[ -r $symbols ]] || { echo "cannot read $symbols"; exit 2; }
git rev-parse --verify --quiet "$base^{commit}" >/dev/null || { echo "unknown ref: $base"; exit 2; }
has_upstream=1
git rev-parse --verify --quiet "$upstream^{commit}" >/dev/null || has_upstream=0
fail=0

count_at() { git show "$1:$3" 2>/dev/null | grep -cF -- "$2"; true; }
count_in_tree() { git grep -cF -- "$1" -- "$2" 2>/dev/null | awk -F: '{s += $NF} END {print s + 0}'; }

echo "== fork symbols (must not drop vs $base) and zombies (must stay absent) =="
while IFS= read -r line; do
  [[ -z "$line" || "$line" == \#* ]] && continue
  sym=${line%|*}; file=${line##*|}  # split on the last '|': symbols may contain one
  after=$(count_in_tree "${sym#!}" "$file"); after=${after:-0}
  if [[ $sym == !* ]]; then
    (( after > 0 )) && { printf 'ZOMBIE    %-46s %s (%s)\n' "${sym#!}" "$file" "$after"; fail=1; }
    continue
  fi
  before=$(count_at "$base" "$sym" "$file"); before=${before:-0}
  if (( before == 0 )); then
    printf 'NO-BASE   %-46s %s (absent at %s; fix the symbol list)\n' "$sym" "$file" "$base"; fail=1
  elif (( after < before )); then
    printf 'DROPPED   %-46s %-50s %s -> %s\n' "$sym" "$file" "$before" "$after"; fail=1
  fi
  if (( has_upstream && before > 0 )); then
    up=$(count_at "$upstream" "$sym" "$file"); up=${up:-0}
    (( up >= before )) && { printf 'BLIND     %-46s %s (upstream has it %sx; use a fork-only token)\n' "$sym" "$file" "$up"; fail=1; }
  fi
done < "$symbols"
(( has_upstream )) || echo "note: $upstream not found; skipped the blind-symbol check"

echo "== fork-only trees (files present at $base must still exist) =="
for tree in omnigent/airbrx tests/airbrx deploy/omnigent-ec2; do
  while read -r f; do
    [[ -e "$f" ]] || { echo "MISSING   $f"; fail=1; }
  done < <(git ls-tree -r --name-only "$base" -- "$tree")
done

echo "== alembic (exactly one head) =="
if [[ -x .venv/bin/python ]]; then alembic=(.venv/bin/python -m alembic)
elif command -v uv >/dev/null; then alembic=(uv run --quiet alembic)
else alembic=(); fi
if (( ${#alembic[@]} )); then
  heads=$("${alembic[@]}" -c omnigent/db/alembic.ini heads 2>&1)
  n=$(grep -c '(head)' <<<"$heads")
  (( n == 1 )) || { echo "HEADS     expected 1, got $n:"; echo "$heads"; fail=1; }
else
  echo "HEADS     no .venv or uv to run alembic"; fail=1
fi

echo "== leftover conflict markers =="
if git grep -nE '^(<<<<<<<|>>>>>>>) ' >/dev/null; then git grep -nE '^(<<<<<<<|>>>>>>>) ' | head; fail=1; fi

if (( fail )); then echo "SWEEP FAILED"; else echo "SWEEP CLEAN"; fi
exit "$fail"
