# Secrets (never committed)

One file per secret, without trailing newline, readable by UID 10001:

- `workspace_root_password.txt`, `workspace_db_password.txt`
- `source_db_password.txt` (read-only account on the source)
- `destination_db_password.txt` (writer limited to the destination database)

Generate random values with `scripts/init-secrets.sh` or `scripts/init-secrets.ps1`.
