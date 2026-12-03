#!/usr/bin/env bash
# Create the secret files used by docker-compose.yml (./secrets/*.txt), without overwriting.
# Workspace secrets get random values; source/destination secrets must be filled by you.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p secrets
umask 077
for name in workspace_root_password workspace_db_password; do
  if [ ! -s "secrets/$name.txt" ]; then
    head -c 32 /dev/urandom | base64 | tr -d '/+=\n' | head -c 32 > "secrets/$name.txt"
    echo "created secrets/$name.txt (random)"
  fi
done
for name in source_db_password destination_db_password; do
  if [ ! -e "secrets/$name.txt" ]; then
    : > "secrets/$name.txt"
    echo "created EMPTY secrets/$name.txt: write the password (no trailing newline)"
  fi
done
# The container runs as UID 10001: on Linux, make the files readable by it.
if [ "$(uname -s)" = "Linux" ]; then chmod 0644 secrets/*.txt; fi
