"""Lightweight strict-CSP fallback page after retiring the legacy inline JS console.

The unified React V3 portal (``web/dist``) is now the sole interactive frontend.
This module renders a zero-script, zero-CDN HTML notice whenever ``web/dist``
has not been built yet, preserving backward-compatible display label escaping.
"""

from __future__ import annotations

import html
import re

_TOKENS = re.compile(r"%%(?:TITLE|PROFILE|DB_NAME|COLLECTION|VERIFY_LABEL)%%")


def render_web_ui_html(
    *,
    title: str = "Polymer-KB 知识库控制台",
    active_profile: str = "v1",
    db_name: str = "polymer_kb",
    collection_name: str = "polymer_knowledge_chunks",
    default_verify_answer: bool = True,
) -> str:
    """Return a minimal zero-script HTML fallback page. Every interpolated value is escaped."""

    verify_label = "已开启" if bool(default_verify_answer) else "快速模式"
    replacements = {
        "%%TITLE%%": html.escape(title, quote=True),
        "%%PROFILE%%": html.escape(active_profile, quote=True),
        "%%DB_NAME%%": html.escape(db_name, quote=True),
        "%%COLLECTION%%": html.escape(collection_name, quote=True),
        "%%VERIFY_LABEL%%": html.escape(verify_label, quote=True),
    }
    return _FALLBACK_PAGE if not replacements else _TOKENS.sub(
        lambda match: replacements[match.group(0)],
        _FALLBACK_PAGE,
    )


_FALLBACK_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2032%2032%22%3E%3Cpolygon%20points%3D%2216%2C2%2028%2C9%2028%2C23%2016%2C30%204%2C23%204%2C9%22%20fill%3D%22%230f6e6b%22%2F%3E%3Ccircle%20cx%3D%2216%22%20cy%3D%2216%22%20r%3D%225%22%20fill%3D%22%23e7f4f3%22%2F%3E%3C%2Fsvg%3E">
<title>%%TITLE%%</title>
<style>
:root {
  --bg: #f6f4ef;
  --paper: #ffffff;
  --ink: #1e292b;
  --muted: #58696e;
  --line: #d9d4c7;
  --accent: #0f6e6b;
  --accent-soft: #e7f4f3;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 40px 20px;
  font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
  background: var(--bg);
  color: var(--ink);
  line-height: 1.6;
}
main {
  max-width: 720px;
  margin: 0 auto;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 12px;
  padding: 28px 32px;
}
h1 { margin: 0 0 12px; font-size: 1.45rem; }
p { margin: 0 0 14px; color: var(--muted); }
.badges { display: flex; flex-wrap: wrap; gap: 8px; margin: 16px 0 20px; }
.badge {
  display: inline-block;
  padding: 4px 10px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 0.85rem;
  font-weight: 600;
}
pre {
  margin: 12px 0 20px;
  padding: 12px 16px;
  border-radius: 8px;
  background: #1c2526;
  color: #f3f6f7;
  overflow-x: auto;
  font-size: 0.9rem;
}
nav { display: flex; flex-wrap: wrap; gap: 14px; margin-top: 20px; }
a {
  color: var(--accent);
  text-decoration: none;
  font-weight: 600;
  padding: 6px 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
}
a:hover { background: var(--accent-soft); }
</style>
</head>
<body>
<main>
  <h1>%%TITLE%%</h1>
  <p>旧版内联控制台（legacy inline console）已正式退役，当前统一由 React V3 门户（<code>web/dist</code>）提供交互式问答、实验工作台、文献目录与集成管理能力。</p>
  <div class="badges">
    <span class="badge">Profile %%PROFILE%%</span>
    <span class="badge">DB %%DB_NAME%%</span>
    <span class="badge">Collection %%COLLECTION%%</span>
    <span class="badge">二阶段核验 %%VERIFY_LABEL%%</span>
  </div>
  <p>尚未检测到前端构建产物 <code>web/dist/index.html</code>。请先构建统一 React V3 门户后刷新页面：</p>
  <pre><code>cd web &amp;&amp; npm install &amp;&amp; npm run build</code></pre>
  <nav aria-label="Gateway endpoints">
    <a href="/docs">API 文档 (/docs)</a>
    <a href="/healthz">健康检查 (/healthz)</a>
    <a href="/readyz">就绪探针 (/readyz)</a>
  </nav>
</main>
</body>
</html>
"""

__all__ = ["render_web_ui_html"]
