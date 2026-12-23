"""Regression tests for Wave 7E progressive SSE streaming in legacy pure-DOM Web Console."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.ui import render_web_ui_html

_EXPECTED_OPENAPI_PATHS = {
    "/healthz",
    "/readyz",
    "/api/v1/entities/resolve",
    "/api/v1/query/properties",
    "/api/v1/query",
    "/api/v1/answer",
    "/api/v1/search/literature",
    "/api/v1/evidence/{block_id}",
    "/api/v1/documents/{doc_id}/revisions",
    "/api/v1/projects",
    "/api/v1/projects/{project_code}/snapshot",
    "/api/v1/projects/{project_code}/advise",
    "/api/v1/catalog/overview",
    "/api/v1/catalog/documents",
    "/api/v1/catalog/grades",
}


def test_wave7e_ui_streaming_markers_and_security_redlines(tmp_path: Path) -> None:
    page = render_web_ui_html()

    required_markers = (
        "liveStreamPreview",
        "liveStructuredWrap",
        "liveEvidenceWrap",
        "liveMechanismWrap",
        "liveVerifyBadge",
        "answerVerifyBadge",
        "expVerifyBadge",
        "expAdviseStatus",
        "liveStructuredTableWrap",
        "liveStructuredFallback",
        "qaStreamSeq",
        "expStreamSeq",
        "liveDraftActive",
        "liveVerifying",
        "expStreamActive",
        "streamStarted",
        "drainAndCancelReader",
        "abortActiveExpStream",
        "clearExpStreamState",
        "流式连接中断，未收到完成事件，请重试。",
        "方案生成中 · 待确定性护栏校验",
        "已完成内部实验分析，正在流式生成实验方案…",
        "verification_status",
        "verified_pass",
        "verified_patched",
        "机理草稿生成中",
        "正在执行二阶段逐句事实核验…",
        "快速模式生成中 · 未启用二阶段核验",
        "已通过二阶段事实核验",
        "已自动纠偏",
        "二阶段核验回退 · 请核对原文",
        "快速模式 · 未执行二阶段核验",
        "硬门控物性已先出",
        "原文直摘速览（零改写对照",
        "/api/v1/answer/stream",
        "/api/v1/answer",
        "/advise/stream",
        "/advise",
        'event === "structured"',
        'event === "evidence"',
        'event === "token"',
        'event === "snapshot"',
        'event === "literature"',
        "已先出课题看板与确定性 DoE，正在检索文献并生成方案…",
        "篇外部公开文献，正在流式生成实验方案…",
        'id="expProposalBody"',
    )
    for marker in required_markers:
        assert marker in page, f"Missing Wave 7E marker in ui.py: {marker}"

    forbidden_tokens = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "http://",
        "https://",
        "localStorage",
        "sessionStorage",
        "fonts.googleapis",
        "unpkg.com",
        "jsdelivr",
    )
    for forbidden in forbidden_tokens:
        assert forbidden not in page, f"Forbidden token in ui.py: {forbidden}"

    ui_source = Path(__file__).resolve().parents[1] / "src" / "polymer_kb" / "api" / "ui.py"
    source_text = ui_source.read_text(encoding="utf-8")
    assert "import awr" not in source_text
    assert "from awr" not in source_text

    script_match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert script_match is not None, "Inline <script> block missing from ui.py"
    node = shutil.which("node")
    assert node is not None, "node is required to validate inline JS syntax"
    js_path = tmp_path / "ui_wave7e.js"
    js_path.write_text(script_match.group(1), encoding="utf-8")
    proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_wave7e_ui_legacy_console_route_and_openapi_15_paths() -> None:
    app = create_app(web_dist_dir=None)
    client = TestClient(app)

    root = client.get("/")
    assert root.status_code == 200
    assert "text/html" in root.headers.get("content-type", "")
    assert 'id="liveStreamPreview"' in root.text
    assert "/advise/stream" in root.text

    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    paths = set(schema.json()["paths"])
    assert len(paths) == 15
    assert paths == _EXPECTED_OPENAPI_PATHS


def test_wave7e_ui_node_verify_badge_and_sse_parser_behavior(tmp_path: Path) -> None:
    page = render_web_ui_html()
    script_match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert script_match is not None
    script = script_match.group(1)

    node = shutil.which("node")
    assert node is not None

    # Extract renderAnswerVerifyBadge, setLiveVerifyBadge, and parseSseFrames and verify behavior.
    def _extract_fn(name: str) -> str:
        start = script.index(f"function {name}(")
        brace = script.index("{", start)
        depth = 0
        for idx in range(brace, len(script)):
            ch = script[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return script[start : idx + 1]
        raise AssertionError(f"Could not extract {name}")

    harness = (
        "const assert = require('assert');\n"
        "const nodes = {\n"
        "  answerVerifyBadge: { hidden: true, className: '', textContent: '' },\n"
        "  liveVerifyBadge: { hidden: false, className: '', textContent: '' }\n"
        "};\n"
        "const document = { getElementById: (id) => nodes[id] || null };\n"
        + _extract_fn("parseSseFrames")
        + "\n"
        + _extract_fn("setLiveVerifyBadge")
        + "\n"
        + _extract_fn("renderAnswerVerifyBadge")
        + "\n"
        "assert.strictEqual(renderAnswerVerifyBadge({ verification_status: 'verified_pass' }, true), true);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.textContent, '已通过二阶段事实核验');\n"
        "assert.strictEqual(nodes.answerVerifyBadge.className, 'verify-badge verify-pass');\n"
        "assert.strictEqual(renderAnswerVerifyBadge({ verification_status: 'verified_patched', verification_patch_count: 3 }, true), true);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.textContent, '已完成二阶段核验 · 已自动纠偏 3 处');\n"
        "assert.strictEqual(nodes.answerVerifyBadge.className, 'verify-badge verify-patched');\n"
        "assert.strictEqual(renderAnswerVerifyBadge({ verification_status: 'verified_patched', verification_patch_count: 0 }, true), true);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.textContent, '已完成二阶段核验 · 已自动纠偏');\n"
        "assert.ok(!nodes.answerVerifyBadge.textContent.includes('0 处'));\n"
        "assert.strictEqual(renderAnswerVerifyBadge({ route: { mode: 'A' }, verification_status: 'skipped' }, false), false);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.hidden, true);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.textContent, '');\n"
        "assert.strictEqual(renderAnswerVerifyBadge({ route: { mode: 'B' }, abstained: true, verification_status: 'skipped' }, false), false);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.hidden, true);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.textContent, '');\n"
        "assert.strictEqual(renderAnswerVerifyBadge({ route: { mode: 'C' }, abstained: true, verification_status: 'verified_pass' }, true), false);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.hidden, true);\n"
        "assert.strictEqual(renderAnswerVerifyBadge({ verification_status: 'fallback' }, true), true);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.textContent, '二阶段核验回退 · 请核对原文');\n"
        "assert.strictEqual(renderAnswerVerifyBadge({ verification_status: 'skipped' }, false), true);\n"
        "assert.strictEqual(nodes.answerVerifyBadge.textContent, '快速模式 · 未执行二阶段核验');\n"
        "setLiveVerifyBadge('draft');\n"
        "assert.strictEqual(nodes.liveVerifyBadge.textContent, '机理草稿生成中 · 待二阶段事实核验');\n"
        "setLiveVerifyBadge('verifying');\n"
        "assert.strictEqual(nodes.liveVerifyBadge.textContent, '正在执行二阶段逐句事实核验…');\n"
        "setLiveVerifyBadge('fast');\n"
        "assert.strictEqual(nodes.liveVerifyBadge.textContent, '快速模式生成中 · 未启用二阶段核验');\n"
        "const raw = 'event: structured\\r\\ndata: {\"elapsed_ms\":19}\\r\\n\\r\\n' +\n"
        "  'event: evidence\\r\\ndata: {\"highlights\":[{\"doc_id\":\"d1\"}]}\\r\\n\\r\\n' +\n"
        "  'event: token\\r\\ndata: {\"delta\":\"玻纤\"}\\r\\n\\r\\n' +\n"
        "  'event: snapshot\\r\\ndata: {\"snapshot\":{\"project_code\":\"p1\"}}\\r\\n\\r\\n';\n"
        "const parsed = parseSseFrames(raw, false);\n"
        "assert.strictEqual(parsed.events.length, 4);\n"
        "assert.deepStrictEqual(parsed.events.map(e => e.event), ['structured', 'evidence', 'token', 'snapshot']);\n"
        "assert.strictEqual(parsed.events[0].data.elapsed_ms, 19);\n"
        "assert.strictEqual(parsed.events[2].data.delta, '玻纤');\n"
        "console.log('OK');\n"
    )
    harness_path = tmp_path / "verify_wave7e.js"
    harness_path.write_text(harness, encoding="utf-8")
    proc = subprocess.run([node, str(harness_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert proc.stdout.strip() == "OK"


def test_wave7e_ui_p1_structural_guards() -> None:
    page = render_web_ui_html()
    script_match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert script_match is not None
    script = script_match.group(1)

    def _extract_fn(name: str) -> str:
        start = script.index(f"function {name}(")
        brace = script.index("{", start)
        depth = 0
        for idx in range(brace, len(script)):
            ch = script[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return script[start : idx + 1]
        raise AssertionError(f"Could not extract {name}")

    # P1-5: inspectHistory must bail out while busy and clear live stream preview.
    inspect_fn = _extract_fn("inspectHistory")
    assert "if (busy) return;" in inspect_fn
    assert "resetLiveStreamPreview();" in inspect_fn

    # P1-3: Mode D must NOT fall back to sync /advise on HTTP 404 or after streamStarted.
    exp_fn = _extract_fn("runExpAdvise")
    assert "response.status === 405 || response.status === 501" in exp_fn
    assert "response.status === 404" not in exp_fn
    assert "streamStarted = true;" in exp_fn
    assert "if (streamStarted)" in exp_fn
    assert "流式连接中断，未收到完成事件，请重试。" in exp_fn
    # P1-R2-1: un-audited partial Mode D proposal must be hidden on abort / !finished / mid-stream error.
    for snippet in (
        'if (signal && signal.aborted) {\n            clearExpStreamState();\n            showNodeMsg("expAdviseStatus", "");\n            document.getElementById("expResultCard").hidden = true;\n            showExpAdviseError("已取消本次方案生成。");',
        'if (!finished) {\n            clearExpStreamState();\n            showNodeMsg("expAdviseStatus", "");\n            document.getElementById("expResultCard").hidden = true;\n            showExpAdviseError("流式连接中断，未收到完成事件，请重试。");',
        'if (err && err.name === "AbortError") {\n          showNodeMsg("expAdviseStatus", "");\n          document.getElementById("expResultCard").hidden = true;\n          showExpAdviseError("已取消本次方案生成。");',
        'if (streamStarted) {\n          showNodeMsg("expAdviseStatus", "");\n          document.getElementById("expResultCard").hidden = true;\n          showExpAdviseError("流式连接中断，未收到完成事件，请重试。");',
    ):
        assert snippet in exp_fn

    # P1-3: Q&A must NOT fall back to sync /answer after streamStarted.
    qa_fn = _extract_fn("runQuery")
    assert "streamStarted = true;" in qa_fn
    assert "if (streamStarted)" in qa_fn
    assert "流式连接中断，未收到完成事件，请重试。" in qa_fn
    assert 'if (signal && signal.aborted) {\n            resetLiveStreamPreview();\n            hideStageProgress();\n            showError("已取消本次查询。");' in qa_fn
    assert qa_fn.count("runSyncAnswerFallback(") == 3

    # P1-1: setExpBusy must lock project selector and code input during Mode D stream.
    set_exp_busy_fn = _extract_fn("setExpBusy")
    assert 'getElementById("expProjectSelect")' in set_exp_busy_fn
    assert 'getElementById("expProjectCode")' in set_exp_busy_fn

    # P1-2: RAF render callbacks must check sequence + active flags.
    flush_live_fn = _extract_fn("flushLiveMechanismRender")
    assert "seq !== qaStreamSeq || !liveDraftActive || !liveDraftText" in flush_live_fn
    flush_exp_fn = _extract_fn("flushExpStreamRender")
    assert "seq !== expStreamSeq || !expStreamActive || !expStreamText" in flush_exp_fn

    # P2: 150ms graceful EOF drain before reader.cancel().
    drain_fn = _extract_fn("drainAndCancelReader")
    assert "Promise.race(" in drain_fn
    assert "150" in drain_fn

