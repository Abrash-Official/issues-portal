#!/usr/bin/env bash
set -e
cd /srv/issue-bot
git pull origin main
tmux kill-session -t issue-bot 2>/dev/null || true
tmux new -d -s issue-bot 'cd /srv/issue-bot/backend && uvicorn main:app --host 0.0.0.0 --port 8085'
echo "Backend updated and restarted."
