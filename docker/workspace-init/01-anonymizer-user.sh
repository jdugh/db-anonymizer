#!/bin/bash
# Creates the least-privileged account used by the anonymizer on the workspace server:
# it may only manage databases whose name starts with "anon_".
# Works whether the official MySQL entrypoint sources this file (docker_process_sql available)
# or executes it (Windows bind mounts look executable): root credentials never go in argv.
run_sql() {
  if declare -F docker_process_sql >/dev/null; then
    docker_process_sql --database=mysql
  else
    MYSQL_PWD="${MYSQL_ROOT_PASSWORD}" mysql --protocol=socket -uroot mysql
  fi
}
PASS="$(cat /run/secrets/workspace_db_password)"
run_sql <<SQL
CREATE USER IF NOT EXISTS 'anonymizer'@'%' IDENTIFIED BY '${PASS//\'/\'\'}';
GRANT ALL PRIVILEGES ON \`anon\_%\`.* TO 'anonymizer'@'%';
FLUSH PRIVILEGES;
SQL
