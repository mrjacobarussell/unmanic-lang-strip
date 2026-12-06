#!/bin/bash
# Unmanic's own ScheduledTasksManager thread has a real upstream bug that
# periodically exits the whole container cleanly (code 0), independent of
# anything this tool does. The script's own CSV-based already-done
# tracking makes every resume safe/idempotent, so just keep retrying.
cd "$(dirname "$0")"
MAX_RETRIES=5000
i=0
while [ $i -lt $MAX_RETRIES ]; do
  i=$((i+1))
  echo "=== attempt $i ==="
  python3 unmanic_lang_strip.py "$@"
  RC=$?
  if [ $RC -eq 0 ]; then
    echo "=== DRIVER EXITED CLEAN (0) - batch fully done ==="
    exit 0
  fi
  echo "=== driver exited $RC, waiting for unmanic to recover, retrying ==="
  sleep 20
done
echo "=== HIT MAX RETRIES ($MAX_RETRIES) ==="
exit 1
