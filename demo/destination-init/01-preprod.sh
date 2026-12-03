#!/bin/bash
# DEMO destination: a pre-existing "preprod" database with its own (fictitious) content and a
# writer account limited to that database.
# Works whether the official MySQL entrypoint sources this file (docker_process_sql available)
# or executes it (Windows bind mounts look executable): root credentials never go in argv.
run_sql() {
  if declare -F docker_process_sql >/dev/null; then
    docker_process_sql --database=mysql
  else
    MYSQL_PWD="${MYSQL_ROOT_PASSWORD}" mysql --protocol=socket -uroot mysql
  fi
}
PASS="$(cat /run/secrets/destination_db_password)"
run_sql <<SQL
CREATE USER IF NOT EXISTS 'anon_writer'@'%' IDENTIFIED BY '${PASS}';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, ALTER, INDEX, REFERENCES, CREATE VIEW,
      SHOW VIEW, LOCK TABLES ON crm_preprod.* TO 'anon_writer'@'%';
FLUSH PRIVILEGES;
CREATE TABLE crm_preprod.old_preprod_data (id INT PRIMARY KEY, label VARCHAR(50));
INSERT INTO crm_preprod.old_preprod_data VALUES (1, 'previous preprod content');
SQL
