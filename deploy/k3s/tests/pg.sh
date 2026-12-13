#!/bin/sh
# Disposable single container, no ports, no cluster. Verify the actual PG18 entrypoint.
set -eu
export POSTGRES_PASSWORD=$(head -c32 /dev/urandom | sha256sum | cut -d' ' -f1)
export DATABASE_PASSWORD=$(head -c32 /dev/urandom | sha256sum | cut -d' ' -f1)
docker-entrypoint.sh postgres -c max_connections=100 -c shared_buffers=128MB -c work_mem=2MB >/tmp/start.log 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true' EXIT
for i in $(seq 1 30); do
  pg_isready -h 127.0.0.1 -U postgres -d p2a >/dev/null && break
  sleep 1
done
export PGPASSWORD=$DATABASE_PASSWORD
psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U p2a_app -d p2a -c 'CREATE TABLE users(id int primary key, balance numeric); INSERT INTO users VALUES(1,999.988);' >/dev/null
psql -X -v ON_ERROR_STOP=1 -U postgres -d p2a -c 'CREATE TABLE padding AS SELECT md5(i::text) FROM generate_series(1,90000) AS i' >/dev/null
pg_dump -U postgres -Fc -d p2a -f /tmp/p2a.dump
test "$(wc -c </tmp/p2a.dump)" -gt 1048576
set -o pipefail
cat /tmp/p2a.dump | sh -ec 'pg_restore --list; cat >/dev/null' > /tmp/read-toc
grep -q 'TABLE DATA public users' /tmp/read-toc
if printf invalid | sh -ec 'pg_restore --list; cat >/dev/null' >/dev/null 2>&1; then exit 1; fi
pg_restore --list /tmp/p2a.dump | grep -q 'TABLE DATA public users'
psql -X -v ON_ERROR_STOP=1 -U postgres -c 'CREATE ROLE p2a_restore_test LOGIN' >/dev/null
test "$(psql -XAt -U postgres -c "SELECT has_database_privilege('p2a_restore_test','p2a','CONNECT')")" = f
createdb -U postgres -T template0 -O p2a_restore_test copy
pg_restore -U postgres --role=p2a_restore_test --no-owner --no-privileges --single-transaction --exit-on-error -d copy /tmp/p2a.dump
test "$(psql -XAt -U postgres -d copy -c 'SELECT balance FROM users')" = 999.988
psql -XAt -U postgres -c 'SHOW server_version; SHOW data_directory; SHOW max_connections;'
