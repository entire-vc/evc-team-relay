#!/usr/bin/env bash
# Focused auth integration checks against a disposable local PostgreSQL only.
# Run through fleet-check-slot.py; no production configuration is read.
set -euo pipefail
: "${FLEET_CHECK_SLOT_LABEL:?Run this script through fleet-check-slot.py}"
cd "$(dirname "$0")/../apps/control-plane"
test_container="tr-oauth-link-test-$$"
trap 'docker rm -f "$test_container" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$test_container" --label "$FLEET_CHECK_SLOT_LABEL" \
  -e POSTGRES_USER=oauth_test -e POSTGRES_PASSWORD=disposable_test \
  -e POSTGRES_DB=oauth_test -p 127.0.0.1::5432 postgres:16-alpine >/dev/null
for attempt in {1..30}; do
  if docker exec "$test_container" pg_isready -U oauth_test -d oauth_test >/dev/null; then
    break
  fi
  if [[ "$attempt" == 30 ]]; then
    echo "Disposable PostgreSQL did not become ready" >&2
    exit 1
  fi
  sleep 1
done
test_port="$(docker port "$test_container" 5432/tcp)"
test_port="${test_port##*:}"
export DATABASE_URL="postgresql+psycopg://oauth_test:disposable_test@127.0.0.1:$test_port/oauth_test"
export FAULT_TEST_DATABASE_URL="$DATABASE_URL"
export JWT_SECRET=disposable-oauth-link-test
uv run --extra test --extra dev alembic upgrade head
uv run --extra test --extra dev alembic check
uv run --extra test --extra dev pytest tests/test_oauth_link_pg.py -q --tb=short \
  --show-capture=no --disable-warnings
