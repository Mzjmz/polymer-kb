# Dual-Track Real PG + Milvus Load Benchmark Report

> **Run At (UTC)**: `2026-12-29T07:36:09.634845+00:00` | **Track**: `both` | **Target DB**: `polymer_kb_commercial_v2` | **Collection**: `polymer_knowledge_chunks_commercial_v2`

> **Honesty & Methodology Disclosure**:
> - **Track 1** exercises **real local PostgreSQL + real local Milvus + real multi-process Uvicorn**, while replacing only the external DashScope HTTP layer with precomputed 2048-dim vectors and deterministic jitter.
> - **Track 2** exercises the **real DashScope API + real PostgreSQL + real Milvus** at low concurrency with **per-tier isolated empty cache directories** (true cold start per concurrency tier).
> - The historical `544.89 ms` in-process mock ASGI report (`git show 9266519:docs/LOAD_BENCHMARK_REPORT.md`) is **not** comparable to live PG/Milvus/API latency and is listed solely as historical context.

## Safety Guardrails & Environment

| Field | Value |
| --- | --- |
| Read-Only Mode | `True` (PG server-side `default_transaction_read_only=on`: `True`) |
| Target PostgreSQL DB | `polymer_kb_commercial_v2` |
| Target Milvus Collection | `polymer_knowledge_chunks_commercial_v2` |
| Frozen DBs Protected | `['polymer_kb']` |
| `--allow-frozen-readonly` | `False` |

## Track 1: Local Real PG + Milvus + Multi-Worker Saturation

- **Workers Requested / Distinct OS PIDs Observed**: `2` / `2` (verified: `True`, counts: `{'36496': 63, '37516': 97}`)
- **Redis Mode**: `disabled_local` (no --redis-url supplied)
- **Readiness Probe Route**: `/readyz` (actual FastAPI route in `src/polymer_kb/api/app.py`)
- **DashScope Stub**: precomputed vectors `D:\polymer-kb-backups\v1c_bench_vectors.json` (dim=`2048`, fetched=`0`, warmup_cache=`D:\polymer-kb-backups\v1c_embed_warmup_cache`), deterministic jitter=`20.0 ms`
- **`corpus_generations` `EXPLAIN (ANALYZE, FORMAT JSON)`**: execution=`0.118 ms`, planning=`1.887 ms`, total=`2.005 ms`, under_1ms=`True`, nodes=`['Sort', 'Seq Scan']` — Small-table planner choice (Seq Scan + Sort on tiny corpus_generations table).
- **`pg_stat_activity` Peaks (`polymer_kb_commercial_v2`)**: peak_total=`14`, peak_active=`4`, samples=`1183`
- **Post-Run `/metrics` Slot Check**: `polymer_kb_llm_active_slots=0` (covered PIDs=`['36496', '37516']` / expected=`['36496', '37516']`, missing=`[]`, zero verified: `True`)
- **Uvicorn Log**: `D:\polymer-kb-backups\v1c_uvicorn_20261229T073609Z.log`

### Track 1 Concurrency Tiers

| Concurrency | Requests | Worker PIDs | Status Counts | P50 / P95 / P99 / Max (ms) | Throughput (req/s) | Error Rate |
| --- | --- | --- | --- | --- | --- | --- |
| `4` | `40` | `{'36496': 16, '37516': 24}` | `{'200': 40}` | `113.513 / 503.775 / 557.356 / 574.322` | `25.9` | `0.0` |
| `8` | `40` | `{'36496': 13, '37516': 27}` | `{'200': 40}` | `92.524 / 443.653 / 628.03 / 685.989` | `39.72` | `0.0` |
| `16` | `40` | `{'36496': 18, '37516': 22}` | `{'200': 40}` | `170.687 / 545.716 / 661.818 / 698.217` | `46.53` | `0.0` |
| `32` | `40` | `{'36496': 16, '37516': 24}` | `{'200': 40}` | `354.14 / 658.468 / 811.225 / 859.287` | `45.24` | `0.0` |

#### Tier `c=4` Per-Route Breakdown (PIDs: `{'36496': 16, '37516': 24}`)

| Route | Count | Status Counts | P50 / P95 / P99 / Max (ms) |
| --- | --- | --- | --- |
| `Mode_A` | `10` | `{'200': 10}` | `34.692 / 104.935 / 121.514 / 125.659` |
| `Mode_B` | `12` | `{'200': 12}` | `141.468 / 193.274 / 212.905 / 217.813` |
| `Mode_C` | `10` | `{'200': 10}` | `226.358 / 554.746 / 570.407 / 574.322` |
| `T0_healthz` | `4` | `{'200': 4}` | `5.529 / 29.824 / 33.154 / 33.987` |
| `T0_readyz` | `4` | `{'200': 4}` | `23.48 / 34.561 / 35.988 / 36.345` |

#### Tier `c=8` Per-Route Breakdown (PIDs: `{'36496': 13, '37516': 27}`)

| Route | Count | Status Counts | P50 / P95 / P99 / Max (ms) |
| --- | --- | --- | --- |
| `Mode_A` | `10` | `{'200': 10}` | `47.577 / 81.661 / 83.744 / 84.265` |
| `Mode_B` | `12` | `{'200': 12}` | `188.888 / 272.125 / 284.891 / 288.082` |
| `Mode_C` | `10` | `{'200': 10}` | `226.217 / 619.113 / 672.614 / 685.989` |
| `T0_healthz` | `4` | `{'200': 4}` | `26.829 / 31.572 / 31.956 / 32.052` |
| `T0_readyz` | `4` | `{'200': 4}` | `32.585 / 44.559 / 44.585 / 44.591` |

#### Tier `c=16` Per-Route Breakdown (PIDs: `{'36496': 18, '37516': 22}`)

| Route | Count | Status Counts | P50 / P95 / P99 / Max (ms) |
| --- | --- | --- | --- |
| `Mode_A` | `10` | `{'200': 10}` | `88.797 / 139.53 / 145.632 / 147.157` |
| `Mode_B` | `12` | `{'200': 12}` | `252.256 / 397.128 / 441.0 / 451.968` |
| `Mode_C` | `10` | `{'200': 10}` | `297.661 / 656.218 / 689.818 / 698.217` |
| `T0_healthz` | `4` | `{'200': 4}` | `66.559 / 92.264 / 92.714 / 92.826` |
| `T0_readyz` | `4` | `{'200': 4}` | `76.466 / 113.638 / 117.569 / 118.552` |

#### Tier `c=32` Per-Route Breakdown (PIDs: `{'36496': 16, '37516': 24}`)

| Route | Count | Status Counts | P50 / P95 / P99 / Max (ms) |
| --- | --- | --- | --- |
| `Mode_A` | `10` | `{'200': 10}` | `308.332 / 532.746 / 536.725 / 537.719` |
| `Mode_B` | `12` | `{'200': 12}` | `485.68 / 680.514 / 724.944 / 736.051` |
| `Mode_C` | `10` | `{'200': 10}` | `462.493 / 767.081 / 840.846 / 859.287` |
| `T0_healthz` | `4` | `{'200': 4}` | `129.322 / 389.554 / 422.52 / 430.761` |
| `T0_readyz` | `4` | `{'200': 4}` | `294.966 / 428.942 / 434.314 / 435.657` |

## Track 2: Real DashScope API Cold-Start Smoke Test

- **Per-Tier Isolated Empty Cache Dirs**: `['D:\\polymer-kb-backups\\v1c_smoke_cache_20261229T073609Z_c1', 'D:\\polymer-kb-backups\\v1c_smoke_cache_20261229T073609Z_c2']`
- **Live API Calls**: `44` (usage observer: `32`) | **Cache Hits**: `0` | **Cache Hit Rate**: `0.0`
- **Abstained Count**: `4` | **Failure Count / Rate**: `0` / `0.0`
- **Overall E2E Latency (ms)**: P50=`4280.244`, P95=`9807.072`, Max=`10045.052`
- **Circuit Breaker Snapshots**: `[{'name': 'bilingual-rewriter', 'state': 'closed', 'consecutive_failures': 0}, {'name': 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'state': 'closed', 'consecutive_failures': 0}, {'name': 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'state': 'closed', 'consecutive_failures': 0}, {'name': 'query-planner', 'state': 'closed', 'consecutive_failures': 0}]` (no consecutive failures)

| Concurrency | Requests | Status Counts | Abstained | Live / Hits (Rate) | Files Written | P50 / P95 / Max (ms) | Error Rate |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `1` | `6` | `{'200': 6}` | `2` | `19 / 0 (0.0)` | `19` | `2649.304 / 8682.044 / 9612.362` | `0.0` |
| `2` | `6` | `{'200': 6}` | `2` | `25 / 0 (0.0)` | `25` | `5664.519 / 9221.733 / 10045.052` | `0.0` |

## Historical Mock Baseline (Comparison Only)

- **Source**: `git show 9266519:docs/LOAD_BENCHMARK_REPORT.md` (`scripts/bench_gateway_load.py`, run at `2026-12-25T04:26:12.452827+00:00`)
- **Total Duration**: `544.89 ms` (in-process mocked ASGI + in-memory DB stub)
- **Note**: Historical in-process ASGI benchmark using httpx.ASGITransport with mocked upstream LLM transports and in-memory DB stubs; retained solely for comparison.
