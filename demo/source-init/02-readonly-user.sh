#!/bin/bash
# Read-only account for the anonymizer on the DEMO source (SELECT + SHOW VIEW only).
# Works whether the official MySQL entrypoint sources this file (docker_process_sql available)
# or executes it (Windows bind mounts look executable): root credentials never go in argv.
run_sql() {
  if declare -F docker_process_sql >/dev/null; then
    docker_process_sql --database=mysql
  else
    MYSQL_PWD="${MYSQL_ROOT_PASSWORD}" mysql --protocol=socket -uroot mysql
  fi
}
PASS="$(cat /run/secrets/source_db_password)"
run_sql <<SQL
CREATE USER IF NOT EXISTS 'anon_reader'@'%' IDENTIFIED BY '${PASS}';
GRANT SELECT, SHOW VIEW ON crm.* TO 'anon_reader'@'%';
FLUSH PRIVILEGES;
SQL
