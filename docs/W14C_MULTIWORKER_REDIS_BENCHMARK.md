# Wave 14-C Multi-Worker + Redis Benchmark Report

- Timestamp (UTC): `2026-12-25T14:33:13.988017+00:00`
- Workers requested: `2` (observed distinct PIDs: `2`)
- Concurrency: `30`

## 1. Worker PID Distribution
- PID counts: `{'36672': 18, '41072': 12}`
- HTTP statuses: `{'200': 30}`
- Wall time: `280.202 ms`

## 2. Shared Redis Rate Limiting Convergence
- Configured burst: `10`
- HTTP statuses: `{'200': 10, '429': 20}`
- `Retry-After` on 429: `20`
- PID counts: `{'41072': 23, '36672': 7}`
- Latency: P50=`163.146 ms`, P95=`261.329 ms`, P99=`268.618 ms`, max=`268.618 ms`

## 3. Probes & Prometheus Metrics (pre-flood)
- `/readyz` unauthenticated: `401`
- `/readyz` with `X-Probe-Token`: `200`
- `/metrics` with reader key: `403`
- `/metrics` with `X-Metrics-Token`: `200`
- Per-route HTTP duration histogram present: `True`
- Upload queue gauge present: `True`

## 4. Shared Redis Auth-Fail Throttling & Anti-Flood Survivability
- Configured RPM: `10`, sent: `20`
- HTTP statuses: `{'401': 10, '429': 10}`
- `/readyz` with `X-Probe-Token` under IP ban: `200`
- `/metrics` with `X-Metrics-Token` under IP ban: `200`
