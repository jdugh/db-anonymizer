#!/bin/sh
# Runs the anonymizer on a CRON schedule with Supercronic (no Docker socket needed).
# The schedule comes from DBA_SCHEDULE; the config must also set sync.schedule_enabled: true.
set -eu
ulimit -c 0
umask 077
if [ -z "${DBA_SCHEDULE:-}" ]; then
  echo "DBA_SCHEDULE is empty: scheduler disabled" >&2
  exit 1
fi
CRONTAB="${TMPDIR:-/tmp}/crontab"
printf '%s db-anonymizer --log-format json sync --scheduled\n' "$DBA_SCHEDULE" > "$CRONTAB"
exec supercronic -passthrough-logs "$CRONTAB"
