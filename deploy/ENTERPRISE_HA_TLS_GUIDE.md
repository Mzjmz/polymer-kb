# Enterprise HA, TLS & Disaster Recovery Guide

Production deployment blueprint for **polymer-kb** using Kubernetes (`charts/polymer-kb`), TLS-enforced data stores, External Secrets, GPG-encrypted Linux backups, and verified PG + Milvus DR recovery.

## 1. PostgreSQL HA & TLS

- Deploy **PostgreSQL 16** with **Patroni** (3-node Raft/etcd quorum) or managed HA RDS/CloudSQL (`Multi-AZ`).
- Enable TLS on server (`ssl = on`, CA-signed certificate) and enforce `sslmode=verify-full` in client DSNs.
- Put **PgBouncer** (`transaction` pool mode) in front of the primary writer if gateway replicas exceed PostgreSQL `max_connections`.
- Size connection budget: `replicas * GATEWAY_WORKERS * PG_POOL_MAX_SIZE < max_connections - 20`.
- Keep the frozen benchmark database (`polymer_kb`) read-only or isolated; production traffic writes only to a dedicated database (e.g., `polymer_kb_prod`).

## 2. Milvus Distributed + 3-Node etcd TLS + MinIO TLS

- Replace `milvus-standalone` with **Milvus Distributed** (Helm `milvus/milvus` chart, separated `queryNode`, `dataNode`, `indexNode`, `proxy`, and `Pulsar`/`Kafka` log broker).
- Run a **3-node etcd** cluster with mutual TLS (`--client-cert-auth`, `--peer-client-cert-auth`, dedicated CA).
- Run **MinIO** in distributed erasure-coded mode with TLS certificates (`MINIO_USE_SSL=true`) and unique non-default credentials rotated via Vault/KMS.
- In Docker Compose deployments, always set **both** `MINIO_ACCESS_KEY` and `MINIO_SECRET_KEY` — `docker-compose.yml` passes them to both `minio` and `milvus-standalone`.
- Pin embedding model metadata (`qwen3.7-text-embedding`, 1024-dim) and use blue/green aliases (`polymer_*_active`) for zero-downtime rebuilds.

## 3. Redis Sentinel + TLS

- Enable multi-worker/multi-replica rate limiting with **Redis Sentinel** (3 sentinels + primary/replica) or managed HA Redis.
- Enforce TLS (`rediss://:<strong-password>@redis-ha.internal:6380/0`) and set:
  - `GATEWAY_REDIS_REQUIRE_TLS=strict`
  - Unique `REDIS_PASSWORD` (>= 16 random chars; weak/default passwords fail closed on container startup).
- Keep `GATEWAY_WORKERS=1` per pod when horizontally scaling via HPA (`charts/polymer-kb`), or require Redis when `GATEWAY_WORKERS > 1`.

## 4. Secrets Management (Vault / ExternalSecrets)

- **Never** commit plaintext passwords, API keys, or `GATEWAY_API_KEYS_JSON` to `values.yaml` or Git.
- Use `charts/polymer-kb` with either:
  1. Pre-created Kubernetes Secret referenced by `existingSecret: polymer-kb-secrets`, or
  2. **External Secrets Operator** (`externalSecret.enabled: true` in `charts/polymer-kb/templates/secret-external-example.yaml`) syncing from HashiCorp Vault / AWS Secrets Manager / GCP Secret Manager.
- Required Secret keys: `PG_PASSWORD`, `MINIO_SECRET_KEY`, `GATEWAY_API_KEYS_JSON` (hashed `pbkdf2_sha256` keys recommended), `GATEWAY_REDIS_URL`, `DASHSCOPE_API_KEY`, `MINERU_API_KEY`, `GATEWAY_PROBE_TOKEN`, `GATEWAY_METRICS_TOKEN`.
- Rotate API keys and DB/MinIO/Redis credentials quarterly; verify pod rollout picks up updated ConfigMap/Secret versions.
- **Readiness probe auth (`/readyz`)**: With `GATEWAY_AUTH_MODE=api_key`, `/readyz` requires either:
  - `GATEWAY_PROBE_ALLOW_CIDRS` (`gateway.probeAllowCidrs` in `charts/polymer-kb/values.yaml`) narrowed to your Kubernetes node/kubelet CIDRs (default covers RFC1918 + loopback to prevent 401 rollout deadlocks), **or**
  - `GATEWAY_PROBE_TOKEN` in the Secret combined with `probes.readiness.httpGet.httpHeaders` sending `X-Probe-Token`.
  The Helm chart fails template rendering if neither is configured under `api_key` mode.

## 5. Automated Linux Backup & GPG Encryption

Install a daily cron or systemd timer calling `scripts/backup_pg_milvus.sh` (POSIX Bash, pure LF, `umask 077`, secret-free manifest):

```bash
# Rehearsal (zero side effects)
bash scripts/backup_pg_milvus.sh \
  --dry-run \
  --target-dir /var/backups/polymer-kb \
  --database polymer_kb_prod \
  --parsed-cache-dir /srv/polymer-kb/parsed_cache \
  --include-parsed-cache \
  --encrypt-gpg-recipient ops-dr@example.com

# Daily cron (02:15 UTC)
15 2 * * * /opt/polymer-kb/scripts/backup_pg_milvus.sh \
  --target-dir /var/backups/polymer-kb \
  --database polymer_kb_prod \
  --pg-container polymer-kb-postgres \
  --milvus-collection polymer_knowledge_chunks_stress100_v2 \
  --parsed-cache-dir /srv/polymer-kb/parsed_cache \
  --include-parsed-cache \
  --encrypt-gpg-recipient ops-dr@example.com \
  --retain-count 14 >> /var/log/polymer-kb-backup.log 2>&1
```

Key guarantees:
- Container `pg_dump -Fc --no-owner --no-privileges` → `pg_restore --list` (TOC > 0) → dual-side `sha256sum` verification → `trap EXIT` temp cleanup.
- GPG encryption emits `*.dump.gpg` and deletes plaintext `*.dump` immediately.
- Replicate `/var/backups/polymer-kb` off-host to immutable object storage (WORM/Object Lock) in a separate failure domain.

## 6. Full-Stack PG + Milvus DR & RTO Drill Checklist

Target objectives: **RPO <= 24h** (daily dump; tighter with WAL archiving/PITR), **RTO <= 60 min**.

1. **Verify integrity**: `cd <backup_dir> && sha256sum -c SHA256SUMS.txt`.
2. **Decrypt dump** (if encrypted): `gpg --decrypt <db>_<ts>.dump.gpg > <restore>.dump`.
3. **Inspect TOC**: `pg_restore --list <restore>.dump | head -n 40`.
4. **Restore into clean isolated DB**:
   ```bash
   createdb -U polymer polymer_kb_dr_verify
   pg_restore -U polymer -d polymer_kb_dr_verify --no-owner --no-privileges --clean --if-exists <restore>.dump
   ```
5. **Rebuild Milvus V2 index** into a fresh target collection (never overwrite frozen collections):
   ```bash
   python scripts/rebuild_v2_index.py \
     --pg-db polymer_kb_dr_verify \
     --collection polymer_knowledge_chunks_dr_v2
   ```
6. **Reconcile PG vs Milvus**:
   ```bash
   polymer-kb sync reconcile --collection-name polymer_knowledge_chunks_dr_v2 --check --json
   ```
   Confirm `total_diff == 0`.
7. **Gateway smoke check**: Verify `GET /healthz` returns `200`, `GET /readyz` (with probe token/CIDR) returns `200`, and one golden retrieval query returns expected evidence citations.
8. **Record drill**: Log measured elapsed time (RTO), archive SHA-256, `pg_restore` TOC count, and `reconcile` output; drop `polymer_kb_dr_verify` after sign-off.
