"""Offline unit tests for scripts/bench_real_pg_milvus_load.py."""

from __future__ import annotations

import importlib.util
import json
import math
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "bench_real_pg_milvus_load.py"


def _load_bench_module() -> Any:
    spec = importlib.util.spec_from_file_location("bench_real_pg_milvus_load", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_dry_run_outputs_plan_without_side_effects(capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_bench_module()
    rc = mod.main(["--dry-run", "--track", "both", "--concurrencies", "4,8,16,32"])
    assert rc == 0
    captured = capsys.readouterr()
    plan = json.loads(captured.out)
    assert plan["dry_run"] is True
    assert plan["track"] == "both"
    assert plan["safety_guardrails"]["read_only_mode"] is True
    assert plan["safety_guardrails"]["pg_readonly_enforced"] is True
    assert plan["safety_guardrails"]["target_pg_db"] == "polymer_kb_commercial_v2"
    assert plan["safety_guardrails"]["target_collection"] == "polymer_knowledge_chunks_commercial_v2"
    assert plan["track1_plan"]["enabled"] is True
    assert plan["track1_plan"]["workers"] == 2
    assert plan["track1_plan"]["concurrencies"] == [4, 8, 16, 32]
    assert plan["track1_plan"]["redis_mode"] == "disabled_local"
    assert plan["track2_plan"]["enabled"] is True
    assert len(plan["track2_plan"]["tier_cache_dirs"]) == 2
    assert plan["track2_plan"]["tier_cache_dirs"][0].endswith("_c1")
    assert plan["track2_plan"]["tier_cache_dirs"][1].endswith("_c2")
    assert plan["track2_plan"]["smoke_cache_dir"].startswith(r"D:\polymer-kb-backups")
    assert plan["outputs"]["output_json"] == r"D:\polymer-kb-backups\v1c_real_load_bench.json"
    assert plan["query_set"]["total_queries"] == 12
    assert plan["query_set"]["mode_counts"] == {"A": 4, "B": 4, "C": 4}
    assert plan["query_set"]["readiness_route"] == "/readyz"
    assert plan["historical_mock_comparison"]["report"] == "git show 9266519:docs/LOAD_BENCHMARK_REPORT.md"


@pytest.mark.parametrize(
    "bad_db",
    [
        "polymer_kb",
        "POLYMER_KB",
        "/polymer_kb",
        "polymer_kb?sslmode=disable",
        "polymer_kb#frag",
        "postgresql://u:p@localhost:5432/polymer_kb",
        "postgresql://u:p@localhost:5432/polymer_kb_commercial_v2?dbname=polymer_kb",
        "polymer_kb_commercial_v2/../polymer_kb",
        "polymer%5Fkb",
        "polymer kb",
        "",
    ],
)
def test_frozen_db_and_bypass_attempts_rejected(bad_db: str) -> None:
    mod = _load_bench_module()
    with pytest.raises(ValueError):
        mod.validate_target_db(bad_db)


def test_frozen_db_allowed_only_with_explicit_flag(
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_bench_module()
    rc_block = mod.main(["--dry-run", "--pg-db", "polymer_kb"])
    assert rc_block == 2
    err = json.loads(capsys.readouterr().err)
    assert "polymer_kb" in err["error"]

    assert mod.validate_target_db("polymer_kb", allow_frozen_readonly=True) == "polymer_kb"
    rc_allow = mod.main(["--dry-run", "--pg-db", "polymer_kb", "--allow-frozen-readonly"])
    assert rc_allow == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["safety_guardrails"]["target_pg_db"] == "polymer_kb"
    assert plan["safety_guardrails"]["allow_frozen_readonly"] is True


def test_append_readonly_dsn_option() -> None:
    mod = _load_bench_module()
    out1 = mod.append_readonly_dsn_option("postgresql://u:p@127.0.0.1:5432/polymer_kb_commercial_v2")
    assert "default_transaction_read_only%3Don" in out1

    out2 = mod.append_readonly_dsn_option(
        "postgresql://u:p@127.0.0.1:5432/polymer_kb_commercial_v2?sslmode=disable"
    )
    assert "sslmode=disable" in out2
    assert "default_transaction_read_only%3Don" in out2

    out3 = mod.append_readonly_dsn_option(
        "postgresql://u:p@127.0.0.1:5432/db?options=-c%20statement_timeout%3D5000"
    )
    assert "statement_timeout%3D5000" in out3
    assert "default_transaction_read_only%3Don" in out3


def test_probe_redis_handles_empty_invalid_tls_and_acl() -> None:
    mod = _load_bench_module()
    assert mod.probe_redis(None)[0] == "disabled_local"
    assert mod.probe_redis("http://localhost:6379")[0] == "disabled_local"

    auth_cmd = mod._build_resp_auth_command("alice", "s3cr@t")
    assert auth_cmd is not None
    assert b"*3\r\n$4\r\nAUTH\r\n$5\r\nalice\r\n$6\r\ns3cr@t\r\n" == auth_cmd

    fake_sock = MagicMock()
    fake_sock.__enter__.return_value = fake_sock
    fake_sock.recv.side_effect = [b"+OK\r\n", b"+PONG\r\n"]
    fake_ssl_ctx = MagicMock()
    fake_ssl_ctx.wrap_socket.return_value = fake_sock

    with (
        patch.object(mod.socket, "create_connection", return_value=fake_sock),
        patch.object(mod.ssl, "create_default_context", return_value=fake_ssl_ctx),
    ):
        mode, detail = mod.probe_redis("rediss://alice:p%40ss@redis.example.com:6380/0")
    assert mode == "enabled_external"
    assert "TLS" in detail
    fake_ssl_ctx.wrap_socket.assert_called_once()
    sent_auth = fake_sock.sendall.call_args_list[0].args[0]
    assert b"alice" in sent_auth and b"p@ss" in sent_auth


def test_workload_and_smoke_query_builders() -> None:
    mod = _load_bench_module()
    queries = mod.build_benchmark_queries()
    wl = mod._build_mixed_tier_workload(queries, 40)
    assert len(wl) == 40
    labels = {item["route_label"] for item in wl}
    assert labels == {"T0_healthz", "T0_readyz", "Mode_A", "Mode_B", "Mode_C"}
    assert sum(1 for item in wl if item["path"] == "/readyz") == 4

    smoke = mod._select_smoke_queries(queries, count=6)
    assert len(smoke) == 6
    assert [q["mode"] for q in smoke] == ["A", "B", "C", "A", "B", "C"]


def test_terminate_process_tree_fallback() -> None:
    mod = _load_bench_module()
    proc = MagicMock()
    proc.pid = 99999
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="uvicorn", timeout=6.0), 0]
    with patch.object(mod.subprocess, "run") as mock_run:
        mod._terminate_process_tree(proc)
    proc.kill.assert_called_once()
    if mod.os.name == "nt":
        mock_run.assert_called_once()


def test_metrics_post_check_requires_all_observed_worker_pids() -> None:
    mod = _load_bench_module()
    partial = mod.evaluate_metrics_post_check(
        [
            {"worker_pid": "41128", "status_code": 200, "active_slots": 0},
            {"worker_pid": "41128", "status_code": 200, "active_slots": 0},
        ],
        expected_worker_pids=["30728", "41128"],
    )
    assert partial["all_workers_covered"] is False
    assert partial["missing_worker_pids"] == ["30728"]
    assert partial["slots_zero_verified"] is False

    complete = mod.evaluate_metrics_post_check(
        [
            {"worker_pid": "41128", "status_code": 200, "active_slots": 0},
            {"worker_pid": "30728", "status_code": 200, "active_slots": 0},
        ],
        expected_worker_pids=["30728", "41128"],
    )
    assert complete["all_workers_covered"] is True
    assert complete["missing_worker_pids"] == []
    assert complete["slots_zero_verified"] is True


def test_wrap_client_for_cache_stats() -> None:
    mod = _load_bench_module()
    client = SimpleNamespace(
        extract_structured=lambda cached=False: SimpleNamespace(from_cache=cached),
        embed_texts=lambda h=0, m=0: SimpleNamespace(cache_hits=h, cache_misses=m),
        rerank=lambda cached=False: SimpleNamespace(from_cache=cached),
    )
    tracker = mod.wrap_client_for_cache_stats(client)
    client.extract_structured(cached=False)
    client.extract_structured(cached=True)
    client.embed_texts(h=2, m=3)
    client.rerank(cached=True)
    snap = tracker["snapshot"]()
    assert snap == {"live_api_calls": 4, "cache_hits": 4}


def test_percentile_and_summary_statistics() -> None:
    mod = _load_bench_module()
    assert mod.percentile([], 95.0) == 0.0
    assert mod.percentile([42.5], 50.0) == 42.5
    samples = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert mod.percentile(samples, 50.0) == 30.0
    assert mod.percentile(samples, 95.0) == 48.0
    assert mod.percentile(samples, 99.0) == 49.6

    stats = mod.summarize_latencies(samples, wall_time_ms=200.0)
    assert stats["count"] == 5
    assert stats["max_ms"] == 50.0
    assert stats["mean_ms"] == 30.0
    assert stats["throughput_rps"] == 25.0

    records = [
        {"route_label": "T0_healthz", "status_code": 200, "latency_ms": 2.0, "worker_pid": "101", "abstained": False},
        {"route_label": "Mode_A", "status_code": 200, "latency_ms": 15.0, "worker_pid": "102", "abstained": True},
        {"route_label": "Mode_B", "status_code": 500, "latency_ms": 80.0, "worker_pid": "101", "abstained": False},
        {"route_label": "Mode_C", "status_code": 200, "latency_ms": 40.0, "worker_pid": "102", "abstained": False},
    ]
    agg = mod.summarize_records(records, wall_time_ms=100.0)
    assert agg["count"] == 4
    assert agg["status_counts"] == {"200": 3, "500": 1}
    assert agg["error_count"] == 1
    assert agg["error_rate"] == 0.25
    assert agg["abstained_count"] == 1
    assert agg["pid_counts"] == {"101": 2, "102": 2}
    assert set(agg["by_route"].keys()) == {"T0_healthz", "Mode_A", "Mode_B", "Mode_C"}
    assert agg["by_route"]["Mode_B"]["status_counts"] == {"500": 1}


def test_precomputed_vector_stub_and_deterministic_jitter(tmp_path: Path) -> None:
    mod = _load_bench_module()
    dim = 16
    cached_vec = [round(1.0 / math.sqrt(dim), 6)] * dim
    cache_file = tmp_path / "vectors.json"
    mod.save_vectors_cache(
        cache_file,
        {"PA66 cached query": cached_vec},
        embedding_model="qwen3.7-text-embedding",
        dimensions=dim,
    )
    loaded = mod.load_vectors_cache(cache_file, expected_dim=dim)
    assert list(loaded.keys()) == ["PA66 cached query"]

    slept: list[float] = []
    stub = mod.LocalStubDashScopeClient(
        vectors=loaded,
        stub_jitter_ms=20.0,
        jitter_spread_ratio=0.2,
        sleep_fn=slept.append,
    )
    emb = stub.embed_texts(
        ["PA66 cached query", "unseen rewritten query"],
        model_id="qwen3.7-text-embedding",
        dimensions=dim,
    )
    assert len(emb.vectors) == 2
    assert emb.vectors[0] == cached_vec
    assert len(emb.vectors[1]) == dim
    assert math.isclose(sum(v * v for v in emb.vectors[1]), 1.0, rel_tol=1e-6)
    assert emb.cache_hits == 1
    assert emb.cache_misses == 1
    assert stub.exact_vector_hits == 1
    assert stub.fallback_vector_hits == 1

    emb2 = stub.embed_texts(
        ["unseen rewritten query"],
        model_id="qwen3.7-text-embedding",
        dimensions=dim,
    )
    assert emb2.vectors[0] == emb.vectors[1]
    assert len(slept) == 2
    assert all(0.016 <= s <= 0.024 for s in slept)

    rr = stub.rerank("PA66 glass fiber", ["unrelated text", "PA66 glass fiber reinforced"])
    assert len(rr.results) == 2
    assert rr.results[0].index == 1
    assert rr.from_cache is False

    ext = stub.extract_structured("abc123", [], "qwen-plus", "p1", "s1")
    assert ext.parsed_json == {"unparseable": True}
    assert ext.from_cache is False


def test_benchmark_queries_validate_against_api_schema() -> None:
    from polymer_kb.api.schemas import RoutedQueryRequest

    mod = _load_bench_module()
    queries = mod.build_benchmark_queries()
    assert len(queries) == 12
    for q in queries:
        req = RoutedQueryRequest.model_validate(q["payload"])
        assert req.query == q["query"]


def test_render_markdown_report_contains_both_tracks_and_redlines() -> None:
    mod = _load_bench_module()
    sample_result = {
        "timestamp_utc": "2026-12-29T07:30:00+00:00",
        "track": "both",
        "safety_guardrails": {
            "read_only_mode": True,
            "pg_readonly_enforced": True,
            "target_pg_db": "polymer_kb_commercial_v2",
            "target_collection": "polymer_knowledge_chunks_commercial_v2",
            "frozen_dbs_protected": ["polymer_kb"],
            "allow_frozen_readonly": False,
        },
        "track1_local_saturation": {
            "pg_db": "polymer_kb_commercial_v2",
            "workers_requested": 2,
            "multiworker_verified": True,
            "redis_mode": "disabled_local",
            "redis_detail": "no --redis-url supplied",
            "readiness_route": "/readyz",
            "uvicorn_log_path": r"D:\polymer-kb-backups\v1c_uvicorn_20261229T073000Z.log",
            "stub_jitter_ms": 20.0,
            "vectors_cache": {
                "path": r"D:\polymer-kb-backups\v1c_bench_vectors.json",
                "warmup_cache_dir": r"D:\polymer-kb-backups\v1c_embed_warmup_cache",
                "dimensions": 2048,
                "fetched_count": 0,
            },
            "corpus_generations_explain": {
                "execution_time_ms": 0.082,
                "planning_time_ms": 0.141,
                "total_time_ms": 0.223,
                "under_1ms": True,
                "node_types": ["Sort", "Seq Scan"],
                "planner_note": "Small-table planner choice (Seq Scan + Sort on tiny corpus_generations table).",
            },
            "pg_stat_activity": {
                "peak_total_conns": 14,
                "peak_active_conns": 4,
                "samples_count": 120,
            },
            "worker_distribution": {
                "distinct_pids": 2,
                "pid_counts": {"1001": 20, "1002": 20},
            },
            "metrics_post_check": {
                "expected_worker_pids": ["1001", "1002"],
                "covered_worker_pids": ["1001", "1002"],
                "missing_worker_pids": [],
                "llm_active_slots_after": 0,
                "slots_zero_verified": True,
            },
            "tiers": [
                {
                    "concurrency": 4,
                    "total_requests": 40,
                    "pid_counts": {"1001": 40},
                    "status_counts": {"200": 40},
                    "p50_ms": 38.2,
                    "p95_ms": 74.5,
                    "p99_ms": 88.1,
                    "max_ms": 91.0,
                    "throughput_rps": 92.4,
                    "error_rate": 0.0,
                    "by_route": {
                        "Mode_A": {
                            "count": 10,
                            "status_counts": {"200": 10},
                            "p50_ms": 18.0,
                            "p95_ms": 24.0,
                            "p99_ms": 26.0,
                            "max_ms": 27.0,
                        }
                    },
                }
            ],
        },
        "track2_real_api_smoke": {
            "cache_dir": r"D:\polymer-kb-backups\v1c_smoke_cache_20261229T073000Z",
            "tier_cache_dirs": [
                r"D:\polymer-kb-backups\v1c_smoke_cache_20261229T073000Z_c1",
                r"D:\polymer-kb-backups\v1c_smoke_cache_20261229T073000Z_c2",
            ],
            "live_api_calls": 18,
            "usage_observer_live_calls": 18,
            "cache_hits": 2,
            "cache_hit_rate": 0.1,
            "abstained_count": 1,
            "failed_count": 0,
            "failure_rate": 0.0,
            "overall": {"p50_ms": 920.5, "p95_ms": 1840.2, "max_ms": 2011.4},
            "circuit_breaker_states": [{"name": "query-planner", "state": "closed", "consecutive_failures": 2}],
            "circuit_breaker_degraded": [{"name": "query-planner", "consecutive_failures": 2}],
            "tiers": [
                {
                    "concurrency": 1,
                    "total_requests": 6,
                    "status_counts": {"200": 6},
                    "abstained_count": 1,
                    "live_api_calls": 9,
                    "cache_hits": 1,
                    "cache_hit_rate": 0.1,
                    "cache_json_files_written": 9,
                    "p50_ms": 890.0,
                    "p95_ms": 1750.0,
                    "max_ms": 1800.0,
                    "error_rate": 0.0,
                }
            ],
        },
        "historical_mock_comparison": mod.HISTORICAL_MOCK_BENCH_REF,
    }
    md = mod.render_markdown_report(sample_result)
    assert "Track 1: Local Real PG + Milvus + Multi-Worker Saturation" in md
    assert "Track 2: Real DashScope API Cold-Start Smoke Test" in md
    assert "disabled_local" in md
    assert "polymer_kb_commercial_v2" in md
    assert "polymer_knowledge_chunks_commercial_v2" in md
    assert "under_1ms=`True`" in md
    assert "total=`0.223 ms`" in md
    assert "default_transaction_read_only=on" in md
    assert "polymer_kb_llm_active_slots=0" in md
    assert "peak_total=`14`" in md
    assert "544.89 ms" in md
    assert "git show 9266519:docs/LOAD_BENCHMARK_REPORT.md" in md
    assert "{'1001': 40}" in md
    assert "Abstained Count" in md
    assert "consecutive_failures" in md
    assert "/readyz" in md
