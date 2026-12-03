#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export UDL_DOWNLOAD_PATH
UDL_DOWNLOAD_PATH=$(mktemp -d /tmp/udl-docker-test.XXXXXXXX)
chmod 0777 "$UDL_DOWNLOAD_PATH"
export UDL_UID=1000 UDL_GID=1000
export UDL_PORT="${UDL_TEST_PORT:-18787}" UDL_BIND=127.0.0.1
export UDL_STORAGE_ID=docker-fixture
export UDL_STORAGE_MARKER=.universaldl-storage
export UDL_ADMIN_PASSWORD=docker-fixture-admin-426739
export UDL_SESSION_SECRET=docker-fixture-signing-secret-16926318
export UDL_API_TOKEN=docker-fixture-api-token
export UDL_RESTRICTED_SUBNET=172.30.197.0/24 UDL_PROXY_IP=172.30.197.2
printf '%s\n' "$UDL_STORAGE_ID" > "$UDL_DOWNLOAD_PATH/$UDL_STORAGE_MARKER"
compose() { docker compose --project-name "udl-test-$$" -f docker-compose.yml -f tests/compose.fixture.yml "$@"; }
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then compose logs --no-color --tail=100 || true; fi
  compose down -v
  echo "Test files remain at $UDL_DOWNLOAD_PATH"
}
trap cleanup EXIT
compose config --quiet
compose build
compose up -d --wait --wait-timeout 150
python3 tests/docker_assert.py extract
compose restart worker web
compose up -d --wait --wait-timeout 150
python3 tests/docker_assert.py verify
mv "$UDL_DOWNLOAD_PATH/$UDL_STORAGE_MARKER" "$UDL_DOWNLOAD_PATH/disabled-marker"
python3 tests/docker_assert.py storage
