#!/bin/sh
set -eu

OS_URL="${OS_URL:-http://opensearch:9200}"

: "${OS_USER:?OS_USER is required}"
: "${OS_PASS:?OS_PASS is required}"

OS_CA_CERT="${OS_CA_CERT:-/work/root-ca.pem}"

CURL_BASE_FLAGS="-fsS --connect-timeout 2 --max-time 10"
AUTH_FLAGS="-u ${OS_USER}:${OS_PASS}"

TLS_FLAGS=""
case "${OS_URL}" in
  https://*)
    if [ -f "${OS_CA_CERT}" ]; then
      TLS_FLAGS="--cacert ${OS_CA_CERT}"
    else
      echo "ERROR: OS_URL is HTTPS but CA cert not found at ${OS_CA_CERT}"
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

if ! curl ${CURL_BASE_FLAGS} ${TLS_FLAGS} ${AUTH_FLAGS} "${OS_URL}" >/dev/null; then
  echo "ERROR: OpenSearch not reachable/auth failed after waiting."
  exit 1
fi

PERF_RETENTION_DAYS="${PERF_RETENTION_DAYS:-90}"
LOGS_RETENTION_DAYS="${LOGS_RETENTION_DAYS:-14}"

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

  # Delete existing policy if present (idempotent)
  curl ${CURL_BASE_FLAGS} ${TLS_FLAGS} ${AUTH_FLAGS} \
    -X DELETE "${OS_URL}/_plugins/_ism/policies/${policy_id}" >/dev/null 2>&1 || true

  # Create / recreate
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
      "dynamic": true,
      "properties": {
        "@timestamp": { "type": "date" },

        "type": { "type": "keyword" },
        "service": { "type": "keyword" },
        "event": { "type": "keyword" },
        "status": { "type": "keyword" },
        "correlation_id": { "type": "keyword" },

        "operation": { "type": "keyword" },
        "value_ms": { "type": "float" },

        "ts": { "type": "double" },

        "level": { "type": "keyword" },
        "logger": { "type": "keyword" }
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

# Install ISM policies + templates
put_policy "perf-policy" "${PERF_RETENTION_DAYS}d" "Performance retention"
put_policy "logs-policy" "${LOGS_RETENTION_DAYS}d" "Logs retention"

put_template "perf-template" "perf-*" "perf-policy"
put_template "logs-template" "logs-*" "logs-policy"

echo "Bootstrap complete."
