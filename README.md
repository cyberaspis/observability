# Observability Stack

OpenSearch + OpenSearch Dashboards + Fluent Bit.

This stack runs in a **single mode** and uses daily indices:

* **Performance metrics** → `perf-*` (daily: `perf-YYYY.MM.DD`)
* **Logs** → `logs-*` (daily: `logs-YYYY.MM.DD`)

All communication with OpenSearch is secured via HTTPS and authenticated users.

---

## Architecture Overview

* **OpenSearch**

  * Single-node (can be extended)
  * TLS enabled using a custom Certificate Authority
  * Security plugin enabled (no demo configuration)

* **OpenSearch Dashboards**

  * Connects to OpenSearch via HTTPS
  * Uses a dedicated service user

* **Fluent Bit**

  * Ships container logs and metrics
  * Authenticates via basic auth over TLS
  * Routes events into:

    * `perf-*` when the record contains `"type": "perf"`
    * `logs-*` otherwise

* **Bootstrap container**

  * Installs ISM policies and index templates for:

    * `logs-*`
    * `perf-*`
  * Imports saved Dashboards objects (index patterns + visualizations)
  * Refreshes index field mappings

---

## Prerequisites (Linux / WSL2)

### Kernel setting (required by OpenSearch)

```bash
sudo sysctl -w vm.max_map_count=262144
```

### Docker

* Docker Engine or Docker Desktop (Linux / WSL2)
* Docker Compose v2 or newer

---

## Deployment Steps

### 1) Clean reset (optional, recommended for first setup)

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
```

Optional (defaults to the admin password if not set):

```env
OPENSEARCH_DASHBOARDS_PASSWORD=strong_password_here
OPENSEARCH_INGEST_PASS=strong_password_here
```

Optional retention configuration (defaults shown):

```env
PERF_RETENTION_DAYS=90
LOGS_RETENTION_DAYS=14
```

---

### 3) Create required security files (mandatory)

Before generating certificates, you **must create the security files manually**:

```bash
mkdir -p opensearch/opensearch-security
touch opensearch/opensearch-security/internal_users.yml
touch opensearch/opensearch-security/roles_mapping.yml
```

These files **must exist before running the certificate generation script**.
If they do not exist, security initialization will fail.

---

### 4) Generate certificates and security users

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

### 5) Start the stack

```bash
docker compose up -d
```

Expected containers:

* `observability-opensearch` → Healthy
* `observability-security-init` → Exited (success)
* `observability-dashboards` → Started
* `observability-fluent-bit` → Started
* `observability-bootstrap` → Exited (success)

The bootstrap container is a one-shot initializer and exits after:

* Installing ISM policies and index templates
* Importing saved objects from `dashboards/saved_objects.ndjson`
* Refreshing index pattern field caches

If dashboard initialization fails, inspect:

```bash
docker logs --tail 200 observability-bootstrap
```

---

### 6) Access OpenSearch Dashboards

Open in browser:

```
http://localhost:5601
```

Login with:

* **Username:** `admin`
* **Password:** value of `OPENSEARCH_INITIAL_ADMIN_PASSWORD`

---

### 7) Dashboard & Index Pattern Initialization

The stack automatically imports:

* `logs-*` index pattern
* `perf-*` index pattern
* Prebuilt visualizations
* **ASR System Metrics** dashboard

No manual index pattern creation is required.

The main dashboard can be accessed after login via:

```
Dashboards → ASR System Metrics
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

Docker Desktop limitation:
On some setups this path is not exposed. If logs do not appear, Fluent Bit must be reconfigured to use a different input (for example TCP or HTTP).

---

## Perf vs Logs (Routing behavior)

Fluent Bit routes records based on the JSON field `type`:

* `"type": "perf"` → indexed into `perf-*`
* Any other record → indexed into `logs-*`

Performance metrics are **not automatic**. They exist only if applications emit perf events.

Examples:

**Perf event**

```json
{ "type": "perf", "event": "latency", "operation": "endpoint_transcribe", "value_ms": 42.8 }
```

**Normal log**

```json
{ "event": "whisper_rx", "bytes": 12345, "sr": 16000 }
```

---

## Security Model Summary

* TLS with a custom Certificate Authority
* Separate users for:

  * Admin
  * Dashboards
  * Ingest
* Deterministic and reproducible setup

This stack is intentionally strict and designed to be extended safely.

---
