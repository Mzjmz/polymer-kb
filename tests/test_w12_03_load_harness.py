"""Smoke tests for the W12-03 gateway concurrency and saturation load harness."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
_HARNESS_PATH = ROOT / "scripts" / "bench_gateway_load.py"


def _load_harness() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bench_gateway_load", _HARNESS_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_load_harness_quick_all_scenarios_pass() -> None:
    harness = _load_harness()
    result = harness.run_load_benchmark(quick=True)

    assert result["passed"] is True, result
    assert result["leaked_slots"] == 0
    assert result["circuit_breaker_open_in_metrics"] is True
    assert result["pdfium_all_200"] is True

    scenarios = result["scenarios"]
    assert set(scenarios.keys()) == {
        "queue_saturation",
        "feedback_isolation",
        "circuit_breaker",
        "pdfium_render",
    }
    for name, payload in scenarios.items():
        assert payload["passed"] is True, f"scenario {name} failed: {payload}"

    s1 = scenarios["queue_saturation"]
    assert s1["active_slots_after"] == 0
    assert s1["queue_depth_after"] == 0
    assert s1["count_200"] >= 1
    assert s1["count_429"] >= 1
    assert s1["queue_rejected_total"] >= 1

    s2 = scenarios["feedback_isolation"]
    assert s2["feedback_201_count"] == s2["config"]["feedback_concurrency"]
    assert s2["feedback_all_201"] is True
    assert s2["rate_limit_429"] >= 1
    assert s2["rate_limit_metric_count"] >= 1

    s3 = scenarios["circuit_breaker"]
    assert s3["upstream_http_calls"] == 3
    assert s3["post_trip_latency"]["p95_ms"] < 2.0
    assert "state=\"open\"" in (s3["observed_metric_line"] or "")

    s4 = scenarios["pdfium_render"]
    assert s4["all_valid_png"] is True
    assert s4["all_private_no_store"] is True

    md = harness.render_markdown_report(result)
    assert "# Gateway Concurrency & Saturation Load Benchmark Report" in md
    assert "in-process single-node ASGI benchmark" in md
    assert "polymer_kb_llm_active_slots" in md
    assert "polymer_kb_circuit_breaker_state" in md
    assert "Reproduction Command" in md
    assert ".\\.venv\\Scripts\\python.exe scripts/bench_gateway_load.py" in md
    assert "D:\\codeSpace" not in md
