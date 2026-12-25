#!/usr/bin/env bash
set -e
cd /srv/issue-bot
BEFORE=$(git rev-parse HEAD)
git pull origin main
AFTER=$(git rev-parse HEAD)
if git diff --name-only "$BEFORE" "$AFTER" | grep -q "^backend/"; then
  # Graceful stop first (Ctrl-C), so a running AI job is stopped cleanly and put back
  # in the queue. Then make sure no old server is left holding the port.
  if tmux has-session -t issue-bot 2>/dev/null; then
    tmux send-keys -t issue-bot C-c || true
    for _ in $(seq 1 20); do
      pgrep -f "uvicorn main:app" >/dev/null || break
      sleep 1
    done
    tmux kill-session -t issue-bot 2>/dev/null || true
  fi
  pkill -f "uvicorn main:app" 2>/dev/null || true
  sleep 1
  tmux new -d -s issue-bot 'cd /srv/issue-bot/backend && uvicorn main:app --host 0.0.0.0 --port 8085'
  echo "Backend changed — server restarted."
else
  echo "Only frontend changed — server left untouched."
fi
