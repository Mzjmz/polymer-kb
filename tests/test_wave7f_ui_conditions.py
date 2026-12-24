"""Regression tests for retired fallback console security & hygiene (Wave 7F -> Stage 11.2)."""

from __future__ import annotations

from pathlib import Path

from polymer_kb.api.ui import render_web_ui_html


def test_wave7f_ui_retired_fallback_security_and_escaping() -> None:
    page = render_web_ui_html(
        title='Polymer-KB "Portal" <v3>',
        active_profile="stress100",
        db_name="polymer_kb_stress100",
        collection_name="polymer_knowledge_chunks_stress100",
        default_verify_answer=False,
    )
    assert len(page.encode("utf-8")) < 8192
    assert "<script" not in page.lower()
    assert "Polymer-KB &quot;Portal&quot; &lt;v3&gt;" in page
    assert "<v3>" not in page

    for marker in (
        "Profile stress100",
        "DB polymer_kb_stress100",
        "Collection polymer_knowledge_chunks_stress100",
        "web/dist",
        "npm run build",
        'href="/docs"',
        'href="/healthz"',
        'href="/readyz"',
    ):
        assert marker in page, f"Missing fallback marker in ui.py: {marker}"

    for forbidden in (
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
    ):
        assert forbidden not in page, f"Forbidden token in ui.py: {forbidden}"

    ui_source = Path(__file__).resolve().parents[1] / "src" / "polymer_kb" / "api" / "ui.py"
    source_text = ui_source.read_text(encoding="utf-8")
    assert len(source_text.encode("utf-8")) < 8192
    assert "import awr" not in source_text
    assert "from awr" not in source_text
