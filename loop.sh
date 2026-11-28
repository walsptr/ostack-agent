#!/usr/bin/env bash
# Runs the multi-agent loop headless: one Claude Code session per iteration,
# until docs/PROGRESS.md says DONE or BLOCKED.
# Run ONLY inside an isolated dev VM/container without production credentials.
set -uo pipefail
cd "$(dirname "$0")"

MAX_ITER="${MAX_ITER:-60}"
LIMIT_SLEEP="${LIMIT_SLEEP:-1800}"   # wait when the subscription usage limit is hit
mkdir -p logs

for i in $(seq 1 "$MAX_ITER"); do
  if grep -q '^STATUS: DONE' docs/PROGRESS.md; then
    echo "[loop] DONE after $((i - 1)) iterations"; exit 0
  fi
  if grep -q '^STATUS: BLOCKED' docs/PROGRESS.md; then
    echo "[loop] BLOCKED — see docs/DECISIONS.md"; exit 2
  fi

  log="logs/iter-$(printf '%03d' "$i").log"
  echo "[loop] iteration $i -> $log"
  claude -p "$(cat prompts/iteration.md)" \
    --dangerously-skip-permissions \
    --output-format text >"$log" 2>&1
  rc=$?

  if [ "$rc" -ne 0 ]; then
    if grep -qiE 'usage limit|rate limit|limit reached' "$log"; then
      echo "[loop] usage limit hit, sleeping ${LIMIT_SLEEP}s"; sleep "$LIMIT_SLEEP"
    else
      echo "[loop] iteration failed (rc=$rc), retrying in 60s"; sleep 60
    fi
  fi
done

echo "[loop] reached MAX_ITER=$MAX_ITER"; exit 1
