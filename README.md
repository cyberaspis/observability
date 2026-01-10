# Observability Stack

OpenSearch + OpenSearch Dashboards + Fluent Bit.

This stack supports:

* **Dev**

  * Performance metrics → `perf-dev-*`
  * Logs → `logs-dev-*`
* **Prod**

  * Performance metrics only → `perf-prod-*`

All communication with OpenSearch is secured via HTTPS and authenticated users.

---

## Architecture Overview

* **OpenSearch**

  * Single-node (can be extended)
  * TLS enabled (custom CA)
  * Security plugin enabled (no demo config)
* **OpenSearch Dashboards**

  * Connects via HTTPS
  * Uses a dedicated service user
* **Fluent Bit**

  * Ships container logs/metrics
  * Authenticates via basic auth over TLS
* **Bootstrap container**

  * Installs ISM policies and index templates

---

## Prerequisites (Linux / WSL2)

### Kernel setting (required by OpenSearch)

```bash
sudo sysctl -w vm.max_map_count=262144
```

### Docker

* Docker Engine or Docker Desktop (Linux / WSL2)
* Docker Compose v2+

---

## Deployment Steps

### 1) Clean reset (optional but recommended on first setup)

```bash
docker compose down -v --remove-orphans
```

This removes volumes and ensures a clean security state.

---

### 2) Create environment file

```bash
cp .env.example .env
```

At minimum, set:

```env
OPENSEARCH_INITIAL_ADMIN_PASSWORD=strong_password_here
OPENSEARCH_KIBANASERVER_PASSWORD=strong_password_here
OPENSEARCH_KIBANAUSER_PASSWORD=strong_password_here
```

Optional (if present, they will be used):

```env
OPENSEARCH_DASHBOARDS_PASSWORD=...
OPENSEARCH_INGEST_PASS=...
```

If not set, they default to the admin password.

---

### 3) Generate production certificates and security users

```bash
chmod +x scripts/generate-certs.sh
./scripts/generate-certs.sh
```

This step **must be run before starting the stack**.

It deterministically generates:

* A private Certificate Authority
* Node TLS certificate (with SANs)
* Admin TLS certificate
* Bcrypt password hashes
* Security plugin users and role mappings

Generated artifacts:

* `certs/ca/ca.pem`
* `certs/node/node.pem`
* `certs/node/node-key.pem`
* `certs/admin/admin.pem`
* `certs/admin/admin-key-pkcs8.pem`
* `opensearch/opensearch-security/internal_users.yml`
* `opensearch/opensearch-security/roles_mapping.yml`

---

### 4) Start the stack

```bash
docker compose up -d
```

Expected containers:

* `observability-opensearch` → **Healthy**
* `observability-security-init` → **Exited (success)**
* `observability-dashboards` → **Started**
* `observability-fluent-bit` → **Started**
* `observability-bootstrap` → **Started**

---

### 5) Access OpenSearch Dashboards

Open in browser:

```
https://127.0.0.1:5601
```

Login with:

* **Username:** `admin`
* **Password:** value of `OPENSEARCH_INITIAL_ADMIN_PASSWORD`

---

### 6) Create index patterns in Dashboards

In **Stack Management → Index Patterns**, create:

* `perf-dev-*`
* `logs-dev-*`
* `perf-prod-*`

---

## Verifying the Stack

### Check OpenSearch health

```bash
curl --cacert certs/ca/ca.pem \
  -u admin:$OPENSEARCH_INITIAL_ADMIN_PASSWORD \
  https://127.0.0.1:9200
```

### Check security index exists

```bash
curl --cacert certs/ca/ca.pem \
  -u admin:$OPENSEARCH_INITIAL_ADMIN_PASSWORD \
  https://127.0.0.1:9200/_cat/indices/.opendistro_security?v
```

---

## Fluent Bit Notes (Docker Desktop)

Fluent Bit tails:

```
/var/lib/docker/containers/*/*.log
```

This works reliably on:

* Linux Docker Engine
* WSL2 backend with proper mounts

**Docker Desktop limitation:**
On some Docker Desktop setups, this path is not exposed.
If logs do not appear, Fluent Bit must be reconfigured to:

* Use a different log source, or
* Receive logs via TCP/HTTP input instead of filesystem tailing

---

## Security Model Summary

* TLS (custom CA)
* Separate users for:

  * Admin
  * Dashboards
  * Ingest
* Deterministic, reproducible setup

This stack is intentionally strict and designed to be extended safely.

---

## Notes

OpenSearch Dashboards authenticates successfully but logs warnings related to missing cluster-level permissions, for example:

```
no permissions for [cluster:monitor/nodes/info]
User [name=dashboards_server, backend_roles=[kibana_server]]
```

Dashboards loads and functions correctly, but some background checks may emit warnings.

This happens because the `kibana_server` role provided by the default OpenSearch security configuration is intentionally minimal. When running without the demo installer, additional cluster-level permissions may be required depending on enabled plugins.

Planned follow-up is to extend the `kibana_server` role with the minimal required cluster monitor permissions and re-apply the configuration using `securityadmin.sh`.

This is a configuration hardening task, not a functional blocker.

---
