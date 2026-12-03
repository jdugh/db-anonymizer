#!/usr/bin/env bash
# Full demo: fictitious source -> anonymized destination, end to end (Linux / Git Bash).
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1            # Git Bash on Windows: keep /data/... paths untouched
C=(docker compose -f docker-compose.demo.yml)
run() { "${C[@]}" run --rm -T anonymizer "$@"; }

docker build --target runtime -t db-anonymizer:0.1.0 .
"${C[@]}" up -d --wait demo-source demo-destination workspace-db
export DEMO_DEST_SERVER_UUID="$("${C[@]}" exec -T demo-destination sh -c \
  'MYSQL_PWD="$(cat /run/secrets/demo_root_password)" mysql -uroot -N -e "SELECT @@server_uuid"' | tr -d '\r')"
TOKEN="crm_preprod@${DEMO_DEST_SERVER_UUID:0:8}"
echo "destination server_uuid: $DEMO_DEST_SERVER_UUID  (confirmation token: $TOKEN)"

run build-ban-index --source-dir /data/demo-ban
run inspect
run dry-run
run export
run mark-destination --confirm "$TOKEN"
run check --destination
run sync --confirm "$TOKEN"
run validate
run reports
echo "Demo finished. Stop it with: docker compose -f docker-compose.demo.yml down -v"
