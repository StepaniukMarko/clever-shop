#!/usr/bin/env bash
# Starts the LOCAL PostgreSQL 16 cluster, runs the given command, then stops it.
# Local sandbox only. Never points at Railway or any remote host (listens on localhost).
set -euo pipefail
pg_ctlcluster 16 main start 2>/dev/null || true
for i in $(seq 1 30); do pg_isready -q -h 127.0.0.1 && break; sleep 1; done
trap 'pg_ctlcluster 16 main stop 2>/dev/null || true' EXIT
"$@"
