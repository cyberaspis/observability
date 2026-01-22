#!/bin/sh
set -eu

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CERT_DIR="${ROOT_DIR}/certs"
OUT_DIR="${CERT_DIR}/out"
SEC_DIR="${ROOT_DIR}/opensearch/opensearch-security"
ENV_FILE="${ROOT_DIR}/.env"

# Host UID/GID
HOST_UID="$(id -u)"
HOST_GID="$(id -g)"

if [ ! -f "${ENV_FILE}" ]; then
  echo "ERROR: ${ENV_FILE} not found."
  exit 1
fi

# Helper: read KEY from .env safely (no eval; CRLF-safe; strips quotes)
read_env () {
  key="$1"
  awk -F= -v "k=${key}" '
    BEGIN { found=0 }
    {
      line=$0
      sub(/\r$/, "", line)
    }
    line ~ /^[[:space:]]*#/ { next }
    line ~ "^[[:space:]]*" k "[[:space:]]*=" {
      val = substr(line, index(line, "=") + 1)
      gsub(/^[[:space:]]+/, "", val)
      gsub(/[[:space:]]+$/, "", val)

      if (val ~ /^".*"$/) { sub(/^"/, "", val); sub(/"$/, "", val) }
      if (val ~ /^'\''.*'\''$/) { sub(/^'\''/, "", val); sub(/'\''$/, "", val) }

      print val
      found=1
      exit
    }
    END { if (!found) exit 2 }
  ' "${ENV_FILE}" 2>/dev/null || true
}

OPENSEARCH_INITIAL_ADMIN_PASSWORD="$(read_env OPENSEARCH_INITIAL_ADMIN_PASSWORD)"
OPENSEARCH_DASHBOARDS_PASSWORD="$(read_env OPENSEARCH_DASHBOARDS_PASSWORD)"
OPENSEARCH_INGEST_PASS="$(read_env OPENSEARCH_INGEST_PASS)"

if [ -z "${OPENSEARCH_INITIAL_ADMIN_PASSWORD}" ]; then
  echo "ERROR: OPENSEARCH_INITIAL_ADMIN_PASSWORD is empty or missing in ${ENV_FILE}"
  exit 1
fi

# Sensible defaults (deterministic):
# - dashboards_server password defaults to admin password if not set
# - ingest password defaults to admin password if not set
: "${OPENSEARCH_DASHBOARDS_PASSWORD:=${OPENSEARCH_INITIAL_ADMIN_PASSWORD}}"
: "${OPENSEARCH_INGEST_PASS:=${OPENSEARCH_INITIAL_ADMIN_PASSWORD}}"

# Clean slate (idempotent)
rm -rf "${CERT_DIR}" 2>/dev/null || true
mkdir -p "${CERT_DIR}/ca" "${CERT_DIR}/node" "${CERT_DIR}/admin" "${OUT_DIR}"
mkdir -p "${SEC_DIR}"

# OpenSSL configs (rewrite every run)
CA_CNF="${CERT_DIR}/openssl-ca.cnf"
NODE_CNF="${CERT_DIR}/openssl-node.cnf"
ADMIN_CNF="${CERT_DIR}/openssl-admin.cnf"

cat > "${CA_CNF}" <<'EOF'
[ req ]
default_bits       = 4096
prompt             = no
default_md         = sha256
distinguished_name = dn
x509_extensions    = v3_ca

[ dn ]
C  = GR
O  = OpensearchModule
OU = Observability
CN = opensearch-root-ca

[ v3_ca ]
subjectKeyIdentifier   = hash
authorityKeyIdentifier = keyid:always,issuer
basicConstraints       = critical, CA:true
keyUsage               = critical, keyCertSign, cRLSign
EOF

cat > "${NODE_CNF}" <<'EOF'
[ req ]
default_bits       = 4096
prompt             = no
default_md         = sha256
distinguished_name = dn
req_extensions     = v3_req

[ dn ]
C  = GR
O  = OpensearchModule
OU = Observability
CN = opensearch-node

[ v3_req ]
keyUsage         = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth, clientAuth
subjectAltName   = @alt_names

[ alt_names ]
DNS.1 = opensearch
DNS.2 = localhost
IP.1  = 127.0.0.1
EOF

cat > "${ADMIN_CNF}" <<'EOF'
[ req ]
default_bits       = 4096
prompt             = no
default_md         = sha256
distinguished_name = dn

[ dn ]
C  = GR
O  = OpensearchModule
OU = Observability
CN = opensearch-admin
EOF

echo "Generating CA + node/admin certs with OpenSSL (inside Docker)..."
docker run --rm \
  -e HOST_UID="${HOST_UID}" \
  -e HOST_GID="${HOST_GID}" \
  -v "${CERT_DIR}:/work" \
  alpine:3.20 sh -lc '
    set -eu
    apk add --no-cache openssl >/dev/null
    cd /work/out

    # 1) Root CA
    openssl genrsa -out root-ca-key.pem 4096
    openssl req -new -x509 -sha256 \
      -key root-ca-key.pem \
      -out root-ca.pem \
      -days 3650 \
      -config /work/openssl-ca.cnf \
      -extensions v3_ca

    # 2) Node cert
    openssl genrsa -out node-key.pem 4096
    openssl req -new -key node-key.pem -out node.csr -config /work/openssl-node.cnf
    openssl x509 -req \
      -in node.csr \
      -CA root-ca.pem \
      -CAkey root-ca-key.pem \
      -CAcreateserial \
      -out node.pem \
      -days 825 \
      -sha256 \
      -extensions v3_req \
      -extfile /work/openssl-node.cnf

    # 3) Admin cert
    openssl genrsa -out admin-key.pem 4096
    openssl req -new -key admin-key.pem -out admin.csr -config /work/openssl-admin.cnf
    openssl x509 -req \
      -in admin.csr \
      -CA root-ca.pem \
      -CAkey root-ca-key.pem \
      -CAcreateserial \
      -out admin.pem \
      -days 825 \
      -sha256

    # Keep keys tight, but ensure host user owns them so the script can copy them.
    chmod 600 *-key.pem || true
    chown -R "${HOST_UID}:${HOST_GID}" /work || true
  '

cp "${OUT_DIR}/root-ca.pem"   "${CERT_DIR}/ca/ca.pem"
cp "${OUT_DIR}/node.pem"      "${CERT_DIR}/node/node.pem"
cp "${OUT_DIR}/node-key.pem"  "${CERT_DIR}/node/node-key.pem"
cp "${OUT_DIR}/admin.pem"     "${CERT_DIR}/admin/admin.pem"
cp "${OUT_DIR}/admin-key.pem" "${CERT_DIR}/admin/admin-key.pem"

echo "Converting admin key to PKCS#8..."
docker run --rm \
  -e HOST_UID="${HOST_UID}" \
  -e HOST_GID="${HOST_GID}" \
  -v "${CERT_DIR}:/work" \
  alpine:3.20 sh -lc '
    set -eu
    apk add --no-cache openssl >/dev/null
    openssl pkcs8 -topk8 -nocrypt \
      -in /work/admin/admin-key.pem \
      -out /work/admin/admin-key-pkcs8.pem
    chmod 600 /work/admin/admin-key-pkcs8.pem || true
    chown -R "${HOST_UID}:${HOST_GID}" /work/admin || true
  '

# Hash helper (bcrypt)
hash_pw () {
  pw="$1"
  HASH_LINE="$(
    docker run --rm -i opensearchproject/opensearch:3 \
      /usr/share/opensearch/plugins/opensearch-security/tools/hash.sh \
      -p "${pw}" | tail -n 1
  )"
  case "${HASH_LINE}" in
    \$2y\$*|\$2a\$*|\$2b\$*) printf "%s" "${HASH_LINE}" ;;
    *) echo "ERROR: Could not parse bcrypt hash (got: ${HASH_LINE})" >&2; exit 1 ;;
  esac
}

echo "Generating bcrypt hashes..."
ADMIN_HASH="$(hash_pw "${OPENSEARCH_INITIAL_ADMIN_PASSWORD}")"
DASHBOARDS_HASH="$(hash_pw "${OPENSEARCH_DASHBOARDS_PASSWORD}")"
INGEST_HASH="$(hash_pw "${OPENSEARCH_INGEST_PASS}")"

# internal_users.yml
cat > "${SEC_DIR}/internal_users.yml" <<EOF
---
_meta:
  type: "internalusers"
  config_version: 2

admin:
  hash: "${ADMIN_HASH}"
  reserved: true
  backend_roles:
    - "admin"
  description: "Admin user"

dashboards_server:
  hash: "${DASHBOARDS_HASH}"
  reserved: true
  backend_roles:
    - "kibana_server"
  description: "OpenSearch Dashboards server user"

ingest:
  hash: "${INGEST_HASH}"
  reserved: false
  backend_roles:
    - "logstash"
  description: "Ingest user for shippers (fluent-bit, etc.)"
EOF

# roles.yml
cat > "${SEC_DIR}/roles.yml" <<'EOF'
---
_meta:
  type: "roles"
  config_version: 2

telemetry_ingest:
  reserved: false
  description: "Allows ingest user to write telemetry docs into daily logs-* and perf-* indices."
  cluster_permissions:
    # harmless monitors, commonly required by clients
    - "cluster:monitor/main"
    - "cluster:monitor/health"

    # allow bulk endpoints (your error is about indices:data/write/bulk)
    - "indices:data/write/bulk"
    - "indices:data/write/bulk*"

  index_permissions:
    - index_patterns:
        - "logs-*"
      allowed_actions:
        - "create_index"
        - "crud"
        - "indices:data/write/bulk"
        - "indices:data/write/bulk*"
        - "indices:data/write/index"

    - index_patterns:
        - "perf-*"
      allowed_actions:
        - "create_index"
        - "crud"
        - "indices:data/write/bulk"
        - "indices:data/write/bulk*"
        - "indices:data/write/index"
EOF

# roles_mapping.yml
cat > "${SEC_DIR}/roles_mapping.yml" <<'EOF'
---
_meta:
  type: "rolesmapping"
  config_version: 2

all_access:
  reserved: true
  users:
    - "admin"

kibana_server:
  reserved: true
  users:
    - "dashboards_server"

telemetry_ingest:
  reserved: false
  users:
    - "ingest"
EOF

echo "Done."
echo "Created:"
echo "  ${CERT_DIR}/ca/ca.pem"
echo "  ${CERT_DIR}/node/node.pem"
echo "  ${CERT_DIR}/node/node-key.pem"
echo "  ${CERT_DIR}/admin/admin.pem"
echo "  ${CERT_DIR}/admin/admin-key.pem"
echo "  ${CERT_DIR}/admin/admin-key-pkcs8.pem"
echo "  ${SEC_DIR}/internal_users.yml"
echo "  ${SEC_DIR}/roles_mapping.yml"
