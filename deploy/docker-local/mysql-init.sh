# Sourced by the official MySQL entry point on an empty volume.
case "$PILOT_DB_PASSWORD" in ""|*[!0-9a-f]*) mysql_error 'Invalid generated Pilot MySQL password' ;; esac
case "$PILOT_DB_SCOPE" in
  control) pilot_database=pilot_test_docker_control ;;
  shenglang) pilot_database=pilot_test_docker_shenglang ;;
  xinan) pilot_database=pilot_test_docker_xinan ;;
  tests) pilot_database= ;;
  *) mysql_error 'Unknown Pilot MySQL scope' ;;
esac

if [ -n "$pilot_database" ]; then
  docker_process_sql <<SQL
CREATE USER 'pilot_dev'@'%' IDENTIFIED BY '$PILOT_DB_PASSWORD';
GRANT ALL PRIVILEGES ON \`$pilot_database\`.* TO 'pilot_dev'@'%';
SQL
  case "$PILOT_DB_SCOPE" in
    shenglang|xinan)
      docker_process_sql <<'SQL'
GRANT SELECT ON performance_schema.threads TO 'pilot_dev'@'%';
GRANT SELECT ON performance_schema.events_transactions_current TO 'pilot_dev'@'%';
SQL
      ;;
  esac
else
  docker_process_sql <<SQL
CREATE USER 'pilot_test_docker'@'%' IDENTIFIED BY '$PILOT_DB_PASSWORD';
CREATE DATABASE pilot_test_stores_a_20261104 CHARACTER SET utf8mb4;
CREATE DATABASE pilot_test_stores_b_20261104 CHARACTER SET utf8mb4;
CREATE DATABASE pilot_test_docker_regression_control CHARACTER SET utf8mb4;
GRANT ALL PRIVILEGES ON \`pilot_test_docker_release\`.* TO 'pilot_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_pilot_test_docker_release\`.* TO 'pilot_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_pilot_test_docker_release_store_a\`.* TO 'pilot_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_pilot_test_docker_release_store_b\`.* TO 'pilot_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_pilot_test_docker_release_store_new\`.* TO 'pilot_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_pilot_test_docker_release%\`.* TO 'pilot_test_docker'@'%';
GRANT PROCESS ON *.* TO 'pilot_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_pilot_test_stores_a_20261104\`.* TO 'pilot_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_pilot_test_stores_b_20261104\`.* TO 'pilot_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_pilot_test_docker_regression_control\`.* TO 'pilot_test_docker'@'%';
GRANT SELECT ON performance_schema.data_lock_waits TO 'pilot_test_docker'@'%';
GRANT SELECT ON performance_schema.data_locks TO 'pilot_test_docker'@'%';
GRANT SELECT ON performance_schema.threads TO 'pilot_test_docker'@'%';
GRANT SELECT ON performance_schema.events_transactions_current TO 'pilot_test_docker'@'%';
SQL
fi
