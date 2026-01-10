#!/bin/sh
set -eu

OS_URL="${OS_URL:-http://opensearch:9200}"

# Auth is required for security-enabled clusters
: "${OS_USER:?OS_USER is required}"
: "${OS_PASS:?OS_PASS is required}"

# If we mount CA in compose, we keep this default path
OS_CA_CERT="${OS_CA_CERT:-/work/root-ca.pem}"

# Build curl flags safely (no credential echo)
CURL_BASE_FLAGS="-fsS --connect-timeout 2 --max-time 5"
AUTH_FLAGS="-u ${OS_USER}:${OS_PASS}"

TLS_FLAGS=""
case "${OS_URL}" in
  https://*)
    if [ -f "${OS_CA_CERT}" ]; then
      TLS_FLAGS="--cacert ${OS_CA_CERT}"
    else
      echo "ERROR: OS_URL is HTTPS but CA cert not found at ${OS_CA_CERT}"
      echo "Mount the CA and/or set OS_CA_CERT to the correct path."
      exit 1
    fi
    ;;
  http://*)
    TLS_FLAGS=""
    ;;
  *)
    echo "ERROR: OS_URL must start with http:// or https:// (got: ${OS_URL})"
    exit 1
    ;;
esac

echo "Waiting for OpenSearch (auth-ready)..."
for i in $(seq 1 60); do
  if curl ${CURL_BASE_FLAGS} ${TLS_FLAGS} ${AUTH_FLAGS} "${OS_URL}" >/dev/null 2>&1; then
    echo "OpenSearch is reachable and authentication works."
    break
  fi
  echo "Still waiting (${i}/60)..."
  sleep 2
done

# Final check (fail fast with a clear error)
if ! curl ${CURL_BASE_FLAGS} ${TLS_FLAGS} ${AUTH_FLAGS} "${OS_URL}" >/dev/null; then
  echo "ERROR: OpenSearch not reachable/auth failed after waiting."
  echo "Debug tips:"
  echo "  - Check OS_URL=${OS_URL}"
  echo "  - If https://, verify CA path OS_CA_CERT=${OS_CA_CERT} exists in container"
  echo "  - Verify OS_USER/OS_PASS are correct"
  exit 1
fi

PERF_RETENTION_DAYS="${PERF_RETENTION_DAYS:-90}"
PERF_DEV_RETENTION_DAYS="${PERF_DEV_RETENTION_DAYS:-30}"
LOGS_DEV_RETENTION_DAYS="${LOGS_DEV_RETENTION_DAYS:-14}"

put_policy () {
  policy_id="$1"
  min_age="$2"
  desc="$3"

  cat > /tmp/policy.json <<JSON
{
  "policy": {
    "description": "${desc}",
    "default_state": "hot",
    "states": [
      {
        "name": "hot",
        "actions": [],
        "transitions": [
          { "state_name": "delete", "conditions": { "min_index_age": "${min_age}" } }
        ]
      },
      {
        "name": "delete",
        "actions": [ { "delete": {} } ],
        "transitions": []
      }
    ]
  }
}
JSON

  curl ${CURL_BASE_FLAGS} ${TLS_FLAGS} ${AUTH_FLAGS} \
    -X PUT "${OS_URL}/_plugins/_ism/policies/${policy_id}" \
    -H "Content-Type: application/json" \
    --data-binary @/tmp/policy.json >/dev/null

  echo "Installed policy: ${policy_id}"
}

put_template () {
  template_name="$1"
  pattern="$2"
  policy_id="$3"

  cat > /tmp/template.json <<JSON
{
  "index_patterns": ["${pattern}"],
  "template": {
    "settings": {
      "index.number_of_shards": 1,
      "index.number_of_replicas": 0,
      "plugins.index_state_management.policy_id": "${policy_id}"
    },
    "mappings": {
      "dynamic": "false",
      "properties": {
        "type": { "type": "keyword" },
        "service": { "type": "keyword" },
        "env": { "type": "keyword" },
        "event": { "type": "keyword" },
        "status": { "type": "keyword" },
        "correlation_id": { "type": "keyword" },
        "latency_ms": { "type": "integer" },
        "ts": { "type": "date" },

        "level": { "type": "keyword" },
        "logger": { "type": "keyword" },
        "message": { "type": "text" }
      }
    }
  },
  "priority": 200
}
JSON

  curl ${CURL_BASE_FLAGS} ${TLS_FLAGS} ${AUTH_FLAGS} \
    -X PUT "${OS_URL}/_index_template/${template_name}" \
    -H "Content-Type: application/json" \
    --data-binary @/tmp/template.json >/dev/null

  echo "Installed template: ${template_name}"
}

# Policies
put_policy "perf-prod-policy" "${PERF_RETENTION_DAYS}d" "Production performance retention"
put_policy "perf-dev-policy"  "${PERF_DEV_RETENTION_DAYS}d" "Development performance retention"
put_policy "logs-dev-policy"  "${LOGS_DEV_RETENTION_DAYS}d" "Development logs retention"

# Templates
put_template "perf-prod-template" "perf-prod-*" "perf-prod-policy"
put_template "perf-dev-template"  "perf-dev-*"  "perf-dev-policy"
put_template "logs-dev-template"  "logs-dev-*"  "logs-dev-policy"

echo "Bootstrap complete."
