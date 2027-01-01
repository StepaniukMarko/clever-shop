#!/usr/bin/env bash
# Idempotently creates the local dev role and the two databases (clever_dev, clever_test).
# Usage: DEV_DB_PASSWORD=... dev/setup_local_db.sh   (needs to run as root / a user that can `su postgres`)
set -euo pipefail
: "${DEV_DB_PASSWORD:?set DEV_DB_PASSWORD (local dev only)}"
su postgres -c "psql -q -v ON_ERROR_STOP=1 -v pw='${DEV_DB_PASSWORD}'" <<'SQL'
SELECT format('CREATE ROLE clever_dev LOGIN CREATEDB PASSWORD %L', :'pw') WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='clever_dev') \gexec
SELECT format('ALTER ROLE clever_dev CREATEDB PASSWORD %L', :'pw') \gexec
SELECT 'CREATE DATABASE clever_dev OWNER clever_dev' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname='clever_dev') \gexec
SELECT 'CREATE DATABASE clever_test OWNER clever_dev' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname='clever_test') \gexec
SQL
echo "local databases ready: clever_dev, clever_test (owner clever_dev, host 127.0.0.1)"
