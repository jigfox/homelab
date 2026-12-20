#!/bin/sh
# Applies the schema idempotently. 02-ltss.sql only once LTSS has created its
# table (Home Assistant connects after its first start with the ltss: config).
set -eu
until pg_isready -q; do
  echo "waiting for energy-db-rw"
  sleep 5
done
psql -X -v ON_ERROR_STOP=1 -f /schema/01-base.sql
if [ "$(psql -X -Atc "SELECT to_regclass('public.ltss') IS NOT NULL")" = t ]; then
  psql -X -v ON_ERROR_STOP=1 -f /schema/02-ltss.sql
else
  echo "table ltss does not exist yet (LTSS has not connected), skipping 02-ltss.sql"
fi
psql -X -v ON_ERROR_STOP=1 -f /schema/03-grants.sql
