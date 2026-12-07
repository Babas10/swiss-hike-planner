#!/bin/bash
# Create the database on first start, then run Postgres in the foreground.
set -euo pipefail

: "${POSTGRES_USER:=hike}" "${POSTGRES_DB:=hike}"
: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"

# OpenShift runs the container as a random user id that has no passwd entry,
# which initdb refuses. /etc/passwd is group-writable for this.
if ! whoami >/dev/null 2>&1; then
  echo "postgres:x:$(id -u):0:PostgreSQL:/var/lib/pgsql:/bin/bash" >> /etc/passwd
fi

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  mkdir -p "$PGDATA" && chmod 700 "$PGDATA"
  pwfile=$(mktemp)
  printf '%s' "$POSTGRES_PASSWORD" > "$pwfile"
  initdb -D "$PGDATA" -U "$POSTGRES_USER" --pwfile="$pwfile" -E UTF8 --locale=C.UTF-8 \
    --auth-local=trust --auth-host=scram-sha-256
  rm -f "$pwfile"
  echo "host all all all scram-sha-256" >> "$PGDATA/pg_hba.conf"

  pg_ctl -D "$PGDATA" -o "-c listen_addresses=''" -w start
  psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE \"$POSTGRES_DB\""
  for f in /docker-entrypoint-initdb.d/*.sql; do
    [ -e "$f" ] && psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f "$f"
  done
  pg_ctl -D "$PGDATA" -m fast -w stop
fi

exec postgres -D "$PGDATA" -c listen_addresses='*' -c logging_collector=off "$@"
