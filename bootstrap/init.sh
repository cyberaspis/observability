#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
DASHBOARDS_FILE="${ROOT_DIR}/dashboards/saved_objects.ndjson"

# Load .env automatically if present
if [ -f "${ROOT_DIR}/.env" ]; then
  set -a
  . "${ROOT_DIR}/.env"
  set +a
fi

: "${OPENSEARCH_INITIAL_ADMIN_PASSWORD:?OPENSEARCH_INITIAL_ADMIN_PASSWORD is required (set it in .env or export it)}"

DASHBOARDS_PORT="${DASHBOARDS_PORT:-5601}"
DASHBOARDS_URL="http://localhost:${DASHBOARDS_PORT}"

echo "Importing ASR System Metrics Dashboard..."
echo

echo "Waiting for OpenSearch Dashboards to be ready at ${DASHBOARDS_URL} ..."
ready=0
for i in $(seq 1 60); do
  if curl -sS -u "admin:${OPENSEARCH_INITIAL_ADMIN_PASSWORD}" \
      "${DASHBOARDS_URL}/api/status" | grep -Eq 'available|"state"[[:space:]]*:[[:space:]]*"green"'; then
    echo "Dashboards is ready!"
    ready=1
    break
  fi
  echo "   Attempt ${i}/60..."
  sleep 2
done

if [ "${ready}" -ne 1 ]; then
  echo
  echo "ERROR: Dashboards did not become ready."
  echo "Check:"
  echo "  docker logs --tail 200 observability-dashboards"
  exit 1
fi

echo
echo "Importing saved objects..."
curl -sS -X POST \
  "${DASHBOARDS_URL}/api/saved_objects/_import?overwrite=true" \
  -u "admin:${OPENSEARCH_INITIAL_ADMIN_PASSWORD}" \
  -H "osd-xsrf: true" \
  -H "securitytenant: global" \
  --form file=@"${DASHBOARDS_FILE}"

echo
echo "Refreshing index pattern fields (logs-pattern, perf-pattern)..."

# Refresh index pattern field caches (best-effort; harmless if endpoint differs)
curl -sS -X POST \
  "${DASHBOARDS_URL}/api/index_patterns/index_pattern/logs-pattern/fields/refresh" \
  -u "admin:${OPENSEARCH_INITIAL_ADMIN_PASSWORD}" \
  -H "osd-xsrf: true" \
  -H "securitytenant: global" >/dev/null || true

curl -sS -X POST \
  "${DASHBOARDS_URL}/api/index_patterns/index_pattern/perf-pattern/fields/refresh" \
  -u "admin:${OPENSEARCH_INITIAL_ADMIN_PASSWORD}" \
  -H "osd-xsrf: true" \
  -H "securitytenant: global" >/dev/null || true

echo
echo "Dashboard import completed."
echo "Access the dashboard at:"
echo "  ${DASHBOARDS_URL}/app/dashboards#/view/asr-system-dashboard"