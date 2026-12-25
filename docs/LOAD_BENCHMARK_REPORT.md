# Gateway Concurrency & Saturation Load Benchmark Report

> **Overall Verdict**: `PASS` | **Mode**: `full` | **Run At (UTC)**: `2026-12-25T04:26:12.452827+00:00` | **Total Duration**: `544.89 ms`

> **Scope Disclosure**: This report records **in-process single-node ASGI benchmark** results executed via `httpx.ASGITransport(app=app)` with mocked upstream LLM transports and in-memory DB stubs (zero external network, zero paid API calls). It validates gateway governance, concurrency caps, backpressure, circuit-breaker behavior, and PDFium lock safety — **not** multi-node distributed production throughput.

## Environment

| Field | Value |
| --- | --- |
| Platform | `Windows-10-10.0.19045-SP0` |
| Python | `3.12.1` |
| Logical CPUs | `24` |
| Leaked LLM Slots | `0` |
| Circuit Breaker Open in `/metrics` | `True` |
| PDFium All 200 | `True` |

## Scenario Summary

| # | Scenario | Status | Core Result | P50 / P95 / Max (ms) | Throughput |
| --- | --- | --- | --- | --- | --- |
| 1 | Bounded LLM Queue & 429 Saturation | `PASS` | `200=12`, `429=12`, `slots_after=0` | `32.852 / 143.265 / 144.24` | `141.29 req/s` |
| 2 | Feedback Queue Isolation & Rate Limit | `PASS` | `fb_201=8` (during LLM hold), `rl=2x201/3x429` | `8.606 / 19.941 / 24.483` | `N/A` |
| 3 | Circuit Breaker Trip & `/metrics` | `PASS` | `upstream_calls=3`, `fast_fail=10`, `open_metric=True` | `0.116 / 0.21 / 0.228` | `N/A` |
| 4 | Concurrent PDFium Render (`_PDFIUM_LOCK`) | `PASS` | `all_200=True`, `png_bytes=788`, `no_store=True` | `49.456 / 60.268 / 64.75` | `122.6 req/s` |

## Detailed Results

### 1. Bounded LLM Queue & 429 Backpressure Saturation

- **Config**: `total=24`, `max_concurrent_llm=4`, `max_queue_depth=8`, `llm_queue_timeout_s=0.15`, simulated upstream latency `40.0 ms`.
- **Status Distribution**: `{"200": 12, "429": 12}`
- **200 Latency (ms)**: P50 `104.303`, P95 `143.812`, Max `144.24`
- **429 Latency (ms)**: P50 `1.016`, P95 `1.18`, Max `1.323`
- **Wall Time / Throughput**: `169.86 ms` / `141.29 req/s`
- **Post-Run Leak Check**: `polymer_kb_llm_active_slots=0`, `internal_queue_waiters=0`, `polymer_kb_llm_queue_rejected_total=12`
- **Observability Note**: metrics.py exports polymer_kb_llm_active_slots (not polymer_kb_llm_in_flight) and does not export polymer_kb_llm_queue_depth; waiter count verified via GatewayGovernanceMiddleware._queue_states.

### 2. Write-Endpoint Queue Isolation & Independent Rate Limiting

- **Config**: `4` slow (`120.0 ms`) `POST /api/v1/answer` calls holding all LLM slots while `8` concurrent `POST /api/v1/feedback` requests execute.
- **Feedback Latency (ms)**: P50 `8.606`, P95 `19.941`, Max `24.483` (wall `24.93 ms`; slow LLM requests still running after feedback finished: `4/4`).
- **Slow LLM Latency (ms)**: P50 `124.168`, P95 `126.294`, Max `126.586`
- **Independent Rate Limit**: `rate_per_min=60`, `burst=2`, statuses `[201, 201, 429, 429, 429]`, `polymer_kb_rate_limited_total{path_group="/api/v1/feedback"}=3`.
- **Post-Run Leak Check**: `polymer_kb_llm_active_slots=0`

### 3. Upstream Circuit Breaker Trip & `/metrics` Observability

- **Config**: `threshold=3`, `reset_timeout_s=30.0`, failure sequence `[503, 429, 503]`, `post_trip_calls=10`.
- **Upstream HTTP Calls Executed**: `3` (zero extra calls after trip)
- **Pre-Trip Failure Latency (ms)**: P50 `4.939`, P95 `5.185`, Max `5.213`
- **Post-Trip Fast-Fail Latency (ms)**: P50 `0.116`, P95 `0.21`, Max `0.228`
- **`/metrics` Sample**: `polymer_kb_circuit_breaker_state{endpoint="bench-dashscope-upstream",state="open"} 1`

### 4. Concurrent PDFium Single-Page Render (`_PDFIUM_LOCK`)

- **Config**: `concurrency=8`, `scale=1.0`, `page_size_pt=200x280`.
- **Integrity**: `all_200=True`, `all_valid_png=True`, `all_private_no_store=True`, `png_bytes=788`.
- **Latency (ms)**: P50 `49.456`, P95 `60.268`, Max `64.75` (wall `65.25 ms`, throughput `122.6 req/s`).

## Reproduction Command

```powershell
$env:OPENBLAS_NUM_THREADS=1; $env:OMP_NUM_THREADS=1; $env:MKL_NUM_THREADS=1; .\.venv\Scripts\python.exe scripts/bench_gateway_load.py --write-markdown docs/LOAD_BENCHMARK_REPORT.md
```
