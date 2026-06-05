#!/usr/bin/env bash
# Run the Indeed vision applier. Single-instance (flock), venv-activated, unbuffered.
# 24/7 loop lives inside vl_applier.py; systemd (Restart=always) handles crash restarts.
# Manual 24/7 without systemd:  nohup ./run.sh >/dev/null 2>&1 &
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p data

exec 9>data/.lock
if ! flock -n 9; then
  echo "[run.sh] another instance is already running; exiting"
  exit 0
fi

source .venv/bin/activate
exec python -u vl_applier.py "$@"
