# Polymer-KB 企业级运维、灾备与合规交付手册（Runbook）

> **文档定位**：本文档面向企业 SRE、平台架构师、安全合规官与采购尽调团队（CTO/CISO 审查），如实披露 `polymer-kb` **当前已交付单机/多 Worker 网关能力**与**生产高可用（HA）推荐拓扑**之间的边界，提供可直接落地的备份恢复、容量规划、监控告警、故障值班与出域合规方案。
>
> **相关文档**：
> - [`GATEWAY_GUIDE.md`](./GATEWAY_GUIDE.md) — 统一公共入口、认证、反代与多 Worker + Redis 部署指南
> - [`USAGE_GUIDE.md`](./USAGE_GUIDE.md) — FastAPI 与 FastMCP 实战手册（34 族 / 26 物性）
> - [`W14C_MULTIWORKER_REDIS_BENCHMARK.md`](./W14C_MULTIWORKER_REDIS_BENCHMARK.md) — 多 Worker + Redis 共享限流/防爆破实测报告
> - [`GPU_PRIVATE_DEPLOYMENT_ROADMAP.md`](./GPU_PRIVATE_DEPLOYMENT_ROADMAP.md) — 内网 GPU 私有化零出域切换路线图
> - [`../deploy/prometheus_alerts.yml`](../deploy/prometheus_alerts.yml) — Prometheus 告警规则模板
> - [`../scripts/backup_pg_milvus.ps1`](../scripts/backup_pg_milvus.ps1) — PowerShell 5.1 备份与演练脚本

> **密钥安全声明**：本文档及配套 YAML/脚本仅使用 `<strong-unique-secret>` 或 `${REDIS_PASSWORD}` 等占位符，不包含任何真实密钥或生产弱口令。

---

## 1. 生产高可用（HA）推荐拓扑与单机限制说明

为避免采购预期偏差，下表严格区分**当前仓库 Compose 基线（单机/单宿主多 Worker）**与**企业生产高可用（HA）推荐拓扑**：

| 组件 | 当前仓库 Compose 基线（实交付） | 企业生产 HA 推荐拓扑 | 边界与注意事项 |
| :--- | :--- | :--- | :--- |
| **反向代理 / TLS 终端** | 单实例 Caddy（`deploy/Caddyfile`）或 Nginx（`deploy/nginx.conf`），`35MB` / `35m` 上传上限，关闭 SSE/MCP 缓冲 | 双节点 Keepalived/NLB + Caddy/Nginx（或云端 ALB/Ingress），TLS 1.2/1.3 | 必须透传 `X-Forwarded-For`、`X-Forwarded-Proto`、`X-Request-ID`、`Mcp-Session-Id`，并在网关侧配置精确 `GATEWAY_TRUSTED_PROXIES` CIDR |
| **统一网关层（`polymer-kb serve`）** | 单容器多 Worker（`--workers` / `GATEWAY_WORKERS`，容器 `mem_limit: "2g"`），已验证 2 Worker 并发负载均衡与进程级审计日志 | 无状态多副本（Kubernetes Deployment ≥2 副本或双机 Compose），前置健康检查 `/healthz`（存活）与 `/readyz`（就绪） | **进程内缓存边界**：鉴权正/负缓存、LLM 熔断器状态（`circuit_breaker`）与上传线程池均为进程内状态；多 Worker/多副本共享限流与鉴权失败防爆破必须接入 Redis 7 |
| **PostgreSQL（权威事实源）** | 单容器 `postgres:16-alpine`（`mem_limit: "1g"`，绑定 `./volumes/postgres`） | 主备复制 + 自动故障转移（Patroni / 云端 RDS PG16 Multi-AZ），开启连续 WAL 归档 | PostgreSQL 是全部结构化事实、审核队列、课题实验、文档元数据与 `milvus_sync_outbox` 的**唯一权威源（Source of Truth）** |
| **Milvus 向量库 + 依赖** | 单机 `milvus-standalone` v2.5.4 + 单机 `etcd` + 单机 `minio`（`mem_limit` 分别为 `512m` / `1g`） | Milvus Cluster（分布式 Proxy/QueryNode/DataNode/IndexNode）+ 3 节点 Etcd + 分布式 MinIO / S3 兼容对象存储 | 向量索引为可重建派生数据，若 Milvus 集群全损可从 PG 权威源通过 `scripts/rebuild_v2_index.py` 完整重建 |
| **共享限流 Redis** | 可选 `--profile redis` 单容器 `redis:7-alpine`（`mem_limit: "256m"`，强制 `--requirepass`） | Redis Sentinel（1 主 2 从 3 哨兵）或 Redis Cluster / 云托管主备 Redis | 启用 `GATEWAY_REDIS_URL` 后多 Worker 令牌桶与 auth-fail 防爆破收敛；Redis 临时不可达时自动降级为进程本地内存桶并置位 `polymer_kb_redis_fallback_active=1` |
| **缓存与日志存储** | 本地卷 `./volumes/llm_cache`、`./volumes/parsed_cache`、`./volumes/logs` | 共享对象存储/NFS（上传暂存 `_uploads/` 与 `parsed_cache`）+ 日志采集 Agent（Fluent Bit/Vector）汇聚 `audit*.jsonl` | 跨主机多副本部署时，**严禁**让不同副本挂载各自孤立的本地磁盘处理异步上传任务（`/api/v1/documents/upload` 的文件暂存需共享存储或会话粘性） |

```mermaid
flowchart TB
    LB["NLB / ALB (TLS 1.2/1.3, 35m 上限, 禁缓冲 SSE/MCP)"]
    subgraph GW["无状态网关层 (多副本 / 多 Worker)"]
        W1["polymer-kb serve Worker/Pod #1"]
        W2["polymer-kb serve Worker/Pod #2"]
    end
    RD[("Redis 7\n(Sentinel/Cluster, requirepass)")]
    PG[("PostgreSQL 16\n(Patroni 主备 + WAL 归档)")]
    MV[("Milvus Cluster / Standalone\n(Alias 蓝绿切换)")]
    S3[("共享存储 / MinIO / S3\n(raw/parsed/uploads)")]
    PROM["Prometheus + Alertmanager\n(/metrics + X-Metrics-Token)"]

    LB --> W1
    LB --> W2
    W1 --> RD
    W2 --> RD
    W1 --> PG
    W2 --> PG
    W1 --> MV
    W2 --> MV
    W1 --> S3
    W2 --> S3
    PROM -.scrape.-> W1
    PROM -.scrape.-> W2
```

> **实测基线声明**：当前已压测验证的是单机 2 Worker + Redis 7（详见 [`W14C_MULTIWORKER_REDIS_BENCHMARK.md`](./W14C_MULTIWORKER_REDIS_BENCHMARK.md)）。多机 K8s/Patroni/Milvus Cluster 属于推荐生产拓扑，上线前须在目标客户基础设施完成故障演练。

---

## 2. 备份恢复与 RPO/RTO 演练规程

### 2.1 数据分级与目标 RPO / RTO

| 数据资产 | 存储位置 | 备份方式 | 目标 RPO | 目标 RTO | 可重建性 |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **PostgreSQL 权威数据**（`raw_documents`、`parsed_blocks`、`material_properties`、`research_projects`、`document_upload_jobs`、`answer_feedback`、`milvus_sync_outbox`） | PG16 | 每日全量 `pg_dump -Fc` +（生产 HA）连续 WAL 归档 / PITR | ≤ 24 h（`pg_dump` 基线）<br>≤ 5 min（开启 WAL/PITR） | ≤ 30 min（单机恢复）<br>≤ 10 min（主备切换） | 不可重建，**最高优先级** |
| **Milvus 向量索引** | Milvus + MinIO + Etcd | 周期快照（`milvus-backup`）或从 PG 权威源重建 | ≤ 24 h（或随 Outbox 准实时） | ≤ 60 min（全量重建） | **可从 PG 全量重建** |
| **原始 PDF / 解析缓存 / 上传暂存** | `parsed_cache_dir` / 对象存储 | 对象存储版本控制 + 异地备份 | ≤ 24 h | ≤ 30 min | 原始 PDF 不可丢；`parsed_cache` 可重解析 |
| **LLM 磁盘缓存** | `llm_cache_dir` | 可选备份（非核心状态） | 允许丢失 | 0（自动回源填充） | **完全可重建** |
| **审计日志** | `audit.jsonl` / `audit.<pid>.jsonl` | 日志平台实时归档（≥180 天留存） | ≤ 1 min | — | 合规留证，只追加不覆盖 |

### 2.2 冻结 `polymer_kb` 防误写守卫

- `config.py` 中 `frozen_v1_db_names` 默认包含 `("polymer_kb",)`；
- 在非显式管理员放行下，所有写接口（导入、克隆、审核、上传、删除）以及后台 reaper/outbox sync 均对冻结库执行 **Fail-Closed 阻断（`409 FROZEN_V1_WRITE_BLOCKED`）**；
- 备份恢复演练**必须恢复到独立临时数据库**（例如 `polymer_kb_restore_drill`），**严禁**直接覆盖冻结 `polymer_kb` 或线上运行库。

### 2.3 使用 `scripts/backup_pg_milvus.ps1` 执行备份与演练

脚本默认输出至 **`D:\polymer-kb-backups`**，内置加强版安全护栏（拦截 `C:\`、`c:rel`、`\\?\C:\...`、`\\.\C:\...`、`\\localhost\C$`、`\\127.0.0.1\C$` 以及任何解析根指向 `C:` 或 `\C$` 的路径），不打印任何数据库密码。每次备份执行以下闭环步骤：
1. 容器内执行 `pg_dump -Fc` 并复制至宿主机非 C 盘目录；
2. 清理临时文件前自动执行 `pg_restore --list` 校验归档完整性并统计 TOC 条目数，失败直接报错（结果写入 `manifest.json` 的 `pg_restore_verified` 与 `pg_restore_toc_entries`）；
3. 可选通过 `-ParsedCacheDir` 生成无密钥 `cache_inventory.json`（文件数、总字节与 SHA-256 清单），勾选 `-IncludeParsedCache` 时同步镜像复制至 `<run_dir>\parsed_cache` 并写入 `SHA256SUMS.txt`；
4. 在 `manifest.json` 中记录 Milvus 重建/对账命令（含 `--collection-name`），并按 `-RetainCount` 自动轮转旧备份。

```powershell
# 1. 零副作用演练（验证参数、pg_restore --list 计划与缓存清单计划）
.\scripts\backup_pg_milvus.ps1 -DryRun

# 2. 实际执行备份（默认集合为 polymer_knowledge_chunks_stress100_v2，保留最近 14 份）
.\scripts\backup_pg_milvus.ps1 `
  -TargetDir "D:\polymer-kb-backups" `
  -Database "polymer_kb_stress100" `
  -PgContainer "polymer-kb-postgres" `
  -MilvusCollection "polymer_knowledge_chunks_stress100_v2" `
  -ParsedCacheDir "D:\codeSpace\BigModel\polymer-kb\data\parsed_cache" `
  -IncludeParsedCache `
  -RetainCount 14
```

### 2.4 恢复与一致性校验步骤（每季度至少演练 1 次）

1. **校验备份完整性**：核对 `SHA256SUMS.txt` 与 `.dump`（及可选 `cache_inventory.json` / `parsed_cache/*`）实际 SHA-256 哈希一致，确认 `manifest.json` 中 `pg_restore_verified: true` 且 `pg_restore_toc_entries > 0`。
2. **恢复 PostgreSQL 到新库**：
   ```powershell
   docker exec polymer-kb-postgres psql -U polymer -d postgres -c "CREATE DATABASE polymer_kb_restore_drill;"
   docker cp D:\polymer-kb-backups\<run_dir>\<dump_file> polymer-kb-postgres:/tmp/restore.dump
   docker exec polymer-kb-postgres pg_restore -U polymer -d polymer_kb_restore_drill --no-owner --no-privileges /tmp/restore.dump
   docker exec polymer-kb-postgres rm -f /tmp/restore.dump
   ```
3. **执行增量迁移检查**：`polymer-kb db migrate --db-name polymer_kb_restore_drill`（确认 schema 版本与代码匹配）。
4. **重建 Milvus 向量索引（蓝绿 Alias 零停机）**：
   使用 `scripts/rebuild_v2_index.py --pg-db polymer_kb_restore_drill --collection <target_collection>` 将恢复后的 PG 块向量写入新集合，通过基准抽检后原子切换 Collection Alias（避免直接删除旧集合）。
5. **双向对账与修复**：
   ```powershell
   polymer-kb sync reconcile --db-name polymer_kb_restore_drill --collection-name <target_collection> --check --json
   # 若存在差异（total_diff > 0），先排水 Outbox 再执行修复：
   polymer-kb sync worker --db-name polymer_kb_restore_drill --collection-name <target_collection> --drain
   polymer-kb sync reconcile --db-name polymer_kb_restore_drill --collection-name <target_collection> --repair
   ```
6. **冒烟验收**：对恢复库启动临时网关，核对 `GET /readyz` 返回 `200` 且 `status=ready`，抽查 Mode A 与 Mode B 各 1 条已知基线查询。

### 2.5 DR 演练实测记录

已于 `2026-12-26T03:52:21Z` 在隔离临时库 `polymer_kb_dr_drill_tmp` 完成完整备份 → `pg_restore --list` → 异库恢复 → 核心表行数核对 → 临时库销毁 → 双库静默 `reconcile --check` 闭环实测：

| 演练日期 (UTC) | 源库 / 目标集合 | Dump 字节 / TOC 条目数 | `pg_restore --list` | 备份耗时 / 异库恢复耗时 (RTO 实测) | `reconcile --check` `total_diff` | 执行人 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `2026-12-26T03:52:21Z` | `polymer_kb_stress100` / `polymer_knowledge_chunks_stress100_v2` | `5,895,393 bytes` (`5.62 MiB`) / `157` TOC | `PASS` | 备份 `8.45 s` / 恢复 `4.54 s` | 冻结 `v1`: `0` (`1,055+22`)；活库 `stress100_v2`: `0` (`20,387+253`) | 主脑实跑演练 |

- **备份产物**：`D:\polymer-kb-backups\polymer-kb-backup-polymer_kb_stress100-20261226T035221Z\polymer_kb_stress100_20261226T035221Z.dump`
- **Dump SHA-256**：`4c5cd4096b551b11a009eb8cd224db98b8805851e8d3fa22f6e4277e317690f4`
- **`parsed_cache` 清单**：`4,118` 文件（`1,130,858,366 bytes`），`cache_inventory.json` SHA-256：`07accd753d1f3fe80e8fc0e5814d84f3f651cddc1fefb5c8278283cbbe93fe7a`
- **隔离恢复校验**：恢复命令 `pg_restore --no-owner --no-privileges --exit-on-error` 至临时库 `polymer_kb_dr_drill_tmp`（实测 RTO **`4.54 s`**），6 张核心表行数 100% 精确一致：`raw_documents=107`、`parsed_blocks=19,419`、`material_properties=1,976`、`review_queue=2,479`、`milvus_sync_outbox=39,334`、`schema_migrations=9`；校验完成后已立即销毁临时库。

---

## 3. 容量规划（Sizing）与多 Worker 资源公式

### 3.1 网关内存与多 Worker 基线

- `docker-compose.gateway.yml` 默认将网关容器内存上限设为 **`mem_limit: "2g"`**（单容器 1 Worker 基线常驻约 250–450 MB，PDFium 单页渲染/解析峰值与多 Worker 并发会显著抬高内存）；
- 经验公式：
  ```text
  Container_Memory_Limit >= 300 MB + (workers * 450 MB) + PDFium_Peak_Overhead
  ```
  - `workers = 1`：`mem_limit: "2g"`（充足）；
  - `workers = 2`：`mem_limit: "2g"` 为紧平衡，若开启在线 PDF 上传/页面渲染建议调至 `3g–4g`；
  - `workers = 4`：建议 `4g–6g`。

### 3.2 PostgreSQL 连接数防打爆公式（关键红线）

`src/polymer_kb/config.py` 默认 `PG_POOL_MAX_SIZE = 16`。PostgreSQL 16 官方默认 `max_connections = 100`。若盲目拉高 Worker 数，将直接打爆数据库连接上限：

```text
workers * PG_POOL_MAX_SIZE + admin_headroom < pg_max_connections
```

其中 `admin_headroom` 至少预留 `15–20`（用于 DBA 排查、`pg_dump`、`reconcile`、健康探针与后台任务）。

| 网关 Worker 总数（含多副本） | `PG_POOL_MAX_SIZE` 建议 | 计算占用（含 20 预留） | 是否安全（PG 默认 100） |
| :---: | :---: | :---: | :---: |
| 1–4 | `16`（默认） | `16–64 + 20 = 36–84` | ✅ 安全 |
| **≥ 7（默认池大小）** | `16` | **`>= 112 + 20 = 132`** | ❌ **直接打爆 PG16 默认 100 连接！** |
| 6–8 | 调降至 `8–10` | `48–80 + 20 = 68–100` | ✅ 安全（或同步上调 PG `max_connections=200` / 部署 PgBouncer） |
| ≥ 12 | `6–8` + **PgBouncer（Transaction 模式）** | 集中复用 | ✅ 推荐 HA 方案 |

### 3.3 并发、PDFium 与磁盘缓存配额

- **LLM 并发槽**：`GATEWAY_MAX_CONCURRENT_LLM`（默认 `12`）与 `GATEWAY_MAX_QUEUE_DEPTH`（默认 `64`）按**单 Worker**生效；多 Worker 时总上游并发上限 = `workers * GATEWAY_MAX_CONCURRENT_LLM`，需防止触发云端 RPM/TPM 429 限流。
- **PDFium / 上传线程**：在线 PDF 上传默认单文件上限 **30 MiB**，建议配合 `GATEWAY_LIMIT_CONCURRENCY` 与独立内存余量避免 OOM。
- **磁盘缓存与清理**：
  - `LLM_CACHE_MAX_MB`（默认 `500` MB）与 `LLM_CACHE_TTL_DAYS`（默认 `30` 天）；
  - 定期执行内置 GC 命令防止磁盘打满：
    ```powershell
    polymer-kb cache-gc --dry-run
    polymer-kb cache-gc
    ```
  - 审计日志默认单文件轮转上限 `GATEWAY_AUDIT_LOG_MAX_BYTES = 10485760`（10 MiB）× `GATEWAY_AUDIT_LOG_BACKUP_COUNT = 5`（单进程约 60 MiB；多 Worker 开启 `GATEWAY_AUDIT_LOG_PER_WORKER=true` 时乘以 Worker 数）。

---

## 4. 监控告警与 SLO/SLI 指标体系

### 4.1 推荐 SLO / SLI 目标（内部研发知识平台建议值）

| SLI 指标 | 定义 / Prometheus 表达式 | 建议 SLO |
| :--- | :--- | :---: |
| **网关可用性** | 非 5xx 请求占比（`/healthz`、`/api/v1/*`） | ≥ 99.5% / 月 |
| **核心 API 延迟（非 SSE）** | `polymer_kb_http_request_duration_seconds` 分路由 P95（Mode A `< 500 ms`，常规检索 `< 5 s`） | P95 ≤ 5.0 s |
| **流式回答时长** | `polymer_kb_sse_stream_duration_seconds`（与普通 HTTP 直方图隔离，避免污染 API P95） | 首包 TTFB 监控 + 超时 ≤ 300 s |
| **数据一致性** | `polymer_kb_outbox_events{status="failed"} == 0` 且 `reconcile --check` `total_diff == 0` | 99.9% 时间窗零死信 |
| **上游弹性** | `polymer_kb_circuit_breaker_state{state="open"} == 0` | 告警触发 5 分钟内响应 |

### 4.2 真实 Prometheus 指标清单（对齐 `src/polymer_kb/api/metrics.py`）

网关暴露 `GET /metrics`（`text/plain; version=0.0.4`），受管理员角色或独立 **`X-Metrics-Token`（`GATEWAY_METRICS_TOKEN`）** 保护，并在 Caddy/Nginx 反代层限制仅允许私网/回环抓取：

| 指标名 | 类型 | 关键标签 | 说明 |
| :--- | :--- | :--- | :--- |
| `polymer_kb_http_requests_total` | counter | `method`, `path_group`, `status_class` | 全量 HTTP 请求计数 |
| `polymer_kb_http_request_duration_seconds` | histogram | `method`, `path_group`, `le` | 非 SSE 接口耗时分布 |
| `polymer_kb_sse_stream_duration_seconds` | histogram | `method`, `path_group`, `le` | SSE 长流式接口生命周期耗时 |
| `polymer_kb_llm_queue_wait_seconds` | histogram | `le` | 等待 LLM 并发槽耗时 |
| `polymer_kb_llm_active_slots` | gauge | — | 当前占用的 LLM 并发槽数量 |
| `polymer_kb_llm_queue_rejected_total` | counter | — | 队列溢出或超时拒绝总数 |
| `polymer_kb_rate_limited_total` | counter | `path_group` | 触发令牌桶限流（429）次数 |
| `polymer_kb_tokens_total` | counter | `endpoint`, `token_type` | DashScope Token 用量累计 |
| `polymer_kb_estimated_cost_rmb_total` | counter | `endpoint` | 估算成本（RMB，默认 `qwen-plus` 指示单价） |
| `polymer_kb_errors_total` | counter | `code` | 按业务/网关错误码分类累计 |
| `polymer_kb_milvus_search_duration_seconds` | histogram | `operation`, `le` | Milvus 搜索耗时分布 |
| `polymer_kb_milvus_errors_total` | counter | `operation`, `error_type` | Milvus 搜索错误累计 |
| `polymer_kb_pg_pool_connections` | gauge | `state` (`active`/`idle`/`max_size`) | PostgreSQL 连接池实时水位 |
| `polymer_kb_pg_pool_events_total` | counter | `event` (`created`/`reused`/`discarded`) | 连接池生命周期事件 |
| `polymer_kb_upload_queue_jobs` | gauge | `state` (`active`/`reserved`/`stale`) | 文档上传队列状态（5s TTL 缓存刷新） |
| `polymer_kb_outbox_events` | gauge | `status` (`pending`/`failed`) | Milvus 同步 Outbox 状态（冻结库跳过查询） |
| `polymer_kb_circuit_breaker_state` | gauge | `endpoint`, `state` (`closed`/`half_open`/`open`) | 上游熔断器状态（1=当前激活） |
| `polymer_kb_redis_fallback_active` | gauge | `limiter` | Redis 限流器是否处于本地内存降级模式（1=降级） |

配套告警规则文件位于 [`../deploy/prometheus_alerts.yml`](../deploy/prometheus_alerts.yml)，上线前可使用 `promtool check rules deploy/prometheus_alerts.yml` 校验。

---

## 5. 故障排查与值班 SOP

### 5.1 Outbox `status='failed'` 死信排查与重放

当 `PolymerKBOutboxFailedEvents` 告警触发（`polymer_kb_outbox_events{status="failed"} > 0`）：

1. **查看失败事件详情**（只读，列名对齐 `sql/001_init_schema.sql`）：
   > 说明：`sql/001_init_schema.sql` 未对 `milvus_sync_outbox.status` 施加 `CHECK` 约束（仅有 `chk_outbox_chunk_kind`、`chk_outbox_op_type`、`chk_outbox_retry_count`）；运行时 `src/polymer_kb/sync/worker.py` 实际写入的状态值为 `'pending'`、`'done'`、`'failed'`。
   ```sql
   SELECT seq_id, chunk_kind, op_type, chunk_id, doc_id, grade_id,
          status, retry_count, last_error, created_at, processed_at
   FROM milvus_sync_outbox
   WHERE status = 'failed'
   ORDER BY created_at DESC, seq_id DESC
   LIMIT 50;
   ```
2. **定位根因**：常见为 Milvus 短暂断连、Embedding 上游 429/超时、或脏文档字段长度超限。先确认 `GET /readyz` 与 Milvus 健康状态。
3. **重放死信并排水**（仅限非冻结库，确认根因已消除后执行）：
   ```sql
   UPDATE milvus_sync_outbox
   SET status = 'pending', retry_count = 0, last_error = NULL, processed_at = NULL
   WHERE status = 'failed' AND seq_id IN (<seq_id_list>);
   ```
   ```powershell
   polymer-kb sync worker --profile stress100 --drain
   ```
4. **对账确认**：
   ```powershell
   polymer-kb sync reconcile --profile stress100 --check --json
   # 若需自动补齐缺口：
   polymer-kb sync reconcile --profile stress100 --repair
   ```

### 5.2 定期对账巡检（`reconcile --check`）

建议通过 CI/Cron/Task Scheduler 每日低峰运行一次 `polymer-kb sync reconcile --profile <target> --check --json`，若 `total_diff > 0` 自动发送值班通知，严禁长期带漂移运行。

### 5.3 上传队列 503 / 僵尸任务排查

- **现象**：`POST /api/v1/documents/upload` 返回 `503` 或 `PolymerKBStaleUploadJobs`（`polymer_kb_upload_queue_jobs{state="stale"} > 0`）告警。
- **排查步骤**：
  1. 查询任务状态：`GET /api/v1/documents/jobs` 或直查 PG `document_upload_jobs` 表（实际列见 `sql/008_document_upload_jobs.sql`：`job_id`、`status`、`file_name`、`scope_tag`、`error`、`worker_id`、`created_at`、`updated_at`、`completed_at`）。
  2. 检查是否触达并发槽上限或上游 MinerU/DashScope 限流超时。
  3. 确认 `GATEWAY_UPLOAD_REAP_INTERVAL_S`（默认 `60.0` 秒，非冻结库生效）未设为 `0`；网关启动及周期回收器会自动回收超时僵尸任务并清理超过 600s 的孤儿 `_uploads/` 目录。
  4. 若为容器异常强杀遗留文件，确认任务已终态后再清理对应 `_uploads/<job_id>`。

### 5.4 Redis 限流降级恢复

- **现象**：`PolymerKBRedisRateLimiterFallback`（`polymer_kb_redis_fallback_active == 1`）。
- **影响**：服务**不中断**，自动退化为单 Worker 进程本地内存令牌桶；但多 Worker 环境下全局限流与 auth-fail 防爆破不再收敛。
- **恢复步骤**：
  1. 检查 `docker compose --profile redis ps` 及 `redis-cli` 连通性（带 `REDISCLI_AUTH` 环境变量，勿将密码写在命令行参数中）。
  2. 核对 `GATEWAY_REDIS_URL` 中密码与服务端 `--requirepass` 一致，且无 ACL/防火墙拦截 `6379`。
  3. Redis 恢复后网关会自动重试切回并置 `polymer_kb_redis_fallback_active` 为 `0`。

### 5.5 熔断器打开与上游异常

- **现象**：`PolymerKBCircuitBreakerOpen`（`polymer_kb_circuit_breaker_state{state="open"} == 1`）。
- **排查步骤**：检查上游配额/余额/网络代理（国内环境注意 `--direct` 避免走异常系统代理）；核对 `GATEWAY_CIRCUIT_BREAKER_THRESHOLD`（默认 `5`）与 `GATEWAY_CIRCUIT_BREAKER_RESET_S`（默认 `30.0`）。等待半开窗口（`half_open`）探针自动恢复。

### 5.6 多 Worker 审计日志聚合

- 多 Worker 启动时建议设置 `GATEWAY_AUDIT_LOG_PER_WORKER=true`，日志自动按 PID 切分为 `audit.<pid>.jsonl`（避免多进程并发写同一 `RotatingFileHandler` 文件导致轮转竞态与截断）；
- 使用 Fluent Bit / Vector / Filebeat 通配采集 `data/logs/audit*.jsonl`，按 `request_id` 串联全链路；所有记录在落盘前已执行 `redact_secrets()` 脱敏。

---

## 6. 数据合规、LLM 出域治理与内网 GPU 私有化迁移路径

### 6.1 默认云端模式数据出域披露（如实告知）

在默认云端 API 模式下，系统将向以下外部服务发起 HTTPS 请求，采购与合规评审须明确评估敏感数据等级：

| 外部服务 | 默认端点 | 可能出域的数据范围 | 触发场景 |
| :--- | :--- | :--- | :--- |
| **阿里云百炼（DashScope）** | `https://dashscope.aliyuncs.com/...` | 用户查询文本、改写后的检索词、召回的候选文本块与表格摘要、核验阶段草稿、入库抽取时的 PDF 分块文本 | 嵌入（Embedding）、精排（Rerank）、查询改写、答案合成/核验、文档结构化抽取 |
| **MinerU 云端解析 API** | `https://mineru.net/api/v4` | 上传的原始 PDF 文件内容（仅在启用在线/批量 PDF 解析且未配置本地解析端点时） | 新 PDF 文档解析入库 |

> **Mode A 硬门控零 LLM 特性**：已结构化入库的物性筛选/查表（Mode A）在确定性解析命中时，**0 次调用外部聊天/嵌入/精排 API**，数据完全停留在内网 PostgreSQL 中。

### 6.2 租户隔离、缓存隔离与密钥脱敏边界

- **作用域强隔离**：所有查询、目录、证据、反馈、工作台与上传接口均经服务端强制校验 `caller_scope_filter`（如 `public`、`project:<code>`）。请求中携带 `*` 或 NUL 字节直接 `403/422`；未授权资源统一返回 `404` 防止存在性探测。
- **LLM 缓存分租户**：可通过 `LLM_CACHE_TENANT_PREFIX`（正则 `^[A-Za-z0-9._-]{1,48}$`，防路径穿越）与按 scope/project 的 `scoped_llm_cache` 隔离缓存目录；切勿跨机密级别共享同一明文缓存卷。
- **密钥与口令脱敏**：错误信封、`/readyz` 诊断信息、审计日志与 `backup_pg_milvus.ps1` 均不打印真实 API Key、`PG_PASSWORD`、`MINIO_SECRET_KEY`、`REDIS_PASSWORD` 或 `Bearer` 凭证。

### 6.3 数据留存与清理策略

| 数据/表 | 默认留存建议 | 清理/撤回机制 |
| :--- | :--- | :--- |
| `document_upload_jobs`（上传任务记录） | 90–180 天（依内部合规政策） | 按 `created_at` 定期归档删除终态记录；`_uploads/` 孤儿目录由网关自动回收 |
| `answer_feedback`（用户反馈） | 180–365 天 | 按 `created_at` 定期脱敏归档或清理 |
| **业务文档撤回（软删）** | 立即下架可检索面 | 已交付 `DELETE /api/v1/documents/{doc_id}`（`src/polymer_kb/api/lifecycle.py`）：`reviewer` 与 `admin` 均可执行软退役删除并触发向量下架与 Outbox 同步；仅在开启 `allow_v1_write=True` 写冻结 `v1` 时（`api_key` 模式下）额外要求 `admin`。硬删除须走数据库 DBA 工单并同步清理 `parsed_cache` |
| **审计日志 `audit*.jsonl`** | ≥ 180 天（推荐集中 SIEM 存证） | 本地轮转（`10 MiB × 5`）+ 外部日志平台长期归档 |

### 6.4 内网 GPU 私有化零出域切换路径

对包含未公开配方、核心专利或涉密牌号数据的客户，可切换至**全内网私有化部署（零公网出域）**，详见 [`GPU_PRIVATE_DEPLOYMENT_ROADMAP.md`](./GPU_PRIVATE_DEPLOYMENT_ROADMAP.md)：

- **代码零重构**：`src/polymer_kb/config.py` 已参数化全部模型与端点（`DASHSCOPE_BASE_URL`、`DASHSCOPE_RERANK_URL`、`RERANK_API_FORMAT=openai_compat`、`EMBEDDING_MODEL`、`RERANK_MODEL`、`REWRITE_MODEL`、`ANSWER_MODEL`、`VERIFIER_BASE_URL`、`VERIFIER_API_KEY`、`VERIFIER_MODEL`、`MINERU_API_BASE_URL`、`ALLOW_LOCAL_NO_API_KEY`）。
- **典型切换**：内网部署 vLLM / TEI / Xinference（如 `BGE-M3` + `Qwen3-Reranker` + `Qwen3-14B/32B` + 异构核验模型）及本地 MinerU 服务，仅替换 `.env` 并用 `scripts/rebuild_v2_index.py` 完成蓝绿 Alias 建索引即可。
- **验收红线**：在防火墙阻断公网出口的环境下抓包验证对 `dashscope.aliyuncs.com` 与 `mineru.net` 出站请求数为 **0**。

---

## 7. 上线前安全核对清单（Go-Live Checklist）

- [ ] **生产 Profile 强制启用**：`GATEWAY_DEPLOYMENT_PROFILE=production`（即使绑定 `127.0.0.1` 也不允许绕过强密码与鉴权校验）
- [ ] **强口令与零默认密码**：`PG_PASSWORD`、`MINIO_SECRET_KEY`（及启用 Redis 时的 `REDIS_PASSWORD` / `GATEWAY_REDIS_URL`）均为高熵唯一密钥，无 `polymer_local_dev`/`minioadmin` 等弱口令
- [ ] **认证模式与密钥哈希**：`GATEWAY_AUTH_MODE=api_key`，API Key 配置文件使用 `polymer-kb auth hash-key` 生成 `pbkdf2_sha256`（或 `sha256`）哈希存放，权限 `600`/只读挂载；或完成零依赖 OIDC/JWT（HS256/RS256/JWKS）对接
- [ ] **受信任代理 CIDR 收紧**：`GATEWAY_TRUSTED_PROXIES` 仅填实际反代 IP/CIDR，禁止 `*` 或 `0.0.0.0/0`
- [ ] **探针与指标最小暴露**：配置独立 `GATEWAY_PROBE_TOKEN` / `GATEWAY_PROBE_ALLOW_CIDRS`（`/readyz`）与 `GATEWAY_METRICS_TOKEN`（`/metrics`）；反代层阻断公网访问 `/metrics`
- [ ] **TLS 与安全响应头**：Caddy/Nginx 开启 TLS 1.2/1.3、HSTS、`max_size 35MB` / `client_max_body_size 35m`，关闭 SSE 与 `/mcp` 缓冲
- [ ] **连接池与资源核对**：确认 `workers * PG_POOL_MAX_SIZE + 20 < pg_max_connections`，容器内存 ≥ `300 MB + workers * 450 MB + PDFium_Peak`
- [ ] **Redis 共享收敛（多 Worker 必选）**：`--profile redis` 已启用密码并配置 `GATEWAY_REDIS_URL`，告警 `PolymerKBRedisRateLimiterFallback` 处于静默正常态
- [ ] **告警与值班接入**：`deploy/prometheus_alerts.yml` 通过 `promtool check rules` 校验并接入 Alertmanager/企微/飞书/PagerDuty
- [ ] **备份与恢复演练完成**：`scripts/backup_pg_milvus.ps1` 已落盘非 C 盘目录并通过最近一次异库恢复 + `reconcile --check` 零差异验收
- [ ] **审计与合规评审**：`GATEWAY_AUDIT_LOG_ENABLED=true`（多 Worker 开启 `GATEWAY_AUDIT_LOG_PER_WORKER=true`），已签署默认云端出域告知或完成内网私有化零出域切换
- [ ] **冻结库护栏验证**：确认 `polymer_kb` 位于 `FROZEN_V1_DB_NAMES`，写入尝试返回 `409 FROZEN_V1_WRITE_BLOCKED`
