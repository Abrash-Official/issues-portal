#!/usr/bin/env bash
set -e
cd /srv/issue-bot
BEFORE=$(git rev-parse HEAD)
git pull origin main
AFTER=$(git rev-parse HEAD)
if git diff --name-only "$BEFORE" "$AFTER" | grep -q "^backend/"; then
  tmux kill-session -t issue-bot 2>/dev/null || true
  tmux new -d -s issue-bot 'cd /srv/issue-bot/backend && uvicorn main:app --host 0.0.0.0 --port 8085'
  echo "Backend changed — server restarted."
else
  echo "Only frontend changed — server left untouched."
fi
