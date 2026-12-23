"""Self-contained browser console for Polymer-KB.

The page inlines its CSS and ES6. It does not load remote scripts, styles, or
fonts, and it only interpolates non-secret display labels.
"""

from __future__ import annotations

import html
import re

_TOKENS = re.compile(
    r"%%(?:TITLE|PROFILE|DB_NAME|COLLECTION|DEFAULT_VERIFY_CHECKED|DEFAULT_VERIFY_BOOL)%%"
)


def render_web_ui_html(
    *,
    title: str = "Polymer-KB 知识库问答台",
    active_profile: str = "v1",
    db_name: str = "polymer_kb",
    collection_name: str = "polymer_knowledge_chunks",
    default_verify_answer: bool = True,
) -> str:
    """Return one offline HTML page. Every interpolated value is escaped."""

    verify_flag = bool(default_verify_answer)
    replacements = {
        "%%TITLE%%": html.escape(title, quote=True),
        "%%PROFILE%%": html.escape(active_profile, quote=True),
        "%%DB_NAME%%": html.escape(db_name, quote=True),
        "%%COLLECTION%%": html.escape(collection_name, quote=True),
        "%%DEFAULT_VERIFY_CHECKED%%": " checked" if verify_flag else "",
        "%%DEFAULT_VERIFY_BOOL%%": "true" if verify_flag else "false",
    }
    return _TOKENS.sub(lambda match: replacements[match.group(0)], _PAGE)


_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2032%2032%22%3E%3Cpolygon%20points%3D%2216%2C2%2028%2C9%2028%2C23%2016%2C30%204%2C23%204%2C9%22%20fill%3D%22%230f6e6b%22%2F%3E%3Ccircle%20cx%3D%2216%22%20cy%3D%2216%22%20r%3D%225%22%20fill%3D%22%23e7f4f3%22%2F%3E%3C%2Fsvg%3E">
<title>%%TITLE%%</title>
<style>
:root {
  --bg: #f3f6f7;
  --paper: #ffffff;
  --ink: #1a2e33;
  --muted: #5d7278;
  --line: #d5e2e6;
  --teal: #0f6e6b;
  --teal-soft: #e7f4f3;
  --shadow: 0 8px 24px rgba(22, 48, 54, 0.05);
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
html, body { margin: 0; padding: 0; }
body {
  background: var(--bg);
  color: var(--ink);
  font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif;
  font-size: 16px;
  line-height: 1.55;
}
.topbar {
  position: sticky;
  top: 0;
  z-index: 10;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.75rem 1rem;
  padding: 0.85rem 1.25rem;
  background: rgba(255, 255, 255, 0.94);
  border-bottom: 1px solid var(--line);
}
.topbar h1 { margin: 0; font-size: 1.15rem; font-weight: 680; letter-spacing: 0.01em; }
.badges, .top-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.45rem; }
.top-actions { margin-left: auto; }
.badge {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  background: var(--teal-soft);
  color: #145955;
  padding: 0.15rem 0.6rem;
  font-size: 0.78rem;
  font-family: Consolas, "Cascadia Mono", "Sarasa Mono SC", monospace;
}
.status, .docs-link, .primary, .example-chip, .history-item, .cite-pill, .icon-button {
  font: inherit;
}
.status {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  border: 1px solid var(--line);
  background: #fff;
  border-radius: 999px;
  padding: 0.2rem 0.7rem 0.2rem 0.45rem;
  color: var(--ink);
  cursor: pointer;
}
.status .dot {
  width: 0.55rem;
  height: 0.55rem;
  border-radius: 50%;
  background: #8aa0a6;
}
.status.ready .dot { background: #1f8a4c; }
.status.degraded .dot { background: #c47b12; }
.status.checking .dot { background: #6d8ea0; animation: pulse 1.1s ease-in-out infinite; }
@keyframes pulse { 50% { opacity: 0.35; } }
.docs-link { color: var(--teal); font-weight: 650; text-decoration: none; }
.docs-link:hover { text-decoration: underline; }
.tabbar {
  max-width: 1180px;
  margin: 0.9rem auto 0;
  padding: 0 1.25rem;
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}
.tab-btn {
  font: inherit;
  font-size: 0.92rem;
  font-weight: 600;
  border: 1px solid var(--line);
  background: #f6fafb;
  color: var(--muted);
  border-radius: 999px;
  padding: 0.42rem 1rem;
  cursor: pointer;
}
.tab-btn:hover { border-color: var(--teal); color: var(--teal); }
.tab-btn.is-active {
  background: var(--teal);
  border-color: var(--teal);
  color: #fff;
}
.shell { max-width: 1180px; margin: 0 auto; padding: 0.95rem 1.25rem 2.5rem; }
.layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 17.5rem;
  gap: 1rem;
  align-items: start;
}
.stack { display: flex; flex-direction: column; gap: 1rem; }
.card {
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 14px;
  box-shadow: var(--shadow);
  padding: 1rem 1.1rem 1.15rem;
}
h2, h3 { margin: 0 0 0.65rem; font-size: 1rem; }
.hint, .muted { color: var(--muted); font-size: 0.85rem; }
textarea, input, select {
  font: inherit;
  color: inherit;
  background: #fff;
  border: 1px solid var(--line);
  border-radius: 10px;
}
textarea {
  width: 100%;
  min-height: 7.5rem;
  resize: vertical;
  padding: 0.8rem 0.9rem;
  background: #fcfefe;
}
textarea:focus, input:focus, select:focus {
  outline: 2px solid rgba(15, 110, 107, 0.22);
  border-color: var(--teal);
}
.ask-row, .chips, .answer-head, .tag-row { display: flex; flex-wrap: wrap; align-items: center; gap: 0.45rem; }
.ask-row { justify-content: space-between; margin-top: 0.7rem; }
.primary {
  background: var(--teal);
  color: #fff;
  border: 0;
  border-radius: 999px;
  padding: 0.55rem 1.15rem;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 0.45rem;
}
.primary:disabled, .example-chip:disabled { opacity: 0.6; cursor: progress; }
.action-group { display: inline-flex; align-items: center; gap: 0.45rem; }
.btn-cancel {
  font: inherit;
  font-size: 0.88rem;
  border: 1px solid #d7c0bb;
  background: #fff8f6;
  color: #8c342b;
  border-radius: 999px;
  padding: 0.45rem 0.95rem;
  cursor: pointer;
}
.btn-cancel:hover { background: #fbeae7; border-color: #c79a92; }
.context-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
  margin-top: 0.55rem;
  padding-top: 0.5rem;
  border-top: 1px dashed var(--line);
}
.btn-subtle {
  font: inherit;
  font-size: 0.8rem;
  border: 1px solid var(--line);
  background: #f6fafb;
  color: var(--muted);
  border-radius: 999px;
  padding: 0.16rem 0.65rem;
  cursor: pointer;
}
.btn-subtle:hover:not(:disabled) { border-color: var(--teal); color: var(--teal); }
.btn-subtle:disabled { opacity: 0.5; cursor: default; }
.stage-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.55rem 0.85rem;
  padding: 0.6rem 0.85rem;
  margin-bottom: 0.75rem;
  border-radius: 10px;
  border: 1px solid #cce3e1;
  background: #f2f9f8;
}
.stage-pills { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 0.35rem; }
.stage-pill {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  padding: 0.12rem 0.58rem;
  font-size: 0.76rem;
  font-weight: 600;
  background: #e3eded;
  color: var(--muted);
}
.stage-pill.is-done { background: #d6ede7; color: #0d5a3b; }
.stage-pill.is-active {
  background: var(--teal);
  color: #fff;
  box-shadow: 0 0 0 2px rgba(15, 110, 107, 0.18);
}
.stage-label { font-size: 0.83rem; color: #1f4f4d; }
.live-stream-preview {
  display: flex;
  flex-direction: column;
  gap: 0.85rem;
  margin-bottom: 0.75rem;
  padding: 0.85rem 0.95rem;
  border: 1px solid #cce3e1;
  border-radius: 12px;
  background: #f9fcfc;
}
.live-section { display: flex; flex-direction: column; gap: 0.45rem; }
.live-section-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.45rem 0.65rem;
}
.live-section-head h3 { margin: 0; font-size: 0.95rem; }
.live-evidence-list { display: flex; flex-direction: column; gap: 0.45rem; margin-top: 0.45rem; }
.live-evidence-item {
  border: 1px solid var(--line);
  border-radius: 10px;
  background: #fff;
  padding: 0.55rem 0.75rem;
}
.live-evidence-excerpt {
  margin: 0.35rem 0 0;
  font-size: 0.86rem;
  color: var(--ink);
  white-space: pre-wrap;
  word-break: break-word;
}
.verify-badge {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  padding: 0.14rem 0.62rem;
  font-size: 0.78rem;
  font-weight: 650;
}
.verify-pending { background: #fdf3df; color: #8a5710; border: 1px solid #ecd3a1; }
.verify-pass { background: #e5f6ee; color: #0d6a45; border: 1px solid #b5dec8; }
.verify-patched { background: #fdf3df; color: #8a5710; border: 1px solid #ecd3a1; }
.verify-fallback { background: #fbeae8; color: #9c2b23; border: 1px solid #e7b8b3; }
.verify-skipped { background: #eef3f4; color: var(--muted); border: 1px solid var(--line); }
#liveMechanismBody p { margin: 0.35rem 0; }
#liveMechanismBody ul, #liveMechanismBody ol { margin: 0.45rem 0 0.55rem; padding-left: 1.35rem; }
#liveMechanismBody li { margin: 0.25rem 0; }
#liveMechanismBody strong { font-weight: 680; color: var(--ink); }
#liveMechanismBody h2 { margin: 0.85rem 0 0.4rem; font-size: 1.05rem; font-weight: 700; color: var(--ink); }
#liveMechanismBody h3 { margin: 0.75rem 0 0.35rem; font-size: 0.96rem; font-weight: 680; color: #1f4f4d; }
#liveMechanismBody h4 { margin: 0.6rem 0 0.25rem; font-size: 0.9rem; font-weight: 650; color: var(--muted); }
#liveMechanismBody hr { border: 0; border-top: 1px solid var(--line); margin: 0.8rem 0; }
#liveMechanismBody code {
  font-family: Consolas, "Cascadia Mono", "Sarasa Mono SC", monospace;
  font-size: 0.84em;
  background: #edf3f4;
  border-radius: 4px;
  padding: 0.08rem 0.32rem;
}
.resolved-note {
  margin: 0.25rem 0 0;
  padding: 0.22rem 0.6rem;
  border-radius: 8px;
  background: #f1f7f7;
  color: #245c59;
  font-size: 0.82rem;
}
.spinner {
  width: 0.9rem;
  height: 0.9rem;
  border: 2px solid rgba(255, 255, 255, 0.45);
  border-top-color: #fff;
  border-radius: 50%;
  animation: spin 0.7s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }
.chips { margin-top: 0.85rem; }
.example-chip {
  border: 1px solid var(--line);
  background: #f7fbfb;
  color: var(--ink);
  border-radius: 999px;
  padding: 0.35rem 0.75rem;
  font-size: 0.82rem;
  text-align: left;
  cursor: pointer;
  max-width: 100%;
}
.example-chip:hover { border-color: var(--teal); color: var(--teal); }
details { margin-top: 0.9rem; }
summary { cursor: pointer; font-weight: 650; color: #245c59; }
.advanced-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr));
  gap: 0.75rem 1rem;
  margin-top: 0.8rem;
}
.field { display: flex; flex-direction: column; gap: 0.3rem; font-size: 0.82rem; color: var(--muted); }
.field input, .field select { padding: 0.4rem 0.55rem; color: var(--ink); }
.field.check { flex-direction: row; align-items: center; color: var(--ink); padding-top: 1.2rem; }
.answer-head { gap: 0.5rem 0.65rem; }
.mode-pill, .abstain-badge, .tag {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  padding: 0.12rem 0.6rem;
  font-size: 0.8rem;
}
.mode-pill { font-weight: 750; background: #e8eef0; }
.mode-A { background: #e5f6ee; color: #0d6a45; }
.mode-B { background: #e7f0fb; color: #184e8e; }
.mode-C { background: #f8f1e2; color: #8a5710; }
.mode-D { background: #ede8fa; color: #4c2d8f; }
.pill-met { background: #e5f6ee; color: #0d6a45; }
.pill-unmet { background: #f8efe2; color: #8a5710; }
.pill-blocker { background: #fbeae8; color: #9c2b23; }
.pill-warning { background: #f8efe2; color: #8a5710; }
.pill-mismatch { background: #f5eefb; color: #643591; }
.joint-banner {
  border-radius: 10px;
  padding: 0.65rem 0.9rem;
  margin-top: 0.65rem;
  font-size: 0.88rem;
  border: 1px solid var(--line);
  background: #f6fafb;
  color: var(--ink);
}
.joint-banner.is-feasible {
  background: #e9f7f0;
  border-color: #b7dcc8;
  color: #0d5a3b;
}
.joint-banner.is-infeasible {
  background: #fdf6ea;
  border-color: #ead3aa;
  color: #7c4d0d;
}
.exp-load-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.6rem;
}
.exp-load-row input[type="text"] {
  flex: 1 1 16rem;
  min-width: 12rem;
  padding: 0.48rem 0.7rem;
}
.exp-summary-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem 1rem;
  margin-bottom: 0.6rem;
}
.exp-summary-head h2 { margin: 0; }
.redline-list { display: flex; flex-direction: column; gap: 0.55rem; }
.redline-card {
  border: 1px solid var(--line);
  border-radius: 10px;
  padding: 0.65rem 0.85rem;
  background: #fbfcfc;
}
.redline-card.is-blocker {
  border-color: #ebc6c2;
  background: #fdf6f5;
}
.redline-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
  margin-bottom: 0.25rem;
}
.redline-meta { font-size: 0.82rem; color: var(--muted); margin-top: 0.2rem; }
.exp-inline-check {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  font-size: 0.86rem;
  color: var(--ink);
}
#expProposalBody p, #mechanism-body p, #abstain-text p { margin: 0.35rem 0; }
#expProposalBody ul, #mechanism-body ul, #abstain-text ul,
#expProposalBody ol, #mechanism-body ol, #abstain-text ol { margin: 0.45rem 0 0.55rem; padding-left: 1.35rem; }
#expProposalBody li, #mechanism-body li, #abstain-text li { margin: 0.25rem 0; }
#expProposalBody strong, #mechanism-body strong, #abstain-text strong { font-weight: 680; color: var(--ink); }
#expProposalBody h2, #mechanism-body h2, #abstain-text h2 { margin: 0.85rem 0 0.4rem; font-size: 1.05rem; font-weight: 700; color: var(--ink); }
#expProposalBody h3, #mechanism-body h3, #abstain-text h3 { margin: 0.75rem 0 0.35rem; font-size: 0.96rem; font-weight: 680; color: #1f4f4d; }
#expProposalBody h4, #mechanism-body h4, #abstain-text h4 { margin: 0.6rem 0 0.25rem; font-size: 0.9rem; font-weight: 650; color: var(--muted); }
#expProposalBody hr, #mechanism-body hr, #abstain-text hr { border: 0; border-top: 1px solid var(--line); margin: 0.8rem 0; }
#expProposalBody code, #mechanism-body code, #abstain-text code {
  font-family: Consolas, "Cascadia Mono", "Sarasa Mono SC", monospace;
  font-size: 0.84em;
  background: #edf3f4;
  border-radius: 4px;
  padding: 0.08rem 0.32rem;
}
.md-table { margin: 0.55rem 0 0.7rem; font-size: 0.88rem; }
.md-table th { background: #f2f7f8; font-weight: 650; color: var(--ink); }
.abstain-badge, .tag.warning { background: #f8efe2; color: #8a5710; }
.tag { background: var(--teal-soft); color: #0f5c59; }
.cond-tags { display: flex; flex-wrap: wrap; gap: 0.28rem; align-items: center; }
.cond-tag {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  padding: 0.1rem 0.48rem;
  font-size: 0.78rem;
  line-height: 1.35;
  background: var(--teal-soft);
  border: 1px solid #cce3e1;
  color: #0f5c59;
  white-space: nowrap;
}
.cond-tag-diff {
  background: #fdf3df;
  border-color: #ecd3a1;
  color: #8a5710;
  font-weight: 650;
}
.multi-condition-note {
  margin: 0.45rem 0 0.65rem;
  padding: 0.55rem 0.85rem;
  border-radius: 10px;
  border: 1px solid #ead3aa;
  background: #fdf6ea;
  color: #7c4d0d;
  font-size: 0.85rem;
  line-height: 1.45;
}
.meta { color: var(--muted); font-variant-numeric: tabular-nums; font-size: 0.85rem; }
.query-echo { margin: 0.7rem 0 0; font-weight: 650; }
.abstain-card, .error-card {
  border-radius: 12px;
  padding: 0.85rem 1rem;
  margin-top: 0.9rem;
}
.abstain-card { background: #fbf8f3; border: 1px solid #eadfcb; color: #4e4336; }
.error-card { background: #fbf6f4; border: 1px solid #eddcd6; color: #6d4038; }
.section-gap { margin-top: 1.1rem; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 0.92rem; }
th, td {
  border-bottom: 1px solid var(--line);
  padding: 0.55rem 0.65rem;
  vertical-align: top;
  text-align: left;
}
th { font-size: 0.75rem; letter-spacing: 0.01em; color: var(--muted); background: #f6fafb; }
.cite-pill {
  display: inline-flex;
  align-items: center;
  max-width: 18rem;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  margin: 0.15rem 0.35rem 0.15rem 0;
  padding: 0.12rem 0.55rem;
  border-radius: 999px;
  border: 1px solid #b7d4d2;
  background: #f3faf9;
  color: #0f5c59;
  font-size: 0.78rem;
  cursor: pointer;
  vertical-align: baseline;
}
.cite-pill.unverified { border-color: #e2d2b0; background: #fbf7ef; color: #7a5b24; }
.cite-pill.verified { border-color: #b7d7c4; background: #f1faf4; color: #14643a; }
.cite-pill:disabled { opacity: 0.55; cursor: default; }
#mechanism-body p, #abstain-text p { margin: 0.35rem 0; }
#mechanism-body ul, #abstain-text ul { margin: 0.45rem 0 0.55rem; padding-left: 1.35rem; }
#mechanism-body li, #abstain-text li { margin: 0.25rem 0; }
#mechanism-body strong, #abstain-text strong { font-weight: 680; color: var(--ink); }
.history-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 0.25rem; }
.history-item {
  width: 100%;
  text-align: left;
  border: 1px solid transparent;
  background: transparent;
  padding: 0.45rem 0.45rem;
  border-radius: 8px;
  cursor: pointer;
  color: inherit;
}
.history-item:hover, .history-item.is-active { background: var(--teal-soft); }
.evidence-root { position: fixed; inset: 0; z-index: 30; }
.evidence-backdrop { position: absolute; inset: 0; border: 0; background: rgba(18, 42, 48, 0.28); }
.drawer {
  position: absolute;
  top: 0;
  right: 0;
  height: 100%;
  width: min(36rem, 100%);
  background: #fff;
  box-shadow: -12px 0 32px rgba(18, 42, 48, 0.12);
  overflow: auto;
  padding: 1.15rem 1.2rem 2rem;
}
.drawer-head { display: flex; justify-content: space-between; gap: 1rem; align-items: flex-start; }
.icon-button {
  border: 1px solid var(--line);
  background: #fff;
  border-radius: 8px;
  padding: 0.2rem 0.55rem;
  cursor: pointer;
}
.meta-grid, .audit-list {
  display: grid;
  grid-template-columns: 8.5rem minmax(0, 1fr);
  gap: 0.35rem 0.75rem;
  margin: 0.8rem 0 0;
}
.meta-grid dt, .audit-list dt { color: var(--muted); font-size: 0.8rem; }
.meta-grid dd, .audit-list dd { margin: 0; overflow-wrap: anywhere; }
pre, .evidence-text {
  white-space: pre-wrap;
  word-break: break-word;
  font-family: Consolas, "Cascadia Mono", "Sarasa Mono SC", monospace;
  font-size: 0.84rem;
  background: #f6fafb;
  border-radius: 10px;
  padding: 0.75rem;
  margin: 0.4rem 0 0;
}
.drawer table td { font-size: 0.82rem; }
.api-key-input {
  width: 13.5rem;
  max-width: 100%;
  padding: 0.25rem 0.65rem;
  font-size: 0.82rem;
  border-radius: 999px;
  background: #f8fbfb;
}
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}
.exp-discover-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.55rem;
  margin-bottom: 0.65rem;
}
.exp-discover-row select {
  flex: 1 1 16rem;
  min-width: 12rem;
  padding: 0.42rem 0.65rem;
}
.btn-secondary {
  font: inherit;
  font-size: 0.88rem;
  font-weight: 600;
  border: 1px solid #b7d4d2;
  background: #f3faf9;
  color: #0f5c59;
  border-radius: 999px;
  padding: 0.42rem 0.95rem;
  cursor: pointer;
}
.btn-secondary:hover:not(:disabled) { background: #e3f3f1; border-color: var(--teal); }
.btn-secondary:disabled { opacity: 0.5; cursor: default; }
.btn-danger {
  font: inherit;
  font-size: 0.88rem;
  font-weight: 600;
  border: 1px solid #dfb7b2;
  background: #fdf2f0;
  color: #9c2b23;
  border-radius: 999px;
  padding: 0.45rem 1rem;
  cursor: pointer;
}
.btn-danger:hover:not(:disabled) { background: #f8e1dd; border-color: #c78b83; }
.btn-danger:disabled { opacity: 0.5; cursor: default; }
.primary:disabled { cursor: default; }
.dropzone {
  margin-top: 0.7rem;
  padding: 1.15rem 1rem;
  border: 2px dashed #b9d1d5;
  border-radius: 12px;
  background: #f8fbfc;
  text-align: center;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.dropzone:hover, .dropzone:focus-visible {
  border-color: var(--teal);
  background: #f0f9f8;
  outline: none;
}
.dropzone.is-dragover {
  border-color: var(--teal);
  background: #e3f4f2;
}
.dropzone-title { font-weight: 620; color: #1f4f4d; }
.dropzone-meta { margin-top: 0.35rem; font-size: 0.83rem; }
.import-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.65rem;
  margin-top: 0.75rem;
}
.import-summary-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
  margin-bottom: 0.65rem;
}
.badge-safe { background: #e5f6ee; color: #0d6a45; }
.badge-error { background: #fbeae8; color: #9c2b23; }
.review-filter-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(11rem, 1fr));
  gap: 0.65rem 0.85rem;
  align-items: end;
}
.review-filter-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.55rem;
  margin-top: 0.75rem;
}
.review-row.is-selected td { background: #eef8f7; }
.pager-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  margin-top: 0.75rem;
}
.review-edit-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(11.5rem, 1fr));
  gap: 0.65rem 0.85rem;
  margin-top: 0.85rem;
}
.review-action-buttons {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
  margin-top: 0.85rem;
}
.conflict-box {
  margin-top: 0.85rem;
  padding: 0.8rem 0.95rem;
  border-radius: 10px;
  border: 1px solid #e3b4ad;
  background: #fdf4f2;
  color: #6f2a22;
}
.conflict-box h3 { margin: 0 0 0.35rem; font-size: 0.92rem; color: #8c271e; }
.conflict-ids { display: flex; flex-wrap: wrap; gap: 0.35rem; margin: 0.45rem 0; }
.ok-banner {
  margin-top: 0.75rem;
  padding: 0.65rem 0.9rem;
  border-radius: 10px;
  border: 1px solid #b7dcc8;
  background: #e9f7f0;
  color: #0d5a3b;
  font-size: 0.88rem;
}
.payload-pre { max-height: 14rem; overflow: auto; }
.clone-meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
  gap: 0.65rem 0.85rem;
  margin-bottom: 0.75rem;
}
.clone-subhead {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  margin: 0.85rem 0 0.45rem;
}
.clone-subhead h3 { margin: 0; }
.clone-table input, .clone-table select {
  width: 100%;
  min-width: 5.5rem;
  padding: 0.28rem 0.45rem;
  font-size: 0.86rem;
}
.wt-meter-ok { background: #e5f6ee; color: #0d6a45; font-weight: 650; }
.wt-meter-bad { background: #fbeae8; color: #9c2b23; font-weight: 650; }
.draft-file-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.6rem 0.9rem;
}
.draft-file-row input[type="file"] {
  padding: 0.35rem 0.5rem;
  font-size: 0.86rem;
  max-width: 100%;
}
.draft-json-area {
  min-height: 13rem;
  font-family: Consolas, "Cascadia Mono", "Sarasa Mono SC", monospace;
  font-size: 0.84rem;
  line-height: 1.45;
  background: #f6fafb;
}
.doe-badge-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
}
.btn-xs {
  font: inherit;
  font-size: 0.78rem;
  border: 1px solid #b7d4d2;
  background: #f3faf9;
  color: #0f5c59;
  border-radius: 999px;
  padding: 0.16rem 0.6rem;
  cursor: pointer;
  white-space: nowrap;
}
.btn-xs:hover:not(:disabled) { background: #e3f3f1; border-color: var(--teal); }
.btn-xs.is-danger {
  border-color: #dfb7b2;
  background: #fdf2f0;
  color: #9c2b23;
}
.btn-xs.is-danger:hover:not(:disabled) { background: #f8e1dd; border-color: #c78b83; }
@media (max-width: 900px) {
  .layout { grid-template-columns: 1fr; }
  .top-actions { margin-left: 0; }
  .field.check { padding-top: 0; }
}
</style>
</head>
<body>
<header class="topbar">
  <h1>%%TITLE%%</h1>
  <div class="badges">
    <span class="badge" title="active_profile: %%PROFILE%%">Profile %%PROFILE%%</span>
    <span class="badge" title="db_name: %%DB_NAME%%">DB %%DB_NAME%%</span>
    <span class="badge" title="collection_name: %%COLLECTION%%">Collection %%COLLECTION%%</span>
  </div>
  <div class="top-actions">
    <input id="api-key-input" type="password" class="api-key-input" autocomplete="off" spellcheck="false" placeholder="可选 API Key（鉴权模式）" aria-label="可选 API Key">
    <button type="button" id="ready-indicator" class="status checking" title="postgres: checking · milvus: checking · outbox: checking">
      <span class="dot" aria-hidden="true"></span>
      <span id="ready-label">checking</span>
    </button>
    <a class="docs-link" href="/docs">Swagger</a>
  </div>
</header>
<nav class="tabbar" role="tablist" aria-label="工作台视图">
  <button type="button" role="tab" id="tab-qa" class="tab-btn is-active" aria-selected="true" aria-controls="panel-qa">知识库问答 (Mode A/B/C)</button>
  <button type="button" role="tab" id="tab-exp" class="tab-btn" aria-selected="false" aria-controls="panel-exp">课题实验复盘 &amp; 方案建议 (Mode D)</button>
  <button type="button" role="tab" id="tab-review" class="tab-btn" aria-selected="false" aria-controls="panel-review">人工审核工作台 (Review)</button>
</nav>
<main class="shell">
  <div id="panel-qa" role="tabpanel" aria-labelledby="tab-qa">
  <div class="layout">
    <div class="stack">
      <section class="card" aria-labelledby="ask-heading">
        <h2 id="ask-heading">提问</h2>
        <form id="query-form">
          <textarea id="query-text" name="query" required spellcheck="false" placeholder="输入牌号物性、筛选条件或机理问题"></textarea>
          <div class="ask-row">
            <p class="hint">Ctrl+Enter 或 Cmd+Enter 提交。数字只来自门控物性，机理句保留原文引用。</p>
            <div class="action-group">
              <button type="button" class="btn-cancel" id="ask-cancel" hidden>取消</button>
              <button type="submit" class="primary" id="ask-button">
                <span class="spinner" id="ask-spinner" hidden></span>
                <span id="ask-label">提问</span>
              </button>
            </div>
          </div>
          <div class="context-row">
            <label class="exp-inline-check" for="use-context">
              <input id="use-context" type="checkbox" checked>
              连续追问上下文
            </label>
            <span id="context-count" class="badge">0 轮</span>
            <button type="button" class="btn-subtle" id="clear-context-btn" disabled>清空上下文</button>
          </div>
        </form>
        <div class="chips" aria-label="示例问题">
          <button type="button" class="example-chip">Zytel 70G33L 的干态拉伸强度是多少？</button>
          <button type="button" class="example-chip">筛选干态拉伸强度不低于 150 MPa 且热变形温度高于 200 °C 的 PA66 牌号</button>
          <button type="button" class="example-chip">为什么聚乳酸在水热条件下会发生全量解聚？</button>
          <button type="button" class="example-chip">筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释玻纤增强机理</button>
          <button type="button" class="example-chip">PVC tensile strength >= 50 MPa</button>
        </div>
        <details id="advanced">
          <summary>高级选项</summary>
          <div class="advanced-grid">
            <label class="field" for="experiment-id">experiment_id
              <select id="experiment-id">
                <option value="E4b" selected>E4b</option>
                <option value="E0">E0</option>
                <option value="E1">E1</option>
                <option value="E2a">E2a</option>
                <option value="E2b">E2b</option>
                <option value="E3">E3</option>
                <option value="E4a">E4a</option>
              </select>
            </label>
            <label class="field" for="caller-scope">caller_scope_filter
              <input id="caller-scope" type="text" value="public" spellcheck="false">
            </label>
            <label class="field" for="top-k">top_k
              <input id="top-k" type="number" min="1" max="20" step="1" value="5">
            </label>
            <label class="field check" for="allow-cross">allow_cross_doc_join
              <input id="allow-cross" type="checkbox">
            </label>
            <label class="field check" for="verifyAnswer">二阶段忠实度核验（关闭进入快速模式）
              <input id="verifyAnswer" type="checkbox"%%DEFAULT_VERIFY_CHECKED%% data-default-verify="%%DEFAULT_VERIFY_BOOL%%">
            </label>
          </div>
        </details>
      </section>
      <section class="card" id="answer-panel" aria-live="polite" aria-busy="false">
        <h2>回答</h2>
        <div id="stream-stage-bar" class="stage-bar" hidden aria-live="polite">
          <div class="stage-pills">
            <span class="stage-pill" data-stage="routing">路由</span>
            <span class="stage-pill" data-stage="retrieving">召回</span>
            <span class="stage-pill" data-stage="reranking">精排</span>
            <span class="stage-pill" data-stage="synthesizing">生成</span>
            <span class="stage-pill" data-stage="verifying">核验</span>
          </div>
          <span id="stream-stage-label" class="stage-label"></span>
        </div>
        <div id="liveStreamPreview" class="live-stream-preview" hidden aria-live="polite">
          <div id="liveStructuredWrap" class="live-section" hidden>
            <div class="live-section-head">
              <h3>结构化物性</h3>
              <span id="liveStructuredBadge" class="badge">硬门控物性已先出</span>
            </div>
            <div id="liveMultiConditionNote" class="multi-condition-note" hidden></div>
            <div id="liveStructuredTableWrap" class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th scope="col">牌号 (canonical_grade)</th>
                    <th scope="col">物性 (property_name_std)</th>
                    <th scope="col">原始值与单位</th>
                    <th scope="col">SI 区间</th>
                    <th scope="col">状态/标准/条件</th>
                    <th scope="col">可信度/来源</th>
                  </tr>
                </thead>
                <tbody id="liveStructuredBody"></tbody>
              </table>
            </div>
            <div id="liveStructuredFallback" hidden></div>
          </div>
          <details id="liveEvidenceWrap" class="live-section" hidden>
            <summary id="liveEvidenceSummary">原文直摘速览（零改写对照）</summary>
            <div id="liveEvidenceList" class="live-evidence-list"></div>
          </details>
          <div id="liveMechanismWrap" class="live-section" hidden>
            <div class="live-section-head">
              <h3>文献机理</h3>
              <span id="liveVerifyBadge" class="verify-badge verify-pending">机理草稿生成中 · 待二阶段事实核验</span>
            </div>
            <div id="liveMechanismBody"></div>
          </div>
        </div>
        <p id="answer-empty" class="muted">提交问题后，模式、物性表、机理和引用会显示在这里。</p>
        <div id="answer-error" class="error-card" hidden></div>
        <div id="answer-result" hidden>
          <div class="answer-head">
            <span id="mode-pill" class="mode-pill">Mode</span>
            <span id="elapsed" class="meta"></span>
            <span id="fast-mode-badge" class="tag" hidden>快速模式</span>
            <span id="answerVerifyBadge" class="verify-badge" hidden></span>
            <span id="abstain-badge" class="abstain-badge" hidden></span>
          </div>
          <div id="trigger-reasons" class="tag-row" hidden></div>
          <div id="warnings" class="tag-row" hidden></div>
          <p id="answer-query" class="query-echo"></p>
          <p id="answer-resolved-query" class="resolved-note" hidden></p>
          <div id="abstain-card" class="abstain-card" hidden>
            <h3>未能给出可交付结论</h3>
            <p id="abstain-reason"></p>
            <div id="abstain-text"></div>
          </div>
          <div id="facts-section" class="section-gap" hidden>
            <h3>结构化物性</h3>
            <div id="multi-condition-note" class="multi-condition-note" hidden></div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th scope="col">牌号 (canonical_grade)</th>
                    <th scope="col">物性 (property_name_std)</th>
                    <th scope="col">原始值与单位</th>
                    <th scope="col">SI 区间</th>
                    <th scope="col">状态/标准/条件</th>
                    <th scope="col">可信度/来源</th>
                  </tr>
                </thead>
                <tbody id="facts-body"></tbody>
              </table>
            </div>
          </div>
          <div id="mechanism-section" class="section-gap" hidden>
            <h3>文献机理</h3>
            <div id="mechanism-body"></div>
          </div>
          <div id="citation-section" class="section-gap" hidden>
            <h3>引用</h3>
            <div id="citation-list"></div>
          </div>
        </div>
      </section>
    </div>
    <aside class="card" aria-labelledby="history-heading">
      <h2 id="history-heading">会话记录</h2>
      <p id="history-empty" class="muted">本次打开页面后的提问会留在这里，可再次查看。</p>
      <ol id="history-list" class="history-list"></ol>
    </aside>
  </div>
  </div>
  <div id="panel-exp" role="tabpanel" aria-labelledby="tab-exp" hidden>
    <div class="stack">
      <section class="card" aria-labelledby="exp-load-heading">
        <h2 id="exp-load-heading">课题实验复盘 &amp; 方案建议 (Mode D)</h2>
        <div class="exp-discover-row">
          <select id="expProjectSelect" aria-label="已授权课题列表">
            <option value="">— 选择已授权课题 —</option>
          </select>
          <button type="button" class="btn-secondary" id="expRefreshProjectsBtn">刷新列表</button>
          <span id="expProjectListHint" class="hint"></span>
        </div>
        <div class="exp-load-row">
          <input id="expProjectCode" type="text" placeholder="如 pa66_fr_demo" spellcheck="false" aria-label="课题代号">
          <button type="button" class="primary" id="expLoadBtn">加载课题看板</button>
        </div>
        <p id="expStatus" class="hint" hidden></p>
        <div id="expError" class="error-card" hidden></div>
      </section>
      <section class="card" id="expImportCard" aria-labelledby="exp-import-heading">
        <div class="exp-summary-head">
          <h2 id="exp-import-heading">模板下载与实验数据导入 (.xlsx / .json)</h2>
          <div class="action-group">
            <button type="button" class="btn-secondary" id="expDownloadSampleBtn">下载示例模板 .xlsx</button>
            <button type="button" class="btn-secondary" id="expDownloadBlankBtn">下载空白模板 .xlsx</button>
          </div>
        </div>
        <input id="expFileInput" type="file" accept=".xlsx,.json" class="sr-only">
        <div id="expDropzone" class="dropzone" role="button" tabindex="0" aria-label="拖拽或点击选择 .xlsx 或 .json 实验数据文件">
          <div class="dropzone-title">拖拽 .xlsx / .json 文件到此处，或点击选择文件</div>
          <div id="expFileMeta" class="dropzone-meta muted">未选择文件</div>
        </div>
        <div class="import-actions">
          <label class="exp-inline-check" for="expSyncAfterImport">
            <input id="expSyncAfterImport" type="checkbox" checked>
            入库后自动同步索引
          </label>
          <div class="action-group">
            <button type="button" class="btn-secondary" id="expDryRunBtn" disabled>预检校验 (Dry-Run)</button>
            <button type="button" class="primary" id="expConfirmImportBtn" disabled>确认正式入库</button>
          </div>
        </div>
        <p id="expImportStatus" class="hint" hidden></p>
        <div id="expImportError" class="error-card" hidden></div>
        <div id="expImportResult" class="section-gap" hidden></div>
      </section>
      <section class="card" id="expSummaryCard" hidden>
        <div class="exp-summary-head">
          <h2 id="expTitle">—</h2>
          <div class="badges">
            <span class="badge" id="expFamily">—</span>
            <span class="badge" id="expRunCount">0 runs</span>
            <span class="badge" id="expScope">—</span>
            <span class="badge" id="expProjectStatus">—</span>
          </div>
        </div>
        <div id="expJointBanner" class="joint-banner" hidden></div>
        <div class="section-gap">
          <h3>目标差距表 (Target Gaps)</h3>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">物性</th>
                  <th scope="col">目标</th>
                  <th scope="col">最优轮次 / 实测值</th>
                  <th scope="col">达标</th>
                  <th scope="col">差距说明</th>
                </tr>
              </thead>
              <tbody id="expGapsBody"></tbody>
            </table>
          </div>
        </div>
        <div class="section-gap">
          <h3>迭代敏感度表 (Lineage Deltas)</h3>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">迭代路径</th>
                  <th scope="col">配方变化</th>
                  <th scope="col">工艺变化</th>
                  <th scope="col">性能变化</th>
                  <th scope="col">子轮状态</th>
                </tr>
              </thead>
              <tbody id="expDeltasBody"></tbody>
            </table>
          </div>
        </div>
        <div class="section-gap">
          <h3>历史红线与失败归因 (Redlines)</h3>
          <div id="expRedlinesList" class="redline-list"></div>
        </div>
      </section>
      <section class="card" id="expDoeSection" aria-labelledby="exp-doe-heading">
        <div class="exp-summary-head">
          <h2 id="exp-doe-heading">确定性实验设计建议 (DoE)</h2>
          <div class="doe-badge-row">
            <span class="badge" id="expDoeMethod">—</span>
            <span class="badge" id="expDoeConfidence">—</span>
            <button type="button" class="btn-secondary" id="expLoadDoeBtn">生成确定性 DoE 建议</button>
          </div>
        </div>
        <p id="expDoeStatus" class="hint" hidden></p>
        <div id="expDoeError" class="error-card" hidden></div>
        <p id="expDoeRationale" class="muted" hidden></p>
        <div class="section-gap">
          <h3>因子敏感度分析</h3>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">因子</th>
                  <th scope="col">取值区间</th>
                  <th scope="col">估计效应 / 敏感度</th>
                  <th scope="col">建议方向 / 说明</th>
                </tr>
              </thead>
              <tbody id="expDoeFactorsBody">
                <tr><td colspan="4" class="muted">点击“生成确定性 DoE 建议”或运行 Mode D 建议后自动填充。</td></tr>
              </tbody>
            </table>
          </div>
        </div>
        <div class="section-gap">
          <h3>候选 DoE 试验点</h3>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">候选编号</th>
                  <th scope="col">配方 (wt%)</th>
                  <th scope="col">工艺设定</th>
                  <th scope="col">策略 / 评分 / 说明</th>
                  <th scope="col">操作</th>
                </tr>
              </thead>
              <tbody id="expDoeCandidatesBody">
                <tr><td colspan="5" class="muted">暂无候选 DoE 试验点。</td></tr>
              </tbody>
            </table>
          </div>
        </div>
      </section>
      <section class="card" id="expCloneCard" aria-labelledby="exp-clone-heading">
        <div class="exp-summary-head">
          <h2 id="exp-clone-heading">克隆与微调历史批次 (Clone &amp; Tweak)</h2>
          <span id="expCloneWtSum" class="badge">当前 wt% 合计：0.00%</span>
        </div>
        <div class="clone-meta-grid">
          <label class="field" for="expCloneParentSelect">父批次 (parent_run_code)
            <select id="expCloneParentSelect" aria-label="父批次">
              <option value="">— 选择历史批次（可选） —</option>
            </select>
          </label>
          <label class="field" for="expCloneNewCode">新批次编号 (new_run_code)
            <input id="expCloneNewCode" type="text" placeholder="如 Run-04" spellcheck="false">
          </label>
          <label class="field" for="expCloneStatus">批次状态 (overall_status)
            <select id="expCloneStatus">
              <option value="pending_test" selected>pending_test</option>
              <option value="completed">completed</option>
              <option value="passed">passed</option>
              <option value="partial">partial</option>
              <option value="failed">failed</option>
              <option value="aborted">aborted</option>
            </select>
          </label>
          <label class="field" for="expCloneHypothesis">优化假设 (hypothesis_text)
            <input id="expCloneHypothesis" type="text" placeholder="如：小幅下调阻燃剂并微调注塑温度" spellcheck="false">
          </label>
        </div>
        <div class="clone-subhead">
          <h3>配方组分 (Formulation)</h3>
          <button type="button" class="btn-secondary" id="expCloneAddCompBtn">+ 添加组分</button>
        </div>
        <div class="table-wrap">
          <table class="clone-table">
            <thead>
              <tr>
                <th scope="col">角色</th>
                <th scope="col">物料名称</th>
                <th scope="col">用量</th>
                <th scope="col">单位</th>
                <th scope="col">操作</th>
              </tr>
            </thead>
            <tbody id="expCloneFormBody"></tbody>
          </table>
        </div>
        <div class="clone-subhead">
          <h3>工艺参数 (Process Params)</h3>
          <button type="button" class="btn-secondary" id="expCloneAddProcBtn">+ 添加工艺</button>
        </div>
        <div class="table-wrap">
          <table class="clone-table">
            <thead>
              <tr>
                <th scope="col">工段</th>
                <th scope="col">参数名</th>
                <th scope="col">设定值</th>
                <th scope="col">单位</th>
                <th scope="col">操作</th>
              </tr>
            </thead>
            <tbody id="expCloneProcBody"></tbody>
          </table>
        </div>
        <div class="import-actions">
          <span class="hint">修改配方或工艺后请先预检谱系与配方守恒，再提交新批次。</span>
          <div class="action-group">
            <button type="button" class="btn-secondary" id="expCloneDryRunBtn">预检谱系与配方守恒</button>
            <button type="button" class="primary" id="expCloneSubmitBtn" disabled>确认提交新批次</button>
          </div>
        </div>
        <p id="expCloneStatusMsg" class="hint" hidden></p>
        <div id="expCloneError" class="error-card" hidden></div>
        <div id="expCloneResult" class="section-gap" hidden></div>
      </section>
      <section class="card" id="expReportDraftCard" aria-labelledby="exp-report-heading">
        <div class="exp-summary-head">
          <h2 id="exp-report-heading">非标周报半自动抽取（进入待审队列）</h2>
          <span class="badge">支持 .docx / .pdf / .txt / .md</span>
        </div>
        <div class="draft-file-row">
          <input id="expReportFileInput" type="file" accept=".docx,.pdf,.txt,.md" aria-label="选择非标实验周报文件">
          <label class="exp-inline-check" for="expReportUseLlm">
            <input id="expReportUseLlm" type="checkbox" checked>
            启用 LLM 抽取（离线自动降级为启发式）
          </label>
          <button type="button" class="primary" id="expReportExtractBtn">抽取候选实验草稿（进入待审队列）</button>
        </div>
        <p id="expReportStatus" class="hint" hidden></p>
        <div id="expReportError" class="error-card" hidden></div>
        <div id="expReportDraftPreview" class="section-gap" hidden>
          <div class="import-summary-row" id="expReportDraftBadges"></div>
          <div id="expReportDraftIssues" class="tag-row" hidden></div>
          <label class="field section-gap" for="expReportDraftJson">候选草稿 JSON（请人工核对并可直接修改）
            <textarea id="expReportDraftJson" class="draft-json-area" spellcheck="false"></textarea>
          </label>
          <label class="field section-gap" for="expReportConfirmNote">人工复核备注 (reviewer_note)
            <input id="expReportConfirmNote" type="text" placeholder="可选：记录核对说明或驳回原因" spellcheck="false">
          </label>
          <div class="review-action-buttons">
            <button type="button" class="primary" id="expReportConfirmBtn">人工确认并正式入库</button>
            <button type="button" class="btn-danger" id="expReportDismissBtn">驳回/放弃草稿</button>
          </div>
          <div id="expReportActionStatus" class="ok-banner" hidden></div>
        </div>
      </section>
      <section class="card" aria-labelledby="exp-advise-heading">
        <h2 id="exp-advise-heading">生成下轮实验方案</h2>
        <form id="expAdviseForm">
          <textarea id="expQueryInput" spellcheck="false" placeholder="描述下一轮优化目标或工艺约束，例如：在保持 UL94 V-0 的前提下如何把拉伸强度提到 135 MPa 以上？"></textarea>
          <div class="ask-row">
            <label class="exp-inline-check" for="expIncludeLit">
              <input id="expIncludeLit" type="checkbox" checked>
              结合公共文献机理检索
            </label>
            <div class="action-group">
              <button type="button" class="btn-cancel" id="expAdviseCancel" hidden>取消</button>
              <button type="submit" class="primary" id="expAdviseBtn">
                <span class="spinner" id="expAdviseSpinner" hidden></span>
                <span id="expAdviseLabel">生成下轮实验方案</span>
              </button>
            </div>
          </div>
        </form>
        <p id="expAdviseStatus" class="hint" hidden aria-live="polite"></p>
        <div id="expAdviseError" class="error-card" hidden></div>
        <div id="expResultCard" class="section-gap" hidden>
          <div class="answer-head">
            <span class="mode-pill mode-D">Mode D</span>
            <span id="expVerifyBadge" class="verify-badge verify-pending" hidden></span>
            <span id="expAbstainBadge" class="abstain-badge" hidden></span>
          </div>
          <div id="expWarnings" class="tag-row" hidden></div>
          <div id="expProposalBody" class="section-gap"></div>
          <div id="expLitSection" class="section-gap" hidden>
            <h3>外部文献参考</h3>
            <div id="expLitList"></div>
          </div>
        </div>
      </section>
    </div>
  </div>
  <div id="panel-review" role="tabpanel" aria-labelledby="tab-review" hidden>
    <div class="stack">
      <section class="card" id="reviewFilterCard" aria-labelledby="review-heading">
        <div class="exp-summary-head">
          <h2 id="review-heading">人工审核工作台 (Pending Review)</h2>
          <span id="reviewTotalBadge" class="badge">共 0 条</span>
        </div>
        <div class="review-filter-grid">
          <label class="field" for="reviewStatusSelect">状态
            <select id="reviewStatusSelect">
              <option value="open" selected>open</option>
              <option value="resolved">resolved</option>
              <option value="dismissed">dismissed</option>
            </select>
          </label>
          <label class="field" for="reviewScopeInput">caller_scope_filter
            <input id="reviewScopeInput" type="text" value="public" spellcheck="false">
          </label>
          <label class="field" for="reviewDocIdInput">doc_id（可选）
            <input id="reviewDocIdInput" type="text" placeholder="按文档 ID 筛选" spellcheck="false">
          </label>
          <label class="field" for="reviewReasonInput">reason_code（可选）
            <input id="reviewReasonInput" type="text" placeholder="按原因码筛选" spellcheck="false">
          </label>
        </div>
        <div class="review-filter-actions">
          <label class="exp-inline-check" for="reviewSafeOnly">
            <input id="reviewSafeOnly" type="checkbox">
            仅看安全延迟项
          </label>
          <button type="button" class="primary" id="reviewLoadBtn">刷新队列</button>
          <span id="reviewStatus" class="hint" hidden></span>
        </div>
        <div id="reviewError" class="error-card" hidden></div>
      </section>
      <section class="card" aria-labelledby="review-queue-heading">
        <h2 id="review-queue-heading">待审队列</h2>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th scope="col">review_id</th>
                <th scope="col">来源文档</th>
                <th scope="col">牌号</th>
                <th scope="col">物性</th>
                <th scope="col">原始值 / 单位 / 角色 / 工况</th>
                <th scope="col">原因码</th>
                <th scope="col">操作</th>
              </tr>
            </thead>
            <tbody id="reviewTableBody"></tbody>
          </table>
        </div>
        <div class="pager-row">
          <span id="reviewPageInfo" class="muted">第 1 页</span>
          <div class="action-group">
            <button type="button" class="btn-secondary" id="reviewPrevBtn" disabled>上一页</button>
            <button type="button" class="btn-secondary" id="reviewNextBtn" disabled>下一页</button>
          </div>
        </div>
      </section>
      <section class="card" id="reviewActionCard" hidden aria-labelledby="review-action-heading">
        <div class="exp-summary-head">
          <h2 id="review-action-heading">审核详情与裁决</h2>
          <button type="button" class="icon-button" id="reviewActionCloseBtn">收起</button>
        </div>
        <dl class="meta-grid" id="reviewActionMeta"></dl>
        <div class="section-gap">
          <h3>payload_json</h3>
          <pre id="reviewPayloadPre" class="payload-pre"></pre>
        </div>
        <div class="review-edit-grid">
          <label class="field" for="reviewEditValue">raw_value_str
            <input id="reviewEditValue" type="text" spellcheck="false">
          </label>
          <label class="field" for="reviewEditUnit">raw_unit
            <input id="reviewEditUnit" type="text" spellcheck="false">
          </label>
          <label class="field" for="reviewEditRole">value_role
            <select id="reviewEditRole">
              <option value="typical">typical</option>
              <option value="nominal">nominal</option>
              <option value="min">min</option>
              <option value="max">max</option>
              <option value="unspecified">unspecified</option>
            </select>
          </label>
          <label class="field" for="reviewEditState">condition_state
            <select id="reviewEditState">
              <option value="dry">dry</option>
              <option value="conditioned">conditioned</option>
              <option value="unspecified">unspecified</option>
            </select>
          </label>
        </div>
        <label class="field section-gap" for="reviewNoteInput">reviewer_note
          <input id="reviewNoteInput" type="text" placeholder="可选审核备注（驳回或修订时建议填写原因）" spellcheck="false">
        </label>
        <div id="reviewConflictBox" class="conflict-box" hidden>
          <h3>检测到专家值冲突 (Defense B · 409)</h3>
          <p id="reviewConflictMessage" class="hint"></p>
          <div id="reviewConflictList" class="conflict-ids"></div>
          <label class="exp-inline-check" for="reviewSupersedeCheck">
            <input id="reviewSupersedeCheck" type="checkbox">
            确认覆盖以上冲突专家值 (supersede_existing)
          </label>
        </div>
        <div class="review-action-buttons">
          <button type="button" class="primary" id="reviewApproveBtn">直接通过</button>
          <button type="button" class="btn-secondary" id="reviewEditApproveBtn">修订并通过</button>
          <button type="button" class="btn-danger" id="reviewRejectBtn">驳回</button>
          <button type="button" class="btn-secondary" id="reviewDismissBtn">关闭/忽略 (Dismiss)</button>
        </div>
        <div id="reviewActionStatus" class="ok-banner" hidden></div>
        <div id="reviewActionError" class="error-card" hidden></div>
      </section>
    </div>
  </div>
</main>
<div id="evidence-root" class="evidence-root" hidden>
  <button type="button" class="evidence-backdrop" id="evidence-backdrop" aria-label="关闭证据"></button>
  <aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="ev-heading">
    <div class="drawer-head">
      <div>
        <h2 id="ev-heading">证据来源</h2>
        <p id="ev-status" class="muted" hidden></p>
      </div>
      <button type="button" class="icon-button" id="evidence-close">关闭</button>
    </div>
    <dl class="meta-grid">
      <dt>doc_id</dt><dd id="ev-doc-id">—</dd>
      <dt>file_name</dt><dd id="ev-file-name">—</dd>
      <dt>block_type</dt><dd id="ev-block-type">—</dd>
      <dt>page_no</dt><dd id="ev-page-no">—</dd>
      <dt>section_path</dt><dd id="ev-section-path">—</dd>
    </dl>
    <div class="section-gap">
      <h3>正文</h3>
      <div id="ev-content"></div>
    </div>
    <div id="ev-footnote-section" class="section-gap" hidden>
      <h3>linked_footnote_text</h3>
      <div id="ev-footnote"></div>
    </div>
    <div id="ev-audit-section" class="section-gap" hidden>
      <h3>property_audit</h3>
      <div id="ev-audit"></div>
    </div>
  </aside>
</div>
<noscript><p class="hint">需要启用 JavaScript 才能提问。</p></noscript>
<script>
(function () {
  "use strict";

  var sessionHistory = [];
  var conversationContext = [];
  var selectedHistory = -1;
  var STAGE_ORDER = ["routing", "retrieving", "reranking", "synthesizing", "verifying"];
  var busy = false;
  var readyKnown = false;
  var evidenceSerial = 0;
  var qaAbortController = null;
  var qaTimerId = null;
  var qaStreamSeq = 0;
  var expAbortController = null;
  var expTimerId = null;
  var expStreamSeq = 0;
  var liveDraftText = "";
  var liveDraftActive = false;
  var liveDraftFileNames = Object.create(null);
  var liveVerifyEnabled = true;
  var liveVerifying = false;
  var liveMechanismRaf = null;
  var expStreamText = "";
  var expStreamActive = false;
  var expStreamFileNames = Object.create(null);
  var expStreamRaf = null;
  var loadedProjectCode = "";
  var apiKeyMemory = "";
  var projectsLoaded = false;
  var selectedImportFile = null;
  var dryRunPassed = false;
  var importBusy = false;
  var reviewLoaded = false;
  var reviewBusy = false;
  var reviewLimit = 20;
  var reviewOffset = 0;
  var reviewTotal = 0;
  var reviewItems = [];
  var selectedReviewItem = null;
  var pendingConflictIds = [];
  var reviewQueueSeq = 0;
  var loadedSnapshotRuns = [];
  var cloneDryRunPassed = false;
  var cloneBusy = false;
  var reportDraftReviewId = null;
  var reportDraftProjectCode = "";
  var reportDraftScopeTag = "";
  var reportDraftBusy = false;
  var COMPONENT_ROLES = [
    "matrix", "filler", "flame_retardant", "toughener", "compatibilizer",
    "antioxidant", "lubricant", "curing_agent", "catalyst", "nucleating_agent", "other"
  ];
  var AMOUNT_UNITS = ["wt%", "phr", "mol%", "vol%", "g"];
  var PROCESS_STAGES = [
    "drying", "compounding", "injection", "molding",
    "annealing", "curing", "post_curing", "other"
  ];

  function buildAuthHeaders(baseHeaders) {
    var headers = {};
    if (baseHeaders && typeof baseHeaders === "object") {
      var keys = Object.keys(baseHeaders);
      for (var i = 0; i < keys.length; i += 1) {
        headers[keys[i]] = baseHeaders[keys[i]];
      }
    }
    var trimmed = String(apiKeyMemory || "").trim();
    if (trimmed) headers["X-API-Key"] = trimmed;
    return headers;
  }

  function normalizeProjectCode(raw) {
    return String(raw == null ? "" : raw).trim().toLowerCase().replace(/\s+/g, "_");
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function currentScope() {
    var value = document.getElementById("caller-scope").value.trim();
    return value || "public";
  }

  function setText(id, value) {
    var node = document.getElementById(id);
    if (value == null || value === "") node.textContent = "—";
    else node.textContent = String(value);
  }

  function submitForm() {
    var form = document.getElementById("query-form");
    if (typeof form.requestSubmit === "function") form.requestSubmit();
    else form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  }

  function stopQaTimer() {
    if (qaTimerId !== null) {
      window.clearInterval(qaTimerId);
      qaTimerId = null;
    }
  }

  function setBusy(isBusy, startedMs) {
    document.getElementById("query-text").disabled = isBusy;
    document.getElementById("ask-button").disabled = isBusy;
    document.getElementById("ask-cancel").hidden = !isBusy;
    document.getElementById("ask-spinner").hidden = !isBusy;
    var label = document.getElementById("ask-label");
    stopQaTimer();
    if (isBusy) {
      var origin = startedMs != null ? startedMs : ((window.performance && performance.now) ? performance.now() : Date.now());
      var update = function () {
        var now = (window.performance && performance.now) ? performance.now() : Date.now();
        var sec = Math.max(0, (now - origin) / 1000).toFixed(1);
        label.textContent = "处理中 " + sec + "s...";
      };
      update();
      qaTimerId = window.setInterval(update, 100);
    } else {
      label.textContent = "提问";
    }
    var chips = document.querySelectorAll(".example-chip");
    for (var i = 0; i < chips.length; i += 1) chips[i].disabled = isBusy;
    document.getElementById("answer-panel").setAttribute("aria-busy", isBusy ? "true" : "false");
  }

  function refreshReady(showChecking) {
    var indicator = document.getElementById("ready-indicator");
    var label = document.getElementById("ready-label");
    if (showChecking || !readyKnown) {
      indicator.className = "status checking";
      label.textContent = "checking";
    }
    return fetch("/readyz", { headers: buildAuthHeaders({ Accept: "application/json" }) })
      .then(function (response) { return response.json(); })
      .then(function (data) {
        readyKnown = true;
        var ready = data && data.status === "ready";
        indicator.className = ready ? "status ready" : "status degraded";
        label.textContent = ready ? "ready" : "degraded";
        var postgres = data && data.postgres_ok ? "ok" : "down";
        var milvus = data && data.index_ok ? "ok" : "down";
        var outbox = data && data.outbox_pending != null ? String(data.outbox_pending) : "unknown";
        indicator.title = "postgres: " + postgres + " · milvus: " + milvus + " · outbox: " + outbox;
      })
      .catch(function () {
        readyKnown = true;
        indicator.className = "status degraded";
        label.textContent = "degraded";
        indicator.title = "postgres: unknown · milvus: unknown · outbox: unknown";
      });
  }

  function fillTags(id, values, className) {
    var host = document.getElementById(id);
    clearNode(host);
    var items = [];
    if (Array.isArray(values)) {
      for (var i = 0; i < values.length; i += 1) {
        if (values[i] != null && String(values[i]).trim()) items.push(String(values[i]));
      }
    }
    host.hidden = items.length === 0;
    for (var j = 0; j < items.length; j += 1) {
      var chip = document.createElement("span");
      chip.className = className;
      chip.textContent = items[j];
      host.appendChild(chip);
    }
  }

  function shortFileName(fileName) {
    if (fileName == null) return "";
    var cleaned = String(fileName).replace(/\.pdf$/i, "").replace(/\s+/g, " ").trim();
    if (cleaned.length > 24) return cleaned.slice(0, 23) + "…";
    return cleaned;
  }

  function buildFileNameMap(payload) {
    var map = Object.create(null);
    var citations = payload && Array.isArray(payload.citations) ? payload.citations : [];
    for (var i = 0; i < citations.length; i += 1) {
      var item = citations[i];
      if (item && item.doc_id && item.file_name) {
        map[String(item.doc_id)] = String(item.file_name);
      }
    }
    var facts = payload && payload.query_response
      && payload.query_response.gated_structured_facts
      && payload.query_response.gated_structured_facts.rows;
    if (Array.isArray(facts)) {
      for (var j = 0; j < facts.length; j += 1) {
        var row = facts[j] || {};
        var docId = (row.citation && row.citation.doc_id) || row.doc_id;
        var rowFile = (row.citation && row.citation.file_name) || row.file_name;
        if (docId && rowFile && !map[String(docId)]) {
          map[String(docId)] = String(rowFile);
        }
      }
    }
    return map;
  }

  function citationButton(docId, blockId, pageNo, propId, extraClass, fileNames, directFileName, scopeOverride) {
    var button = document.createElement("button");
    button.type = "button";
    button.className = extraClass ? "cite-pill " + extraClass : "cite-pill";
    var docKey = docId == null ? "" : String(docId);
    var blockKey = blockId == null ? "" : String(blockId);
    var fileName = directFileName || (fileNames && docKey && fileNames[docKey]) || "";
    var pageText = pageNo != null && pageNo !== "" ? "p." + String(pageNo) : "";
    if (fileName) {
      var shortName = shortFileName(fileName);
      button.textContent = pageText ? shortName + " · " + pageText : shortName;
      button.title = String(fileName) + " [" + docKey + "|" + blockKey + "|" + (pageText || "p.?") + "]";
    } else {
      button.textContent = blockKey ? (pageText ? blockKey + " · " + pageText : blockKey) : "引用";
      button.title = docKey;
    }
    button.disabled = !blockKey;
    button.addEventListener("click", function () { openEvidence(blockKey, propId, scopeOverride); });
    return button;
  }

  function appendWithCitations(parent, text, fileNames, scopeOverride) {
    var pattern = /`\[(?:(外部文献)\|)?([^\[\]|\r\n]+)\|([^\[\]|\r\n]+)\|p\.(\d+)\]`|\[(?:(外部文献)\|)?([^\[\]|\r\n]+)\|([^\[\]|\r\n]+)\|p\.(\d+)\]/g;
    var source = String(text == null ? "" : text);
    var last = 0;
    var match = pattern.exec(source);
    while (match) {
      if (match.index > last) parent.appendChild(document.createTextNode(source.slice(last, match.index)));
      var isExternal = Boolean(match[1] || match[5]);
      var docId = match[2] != null ? match[2] : match[6];
      var blockId = match[3] != null ? match[3] : match[7];
      var pageNo = match[4] != null ? match[4] : match[8];
      var effScope = isExternal ? "public" : scopeOverride;
      parent.appendChild(citationButton(docId, blockId, pageNo, null, "", fileNames, "", effScope));
      last = match.index + match[0].length;
      match = pattern.exec(source);
    }
    if (last < source.length) parent.appendChild(document.createTextNode(source.slice(last)));
  }

  function appendCodeAndCitations(parent, text, fileNames, scopeOverride) {
    var source = String(text == null ? "" : text);
    var pattern = /`\[(?:(外部文献)\|)?([^\[\]|\r\n]+)\|([^\[\]|\r\n]+)\|p\.(\d+)\]`|`([^`\r\n]+)`/g;
    var last = 0;
    var match = pattern.exec(source);
    while (match) {
      if (match.index > last) {
        appendWithCitations(parent, source.slice(last, match.index), fileNames, scopeOverride);
      }
      if (match[5] != null) {
        var code = document.createElement("code");
        code.textContent = match[5];
        parent.appendChild(code);
      } else {
        var isExternal = Boolean(match[1]);
        var effScope = isExternal ? "public" : scopeOverride;
        parent.appendChild(citationButton(match[2], match[3], match[4], null, "", fileNames, "", effScope));
      }
      last = match.index + match[0].length;
      match = pattern.exec(source);
    }
    if (last < source.length) appendWithCitations(parent, source.slice(last), fileNames, scopeOverride);
  }

  function appendFormattedText(parent, text, fileNames, scopeOverride) {
    var boldPattern = /\*\*([^\r\n]+?)\*\*/g;
    var source = String(text == null ? "" : text);
    var last = 0;
    var match = boldPattern.exec(source);
    while (match) {
      if (match.index > last) appendCodeAndCitations(parent, source.slice(last, match.index), fileNames, scopeOverride);
      var strong = document.createElement("strong");
      appendCodeAndCitations(strong, match[1], fileNames, scopeOverride);
      parent.appendChild(strong);
      last = match.index + match[0].length;
      match = boldPattern.exec(source);
    }
    if (last < source.length) appendCodeAndCitations(parent, source.slice(last), fileNames, scopeOverride);
  }

  function isTableSeparatorLine(line) {
    return /^\s*\|?\s*:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)*\s*\|?\s*$/.test(String(line == null ? "" : line));
  }

  function splitTableCells(line) {
    var s = String(line == null ? "" : line).trim();
    if (s.charAt(0) === "|") s = s.slice(1);
    if (s.charAt(s.length - 1) === "|" && s.charAt(s.length - 2) !== "\\") {
      s = s.slice(0, -1);
    }
    var cells = [];
    var buf = "";
    var bracketDepth = 0;
    var inBacktick = false;
    for (var i = 0; i < s.length; i += 1) {
      var ch = s.charAt(i);
      if (ch === "\\" && i + 1 < s.length) {
        var next = s.charAt(i + 1);
        if (next === "|" || next === "`" || next === "[" || next === "]" || next === "\\") {
          buf += next;
          i += 1;
          continue;
        }
      }
      if (ch === "`") {
        inBacktick = !inBacktick;
        buf += ch;
        continue;
      }
      if (!inBacktick) {
        if (ch === "[") bracketDepth += 1;
        else if (ch === "]" && bracketDepth > 0) bracketDepth -= 1;
        else if (ch === "|" && bracketDepth === 0) {
          cells.push(buf.trim());
          buf = "";
          continue;
        }
      }
      buf += ch;
    }
    cells.push(buf.trim());
    return cells;
  }

  function renderMarkdownTable(headerCells, bodyRows, fileNames, scopeOverride) {
    var wrap = document.createElement("div");
    wrap.className = "table-wrap";
    var table = document.createElement("table");
    table.className = "md-table";
    var thead = document.createElement("thead");
    var headTr = document.createElement("tr");
    for (var h = 0; h < headerCells.length; h += 1) {
      var th = document.createElement("th");
      th.scope = "col";
      appendFormattedText(th, headerCells[h], fileNames, scopeOverride);
      headTr.appendChild(th);
    }
    thead.appendChild(headTr);
    table.appendChild(thead);
    var tbody = document.createElement("tbody");
    for (var r = 0; r < bodyRows.length; r += 1) {
      var tr = document.createElement("tr");
      var cells = bodyRows[r];
      var colCount = Math.max(headerCells.length, cells.length);
      for (var c = 0; c < colCount; c += 1) {
        var td = document.createElement("td");
        appendFormattedText(td, c < cells.length ? cells[c] : "", fileNames, scopeOverride);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  function renderProse(container, text, fileNames, scopeOverride) {
    clearNode(container);
    var lines = String(text == null ? "" : text).split(/\r?\n/);
    var currentList = null;
    var currentListTag = "";
    var written = false;
    var i = 0;
    while (i < lines.length) {
      var trimmed = String(lines[i]).trim();
      if (!trimmed) {
        currentList = null;
        currentListTag = "";
        i += 1;
        continue;
      }
      if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
        currentList = null;
        currentListTag = "";
        container.appendChild(document.createElement("hr"));
        written = true;
        i += 1;
        continue;
      }
      var headingMatch = /^(#{1,4})\s+(.*)$/.exec(trimmed);
      if (headingMatch) {
        currentList = null;
        currentListTag = "";
        var level = headingMatch[1].length;
        var tag = level <= 2 ? "h2" : (level === 3 ? "h3" : "h4");
        var heading = document.createElement(tag);
        appendFormattedText(heading, headingMatch[2], fileNames, scopeOverride);
        container.appendChild(heading);
        written = true;
        i += 1;
        continue;
      }
      if (trimmed.indexOf("|") !== -1 && i + 1 < lines.length && isTableSeparatorLine(lines[i + 1])) {
        currentList = null;
        currentListTag = "";
        var headerCells = splitTableCells(trimmed);
        var bodyRows = [];
        i += 2;
        while (i < lines.length) {
          var rowText = String(lines[i]).trim();
          if (!rowText || rowText.indexOf("|") === -1) break;
          bodyRows.push(splitTableCells(rowText));
          i += 1;
        }
        container.appendChild(renderMarkdownTable(headerCells, bodyRows, fileNames, scopeOverride));
        written = true;
        continue;
      }
      var bulletMatch = /^[-*•]\s+(.*)$/.exec(trimmed);
      if (bulletMatch) {
        if (!currentList || currentListTag !== "ul") {
          currentList = document.createElement("ul");
          currentListTag = "ul";
          container.appendChild(currentList);
        }
        var uli = document.createElement("li");
        appendFormattedText(uli, bulletMatch[1], fileNames, scopeOverride);
        currentList.appendChild(uli);
        written = true;
        i += 1;
        continue;
      }
      var orderedMatch = /^\d+[.)]\s+(.*)$/.exec(trimmed);
      if (orderedMatch) {
        if (!currentList || currentListTag !== "ol") {
          currentList = document.createElement("ol");
          currentListTag = "ol";
          container.appendChild(currentList);
        }
        var oli = document.createElement("li");
        appendFormattedText(oli, orderedMatch[1], fileNames, scopeOverride);
        currentList.appendChild(oli);
        written = true;
        i += 1;
        continue;
      }
      currentList = null;
      currentListTag = "";
      var paragraph = document.createElement("p");
      appendFormattedText(paragraph, trimmed, fileNames, scopeOverride);
      container.appendChild(paragraph);
      written = true;
      i += 1;
    }
    if (!written) {
      var empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "—";
      container.appendChild(empty);
    }
  }

  function formatRaw(row) {
    var relationMap = { eq: "", ge: "≥ ", gt: "> ", le: "≤ ", lt: "< ", approx: "≈ ", ne: "≠ " };
    var prefix = Object.prototype.hasOwnProperty.call(relationMap, row.value_relation)
      ? relationMap[row.value_relation]
      : (row.value_relation ? String(row.value_relation) + " " : "");
    if (row.raw_value_str == null || row.raw_value_str === "") {
      return row.enum_value_std ? prefix + String(row.enum_value_std) : "—";
    }
    return prefix + String(row.raw_value_str) + (row.raw_unit ? " " + row.raw_unit : "");
  }

  function formatSi(row) {
    if (row.si_lower == null && row.si_upper == null) {
      if (row.enum_value_std) return String(row.enum_value_std);
      return row.si_unit ? String(row.si_unit) : "—";
    }
    var unit = row.si_unit ? " " + row.si_unit : "";
    if (
      row.si_lower != null &&
      row.si_upper != null &&
      row.si_lower === row.si_upper &&
      row.si_lower_inclusive &&
      row.si_upper_inclusive
    ) {
      return (row.is_approximate ? "≈ " : "") + String(row.si_lower) + unit;
    }
    var left = row.si_lower_inclusive ? "[" : "(";
    var right = row.si_upper_inclusive ? "]" : ")";
    var lo = row.si_lower == null ? "-inf" : String(row.si_lower);
    var hi = row.si_upper == null ? "+inf" : String(row.si_upper);
    return (row.is_approximate ? "≈ " : "") + left + lo + ", " + hi + right + unit;
  }

  function dedupeFactRows(rows) {
    if (!Array.isArray(rows) || rows.length === 0) return [];
    var result = [];
    var indexByPropId = Object.create(null);
    for (var i = 0; i < rows.length; i += 1) {
      var raw = rows[i];
      var row = (raw && typeof raw === "object") ? raw : {};
      var propId = row.prop_id == null ? "" : String(row.prop_id).trim();
      if (!propId) {
        result.push(Object.assign({}, row));
        continue;
      }
      if (Object.prototype.hasOwnProperty.call(indexByPropId, propId)) {
        var existingIdx = indexByPropId[propId];
        var existing = result[existingIdx];
        if (
          row.match_certainty === "possible_overlap"
          && existing.match_certainty !== "possible_overlap"
        ) {
          result[existingIdx] = Object.assign({}, existing, { match_certainty: "possible_overlap" });
        }
        continue;
      }
      indexByPropId[propId] = result.length;
      result.push(Object.assign({}, row));
    }
    return result;
  }

  function toNullableFiniteNumber(val) {
    if (val == null || typeof val === "boolean") return null;
    if (typeof val === "string" && val.trim() === "") return null;
    var num = Number(val);
    return Number.isFinite(num) ? num : null;
  }

  function normalizeConditionKey(conditions) {
    var cond = (conditions && typeof conditions === "object") ? conditions : {};
    var state = cond.condition_state == null
      ? "unspecified"
      : (String(cond.condition_state).trim() || "unspecified");
    var specimen = cond.specimen_code == null
      ? null
      : (String(cond.specimen_code).trim() || null);
    var standardFamily = cond.test_standard_family == null
      ? null
      : (String(cond.test_standard_family).trim() || null);
    return {
      condition_state: state,
      condition_temp_c: toNullableFiniteNumber(cond.condition_temp_c),
      condition_humidity_pct: toNullableFiniteNumber(cond.condition_humidity_pct),
      condition_thickness_mm: toNullableFiniteNumber(cond.condition_thickness_mm),
      condition_load_mpa: toNullableFiniteNumber(cond.condition_load_mpa),
      condition_frequency_hz: toNullableFiniteNumber(cond.condition_frequency_hz),
      specimen_code: specimen,
      test_standard_family: standardFamily
    };
  }

  function condFieldEqual(fieldName, a, b) {
    if (fieldName === "condition_state") {
      var leftState = a == null ? "unspecified" : (String(a).trim() || "unspecified");
      var rightState = b == null ? "unspecified" : (String(b).trim() || "unspecified");
      return leftState === rightState;
    }
    if (fieldName === "specimen_code" || fieldName === "test_standard_family") {
      var leftText = a == null ? null : (String(a).trim() || null);
      var rightText = b == null ? null : (String(b).trim() || null);
      if (leftText === null && rightText === null) return true;
      if (leftText === null || rightText === null) return false;
      return leftText === rightText;
    }
    var left = toNullableFiniteNumber(a);
    var right = toNullableFiniteNumber(b);
    if (left === null && right === null) return true;
    if (left === null || right === null) return false;
    if (fieldName === "condition_frequency_hz") {
      var scale = Math.max(Math.abs(left), Math.abs(right));
      return Math.abs(left - right) <= 0.05 * scale + 1e-12;
    }
    var tolerances = Object.assign(Object.create(null), {
      condition_temp_c: 2.0,
      condition_humidity_pct: 5.0,
      condition_thickness_mm: 0.05,
      condition_load_mpa: 0.05
    });
    var tolerance = tolerances[fieldName];
    if (tolerance === undefined) return left === right;
    return Math.abs(left - right) <= tolerance + 1e-9;
  }

  function conditionsEqual(c1, c2) {
    var k1 = normalizeConditionKey(c1);
    var k2 = normalizeConditionKey(c2);
    var fields = [
      "condition_state",
      "condition_temp_c",
      "condition_humidity_pct",
      "condition_thickness_mm",
      "condition_load_mpa",
      "condition_frequency_hz",
      "specimen_code",
      "test_standard_family"
    ];
    for (var i = 0; i < fields.length; i += 1) {
      if (!condFieldEqual(fields[i], k1[fields[i]], k2[fields[i]])) return false;
    }
    return true;
  }

  function formatConditionDiffValue(fieldName, value) {
    if (fieldName === "condition_state") {
      var stateMap = Object.assign(Object.create(null), {
        dry: "干态",
        conditioned: "调节态",
        unspecified: "未注明"
      });
      var key = value == null ? "unspecified" : (String(value).trim() || "unspecified");
      return stateMap[key] || key;
    }
    if (fieldName === "specimen_code" || fieldName === "test_standard_family") {
      var text = value == null ? "" : String(value).trim();
      if (!text) return "未标注";
      return fieldName === "specimen_code" ? ("试样 " + text) : text;
    }
    var num = toNullableFiniteNumber(value);
    if (num === null) return "未标注";
    if (fieldName === "condition_temp_c") return String(num) + " °C";
    if (fieldName === "condition_humidity_pct") return String(num) + "% RH";
    if (fieldName === "condition_thickness_mm") return String(num) + " mm";
    if (fieldName === "condition_load_mpa") return String(num) + " MPa";
    if (fieldName === "condition_frequency_hz") return String(num) + " Hz";
    return String(num);
  }

  function analyzeMultiConditionDiffs(buckets, fallbackRows) {
    var source = (Array.isArray(buckets) && buckets.length > 0)
      ? buckets
      : (Array.isArray(fallbackRows) ? fallbackRows : []);
    var fields = [
      "condition_state",
      "condition_temp_c",
      "condition_humidity_pct",
      "condition_thickness_mm",
      "condition_load_mpa",
      "condition_frequency_hz",
      "specimen_code",
      "test_standard_family"
    ];
    var dimLabels = Object.assign(Object.create(null), {
      condition_state: "状态",
      condition_temp_c: "温度",
      condition_humidity_pct: "湿度",
      condition_thickness_mm: "试样厚度",
      condition_load_mpa: "载荷",
      condition_frequency_hz: "频率",
      specimen_code: "试样",
      test_standard_family: "标准"
    });
    var groups = Object.create(null);
    var groupOrder = [];
    for (var i = 0; i < source.length; i += 1) {
      var item = source[i];
      if (!item || typeof item !== "object") continue;
      var gradeKey = String(item.grade_id || item.canonical_grade || "");
      var propName = String(item.property_name_std || "");
      var groupKey = gradeKey + "\u0001" + propName;
      if (!Object.prototype.hasOwnProperty.call(groups, groupKey)) {
        groups[groupKey] = {
          groupKey: groupKey,
          grade: String(item.canonical_grade || item.grade_id || ""),
          grade_id: String(item.grade_id || ""),
          property_name_std: propName,
          distinct: []
        };
        groupOrder.push(groupKey);
      }
      var group = groups[groupKey];
      var current = normalizeConditionKey(item.conditions);
      var matched = false;
      for (var d = 0; d < group.distinct.length; d += 1) {
        if (conditionsEqual(current, group.distinct[d])) {
          matched = true;
          break;
        }
      }
      if (!matched) group.distinct.push(current);
    }
    var diffs = [];
    var diffDimsMap = Object.create(null);
    for (var g = 0; g < groupOrder.length; g += 1) {
      var entry = groups[groupOrder[g]];
      if (entry.distinct.length < 2) continue;
      var diffDims = [];
      var dimDetails = [];
      var dimLookup = Object.create(null);
      for (var f = 0; f < fields.length; f += 1) {
        var fieldName = fields[f];
        var differs = false;
        for (var a = 0; a < entry.distinct.length && !differs; a += 1) {
          for (var b = a + 1; b < entry.distinct.length; b += 1) {
            if (!condFieldEqual(fieldName, entry.distinct[a][fieldName], entry.distinct[b][fieldName])) {
              differs = true;
              break;
            }
          }
        }
        if (!differs) continue;
        diffDims.push(fieldName);
        dimLookup[fieldName] = true;
        var seenVals = Object.create(null);
        var formattedVals = [];
        for (var v = 0; v < entry.distinct.length; v += 1) {
          var valText = formatConditionDiffValue(fieldName, entry.distinct[v][fieldName]);
          if (!Object.prototype.hasOwnProperty.call(seenVals, valText)) {
            seenVals[valText] = true;
            formattedVals.push(valText);
          }
        }
        dimDetails.push({
          field: fieldName,
          label: dimLabels[fieldName] || fieldName,
          values: formattedVals
        });
      }
      if (!diffDims.length) continue;
      diffDimsMap[entry.groupKey] = dimLookup;
      diffs.push({
        groupKey: entry.groupKey,
        grade: entry.grade,
        grade_id: entry.grade_id,
        property_name_std: entry.property_name_std,
        diffDims: diffDims,
        dimDetails: dimDetails
      });
    }
    return { diffs: diffs, diffDimsMap: diffDimsMap };
  }

  function formatMultiConditionWarning(diffs) {
    if (!Array.isArray(diffs) || diffs.length === 0) return "";
    var limit = Math.min(3, diffs.length);
    var parts = [];
    for (var i = 0; i < limit; i += 1) {
      var item = diffs[i] || {};
      var dimParts = [];
      var details = Array.isArray(item.dimDetails) ? item.dimDetails : [];
      for (var j = 0; j < details.length; j += 1) {
        var det = details[j] || {};
        var vals = Array.isArray(det.values) ? det.values.join("、") : "";
        dimParts.push(String(det.label || det.field || "") + "（" + vals + "）");
      }
      var target = String(item.grade || item.grade_id || "未知牌号")
        + " 的 "
        + String(item.property_name_std || "未知物性");
      parts.push(target + " 命中不同" + dimParts.join("、"));
    }
    if (diffs.length > 3) {
      return "多条件桶提示：" + parts.join("；") + " … 等 " + String(diffs.length) + " 组，请勿直接混比。";
    }
    return "多条件桶提示：" + parts.join("；") + "，请勿直接混比。";
  }

  function extractSafeExtraConditionItems(extra) {
    if (!extra || typeof extra !== "object" || Array.isArray(extra)) return [];
    var labelMap = Object.assign(Object.create(null), {
      aging: "老化",
      aging_condition: "老化",
      direction: "方向",
      orientation: "方向",
      color: "颜色",
      colour: "颜色",
      rate: "速率",
      speed: "速率",
      strain_rate: "速率",
      test_speed: "速率",
      medium: "介质",
      media: "介质",
      environment: "介质"
    });
    var blockedExact = Object.assign(Object.create(null), {
      stat_mean_si: true,
      stat_sd_si: true,
      stat_unit: true,
      stat_basis: true
    });
    var keys = Object.keys(extra);
    var items = [];
    for (var i = 0; i < keys.length; i += 1) {
      var key = keys[i];
      if (!key) continue;
      var lowerKey = key.toLowerCase();
      if (blockedExact[lowerKey] || lowerKey.indexOf("stat_") === 0 || key.charAt(0) === "_") continue;
      var val = extra[key];
      if (val == null || val === "") continue;
      var textVal = "";
      if (typeof val === "string" || typeof val === "number" || typeof val === "boolean") {
        textVal = String(val).trim();
      } else if (Array.isArray(val)) {
        if (!val.length || val.length > 6) continue;
        var allPrim = true;
        var parts = [];
        for (var j = 0; j < val.length; j += 1) {
          var elem = val[j];
          if (elem == null || elem === "") continue;
          if (typeof elem !== "string" && typeof elem !== "number" && typeof elem !== "boolean") {
            allPrim = false;
            break;
          }
          var s = String(elem).trim();
          if (s) parts.push(s);
        }
        if (!allPrim || !parts.length) continue;
        textVal = parts.join("/");
      } else {
        continue;
      }
      if (!textVal) continue;
      var friendly = labelMap[key] || labelMap[lowerKey] || key;
      var combined = friendly + ": " + textVal;
      if (combined.length > 48) combined = combined.slice(0, 47) + "…";
      items.push({ field: "extra:" + key, text: combined, isDiff: false });
    }
    return items;
  }

  function formatConditionItems(conditions, diffDims) {
    var diffLookup = Object.create(null);
    if (Array.isArray(diffDims)) {
      for (var d = 0; d < diffDims.length; d += 1) {
        if (diffDims[d]) diffLookup[String(diffDims[d])] = true;
      }
    } else if (diffDims && typeof diffDims === "object") {
      var dKeys = Object.keys(diffDims);
      for (var k = 0; k < dKeys.length; k += 1) {
        if (diffDims[dKeys[k]]) diffLookup[dKeys[k]] = true;
      }
    }
    var hasCond = Boolean(conditions && typeof conditions === "object");
    var cond = hasCond ? conditions : {};
    var stateMap = Object.assign(Object.create(null), {
      dry: "干态",
      conditioned: "调节态",
      unspecified: "未注明"
    });
    var items = [];
    var stateText = cond.condition_state == null ? "" : String(cond.condition_state).trim();
    if (stateText) {
      items.push({
        field: "condition_state",
        text: stateMap[stateText] || stateText,
        isDiff: Boolean(diffLookup.condition_state)
      });
    } else if (diffLookup.condition_state) {
      items.push({ field: "condition_state", text: "未注明", isDiff: true });
    }
    var stdDiff = Boolean(diffLookup.test_standard_family);
    var stdRaw = cond.test_standard_raw == null ? "" : String(cond.test_standard_raw).trim();
    var stdFam = cond.test_standard_family == null ? "" : String(cond.test_standard_family).trim();
    if (stdRaw) {
      items.push({ field: "test_standard_family", text: stdRaw, isDiff: stdDiff });
    } else if (stdFam) {
      items.push({ field: "test_standard_family", text: stdFam, isDiff: stdDiff });
    } else if (stdDiff) {
      items.push({ field: "test_standard_family", text: "标准未标注", isDiff: true });
    }
    var specimenText = cond.specimen_code == null ? "" : String(cond.specimen_code).trim();
    if (specimenText) {
      items.push({
        field: "specimen_code",
        text: "试样 " + specimenText,
        isDiff: Boolean(diffLookup.specimen_code)
      });
    } else if (diffLookup.specimen_code) {
      items.push({ field: "specimen_code", text: "试样未标注", isDiff: true });
    }
    var tempVal = toNullableFiniteNumber(cond.condition_temp_c);
    if (tempVal !== null) {
      items.push({
        field: "condition_temp_c",
        text: String(tempVal) + " °C",
        isDiff: Boolean(diffLookup.condition_temp_c)
      });
    } else if (diffLookup.condition_temp_c) {
      items.push({ field: "condition_temp_c", text: "温度未标注", isDiff: true });
    }
    var humVal = toNullableFiniteNumber(cond.condition_humidity_pct);
    if (humVal !== null) {
      items.push({
        field: "condition_humidity_pct",
        text: String(humVal) + "% RH",
        isDiff: Boolean(diffLookup.condition_humidity_pct)
      });
    } else if (diffLookup.condition_humidity_pct) {
      items.push({ field: "condition_humidity_pct", text: "湿度未标注", isDiff: true });
    }
    var loadVal = toNullableFiniteNumber(cond.condition_load_mpa);
    if (loadVal !== null) {
      items.push({
        field: "condition_load_mpa",
        text: String(loadVal) + " MPa",
        isDiff: Boolean(diffLookup.condition_load_mpa)
      });
    } else if (diffLookup.condition_load_mpa) {
      items.push({ field: "condition_load_mpa", text: "载荷未标注", isDiff: true });
    }
    var thickVal = toNullableFiniteNumber(cond.condition_thickness_mm);
    if (thickVal !== null) {
      items.push({
        field: "condition_thickness_mm",
        text: String(thickVal) + " mm",
        isDiff: Boolean(diffLookup.condition_thickness_mm)
      });
    } else if (diffLookup.condition_thickness_mm) {
      items.push({ field: "condition_thickness_mm", text: "厚度未标注", isDiff: true });
    }
    var freqVal = toNullableFiniteNumber(cond.condition_frequency_hz);
    if (freqVal !== null) {
      items.push({
        field: "condition_frequency_hz",
        text: String(freqVal) + " Hz",
        isDiff: Boolean(diffLookup.condition_frequency_hz)
      });
    } else if (diffLookup.condition_frequency_hz) {
      items.push({ field: "condition_frequency_hz", text: "频率未标注", isDiff: true });
    }
    if (hasCond) {
      var extraItems = extractSafeExtraConditionItems(cond.condition_extra_json);
      for (var e = 0; e < extraItems.length; e += 1) {
        items.push(extraItems[e]);
      }
    }
    return items;
  }

  function formatConditions(conditions) {
    var items = formatConditionItems(conditions, null);
    if (!items.length) return "—";
    var parts = [];
    for (var i = 0; i < items.length; i += 1) parts.push(items[i].text);
    return parts.join(" · ");
  }

  function formatTrust(row) {
    var parts = [];
    if (row.trust_level) parts.push(String(row.trust_level));
    if (row.review_status) parts.push(String(row.review_status));
    if (row.match_certainty) parts.push(String(row.match_certainty));
    return parts.join(" · ");
  }

  function appendFactRow(body, row, fileNames, diffDimsMap) {
    var tr = document.createElement("tr");
    var values = [
      row.canonical_grade,
      row.property_name_std,
      formatRaw(row),
      formatSi(row)
    ];
    for (var i = 0; i < values.length; i += 1) {
      var td = document.createElement("td");
      td.textContent = values[i] == null || values[i] === "" ? "—" : String(values[i]);
      tr.appendChild(td);
    }
    var condTd = document.createElement("td");
    var groupKey = String(row.grade_id || row.canonical_grade || "") + "\u0001" + String(row.property_name_std || "");
    var diffDims = (diffDimsMap && Object.prototype.hasOwnProperty.call(diffDimsMap, groupKey))
      ? diffDimsMap[groupKey]
      : null;
    var condItems = formatConditionItems(row.conditions, diffDims);
    if (!condItems.length) {
      condTd.textContent = "—";
    } else {
      var wrap = document.createElement("div");
      wrap.className = "cond-tags";
      for (var c = 0; c < condItems.length; c += 1) {
        var chip = document.createElement("span");
        chip.className = condItems[c].isDiff ? "cond-tag cond-tag-diff" : "cond-tag";
        chip.textContent = condItems[c].text;
        if (condItems[c].isDiff) {
          chip.title = "同牌号同物性下该测试条件存在差异";
        }
        wrap.appendChild(chip);
      }
      condTd.appendChild(wrap);
    }
    tr.appendChild(condTd);
    var source = document.createElement("td");
    var trust = document.createElement("div");
    trust.textContent = formatTrust(row) || "—";
    source.appendChild(trust);
    var citation = row.citation || {};
    var blockId = citation.block_id || row.block_id || "";
    var docId = citation.doc_id || row.doc_id || "";
    var pageNo = citation.evidence_page;
    var rowFileName = citation.file_name || row.file_name || "";
    source.appendChild(citationButton(docId, blockId, pageNo, row.prop_id || null, "", fileNames, rowFileName));
    tr.appendChild(source);
    body.appendChild(tr);
  }

  function mechanismSource(payload) {
    var direct = payload.mechanism_answer_text;
    if (typeof direct === "string" && direct.trim()) return direct;
    if (payload.abstained) return "";
    var mode = payload.route && payload.route.mode;
    if (mode === "B" && typeof payload.answer_text === "string" && payload.answer_text.trim()) {
      return payload.answer_text;
    }
    return "";
  }

  function dedupeCitations(citations) {
    var seen = {};
    var unique = [];
    var list = Array.isArray(citations) ? citations : [];
    for (var i = 0; i < list.length; i += 1) {
      var item = list[i] || {};
      var key = [
        item.doc_id || "",
        item.block_id || "",
        item.page_no == null ? "" : String(item.page_no),
        item.verified ? "1" : "0",
        item.evidence_role || ""
      ].join("\u0001");
      if (seen[key]) continue;
      seen[key] = true;
      unique.push(item);
    }
    return unique;
  }

  function footerCitationButton(citation, fileNames) {
    var verified = !!citation.verified;
    return citationButton(
      citation.doc_id,
      citation.block_id || "",
      citation.page_no == null ? "?" : citation.page_no,
      null,
      verified ? "verified" : "unverified",
      fileNames,
      citation.file_name || ""
    );
  }

  function renderSuccess(payload, elapsedMs, verifyAnswer) {
    var fileNames = buildFileNameMap(payload);
    document.getElementById("answer-empty").hidden = true;
    document.getElementById("answer-error").hidden = true;
    document.getElementById("answer-result").hidden = false;
    document.getElementById("answer-query").textContent = payload.query || "";
    var resolvedNode = document.getElementById("answer-resolved-query");
    var rawQuery = typeof payload.query === "string" ? payload.query.trim() : "";
    var resolvedText = typeof payload.resolved_query === "string" ? payload.resolved_query.trim() : "";
    if (resolvedText && resolvedText !== rawQuery) {
      resolvedNode.hidden = false;
      resolvedNode.textContent = "已承接上下文改写为：" + resolvedText;
    } else {
      resolvedNode.hidden = true;
      resolvedNode.textContent = "";
    }
    var pill = document.getElementById("mode-pill");
    var mode = payload.route && payload.route.mode ? String(payload.route.mode) : "";
    pill.className = "mode-pill";
    if (mode === "A" || mode === "B" || mode === "C") pill.classList.add("mode-" + mode);
    pill.textContent = mode ? "Mode " + mode : "Mode";
    document.getElementById("elapsed").textContent = Math.max(0, Math.round(elapsedMs)) + " ms";
    var verifyBadgeShown = renderAnswerVerifyBadge(payload, verifyAnswer);
    document.getElementById("fast-mode-badge").hidden = verifyBadgeShown || verifyAnswer !== false;
    var badge = document.getElementById("abstain-badge");
    if (payload.abstained) {
      badge.hidden = false;
      badge.textContent = "abstained" + (payload.abstention_reason ? " · " + payload.abstention_reason : "");
    } else {
      badge.hidden = true;
      badge.textContent = "";
    }
    fillTags("trigger-reasons", payload.route && payload.route.trigger_reasons, "tag");
    fillTags("warnings", payload.warnings, "tag warning");
    var card = document.getElementById("abstain-card");
    if (payload.abstained) {
      card.hidden = false;
      document.getElementById("abstain-reason").textContent = payload.abstention_reason
        ? String(payload.abstention_reason)
        : "—";
      renderProse(document.getElementById("abstain-text"), payload.answer_text || "", fileNames);
    } else {
      card.hidden = true;
      clearNode(document.getElementById("abstain-text"));
    }
    var gatedFacts = payload.query_response && payload.query_response.gated_structured_facts;
    var rawFacts = gatedFacts && Array.isArray(gatedFacts.rows) ? gatedFacts.rows : [];
    var facts = dedupeFactRows(rawFacts);
    var buckets = gatedFacts && Array.isArray(gatedFacts.buckets) ? gatedFacts.buckets : [];
    var diffAnalysis = analyzeMultiConditionDiffs(buckets, facts);
    var hasMultiWarning = Boolean(
      (gatedFacts && gatedFacts.multi_condition_bucket_warning)
      || (Array.isArray(payload.warnings) && payload.warnings.indexOf("multi_condition_bucket_warning") !== -1)
    );
    var multiNote = document.getElementById("multi-condition-note");
    if (multiNote) {
      var multiWarnText = (hasMultiWarning || diffAnalysis.diffs.length > 0)
        ? formatMultiConditionWarning(diffAnalysis.diffs)
        : "";
      if (hasMultiWarning && !multiWarnText) {
        multiWarnText = "多条件桶提示：同牌号同物性命中不同测试条件，请勿直接混比。";
      }
      if (multiWarnText) {
        multiNote.hidden = false;
        multiNote.textContent = multiWarnText;
      } else {
        multiNote.hidden = true;
        multiNote.textContent = "";
      }
    }
    var factsBody = document.getElementById("facts-body");
    clearNode(factsBody);
    if (facts.length) {
      document.getElementById("facts-section").hidden = false;
      for (var i = 0; i < facts.length; i += 1) {
        appendFactRow(factsBody, facts[i] || {}, fileNames, diffAnalysis.diffDimsMap);
      }
    } else {
      document.getElementById("facts-section").hidden = true;
    }
    var mechanism = mechanismSource(payload);
    if (mechanism) {
      document.getElementById("mechanism-section").hidden = false;
      renderProse(document.getElementById("mechanism-body"), mechanism, fileNames);
    } else {
      document.getElementById("mechanism-section").hidden = true;
      clearNode(document.getElementById("mechanism-body"));
    }
    var citations = dedupeCitations(payload.citations);
    var citationList = document.getElementById("citation-list");
    clearNode(citationList);
    if (citations.length) {
      document.getElementById("citation-section").hidden = false;
      for (var c = 0; c < citations.length; c += 1) {
        var item = citations[c];
        var wrap = document.createElement("span");
        var mark = document.createElement("span");
        mark.className = "meta";
        mark.textContent = item.verified ? "已核验 " : "未核验 ";
        wrap.appendChild(mark);
        wrap.appendChild(footerCitationButton(item, fileNames));
        citationList.appendChild(wrap);
      }
    } else {
      document.getElementById("citation-section").hidden = true;
    }
  }

  function showError(message) {
    document.getElementById("answer-empty").hidden = true;
    document.getElementById("answer-result").hidden = true;
    var error = document.getElementById("answer-error");
    error.hidden = false;
    error.textContent = message;
  }

  function describeError(data, status) {
    if (data && data.error && typeof data.error.message === "string" && data.error.message.trim()) {
      return data.error.message.trim();
    }
    if (data && typeof data.detail === "string") return data.detail;
    if (data && Array.isArray(data.detail)) {
      var parts = [];
      for (var i = 0; i < data.detail.length; i += 1) {
        var item = data.detail[i];
        if (item && item.msg) parts.push(String(item.msg));
        else parts.push(typeof item === "string" ? item : JSON.stringify(item));
      }
      if (parts.length) return parts.join("；");
    }
    if (data && typeof data.reason === "string") return data.reason;
    return "请求失败（HTTP " + status + "）";
  }

  function readOptions() {
    var topK = Number(document.getElementById("top-k").value);
    if (!Number.isFinite(topK)) topK = 5;
    topK = Math.min(20, Math.max(1, Math.round(topK)));
    document.getElementById("top-k").value = String(topK);
    var verifyAnswerEl = document.getElementById("verifyAnswer");
    return {
      scope: currentScope(),
      experimentId: document.getElementById("experiment-id").value || "E4b",
      allowCross: document.getElementById("allow-cross").checked,
      verifyAnswer: Boolean(verifyAnswerEl.checked),
      topK: topK
    };
  }

  function renderHistory() {
    var list = document.getElementById("history-list");
    clearNode(list);
    document.getElementById("history-empty").hidden = sessionHistory.length !== 0;
    for (var index = 0; index < sessionHistory.length; index += 1) {
      (function (itemIndex) {
        var item = sessionHistory[itemIndex];
        var li = document.createElement("li");
        var button = document.createElement("button");
        button.type = "button";
        button.className = itemIndex === selectedHistory ? "history-item is-active" : "history-item";
        var mode = item.payload && item.payload.route && item.payload.route.mode;
        button.textContent = (mode ? "Mode " + mode + " · " : "") + item.query;
        button.addEventListener("click", function () { inspectHistory(itemIndex); });
        li.appendChild(button);
        list.appendChild(li);
      })(index);
    }
  }

  function inspectHistory(index) {
    if (busy) return;
    resetLiveStreamPreview();
    var item = sessionHistory[index];
    if (!item) return;
    selectedHistory = index;
    document.getElementById("query-text").value = item.query;
    document.getElementById("experiment-id").value = item.experimentId;
    document.getElementById("caller-scope").value = item.scope;
    document.getElementById("top-k").value = String(item.topK);
    document.getElementById("allow-cross").checked = !!item.allowCross;
    document.getElementById("verifyAnswer").checked = item.verifyAnswer !== false;
    renderHistory();
    renderSuccess(item.payload, item.elapsedMs, item.verifyAnswer);
  }

  function updateContextBadge() {
    var countNode = document.getElementById("context-count");
    var clearBtn = document.getElementById("clear-context-btn");
    if (countNode) countNode.textContent = String(conversationContext.length) + " 轮";
    if (clearBtn) clearBtn.disabled = conversationContext.length === 0;
  }

  function clearConversationContext() {
    conversationContext = [];
    updateContextBadge();
  }

  function pushUnique(target, value) {
    if (typeof value !== "string") return;
    var cleaned = value.trim();
    if (!cleaned) return;
    var key = cleaned.toLowerCase();
    for (var i = 0; i < target.length; i += 1) {
      if (target[i].toLowerCase() === key) return;
    }
    target.push(cleaned);
  }

  function recordConversationTurn(rawQuery, payload, scope) {
    var grades = [];
    var families = [];
    var properties = [];
    var condSet = {};
    var gated = payload && payload.query_response && payload.query_response.gated_structured_facts;
    if (gated && typeof gated === "object") {
      var rows = Array.isArray(gated.rows) ? gated.rows : [];
      for (var i = 0; i < rows.length; i += 1) {
        var row = rows[i] || {};
        pushUnique(grades, row.canonical_grade);
        pushUnique(families, row.polymer_family);
        pushUnique(properties, row.property_name_std);
        var state = row.conditions && row.conditions.condition_state;
        if (state === "dry" || state === "conditioned") condSet[state] = true;
      }
      var buckets = Array.isArray(gated.buckets) ? gated.buckets : [];
      for (var b = 0; b < buckets.length; b += 1) {
        var bucket = buckets[b] || {};
        pushUnique(grades, bucket.canonical_grade);
        pushUnique(properties, bucket.property_name_std);
      }
    }
    var condKeys = Object.keys(condSet);
    var condState = condKeys.length === 1 ? condKeys[0] : null;
    var effectiveQuery = (payload && typeof payload.resolved_query === "string" && payload.resolved_query.trim())
      ? payload.resolved_query.trim()
      : String(rawQuery || "").trim();
    if (!effectiveQuery) return;
    conversationContext.push({
      scope: scope,
      query: effectiveQuery.slice(0, 4000),
      answer_summary: String((payload && payload.answer_text) || "").slice(0, 300),
      mode: (payload && payload.route && payload.route.mode) || null,
      grades: grades.slice(0, 20),
      polymer_families: families.slice(0, 10),
      properties: properties.slice(0, 20),
      condition_state: condState
    });
    if (conversationContext.length > 10) conversationContext.shift();
    updateContextBadge();
  }

  function buildConversationHistory(scope) {
    var useCtx = document.getElementById("use-context");
    if (!useCtx || !useCtx.checked) return [];
    var matched = [];
    for (var i = 0; i < conversationContext.length; i += 1) {
      var item = conversationContext[i];
      if (!item || item.scope !== scope) continue;
      matched.push({
        query: item.query,
        answer_summary: item.answer_summary,
        mode: item.mode,
        grades: item.grades,
        polymer_families: item.polymer_families,
        properties: item.properties,
        condition_state: item.condition_state
      });
    }
    if (matched.length > 6) return matched.slice(matched.length - 6);
    return matched;
  }

  function setStageProgress(stageName, labelText) {
    var bar = document.getElementById("stream-stage-bar");
    var label = document.getElementById("stream-stage-label");
    if (!bar || !label) return;
    bar.hidden = false;
    var activeIdx = STAGE_ORDER.indexOf(String(stageName || ""));
    var pills = bar.querySelectorAll(".stage-pill");
    for (var i = 0; i < pills.length; i += 1) {
      var pill = pills[i];
      var pStage = pill.getAttribute("data-stage") || "";
      var pIdx = STAGE_ORDER.indexOf(pStage);
      pill.className = "stage-pill";
      if (pStage === stageName) pill.classList.add("is-active");
      else if (activeIdx !== -1 && pIdx !== -1 && pIdx < activeIdx) pill.classList.add("is-done");
    }
    label.textContent = labelText ? String(labelText) : String(stageName || "");
  }

  function hideStageProgress() {
    var bar = document.getElementById("stream-stage-bar");
    var label = document.getElementById("stream-stage-label");
    if (!bar || !label) return;
    bar.hidden = true;
    label.textContent = "";
    var pills = bar.querySelectorAll(".stage-pill");
    for (var i = 0; i < pills.length; i += 1) pills[i].className = "stage-pill";
  }

  function cancelLiveMechanismRaf() {
    if (liveMechanismRaf !== null) {
      if (typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(liveMechanismRaf);
      } else {
        window.clearTimeout(liveMechanismRaf);
      }
      liveMechanismRaf = null;
    }
  }

  function setLiveVerifyBadge(mode) {
    var badge = document.getElementById("liveVerifyBadge");
    if (!badge) return;
    if (mode === "verifying") {
      badge.className = "verify-badge verify-pending";
      badge.textContent = "正在执行二阶段逐句事实核验…";
    } else if (mode === "fast") {
      badge.className = "verify-badge verify-skipped";
      badge.textContent = "快速模式生成中 · 未启用二阶段核验";
    } else {
      badge.className = "verify-badge verify-pending";
      badge.textContent = "机理草稿生成中 · 待二阶段事实核验";
    }
  }

  function renderAnswerVerifyBadge(payload, verifyAnswer) {
    var badge = document.getElementById("answerVerifyBadge");
    if (!badge) return false;
    if (!payload || payload.abstained || (payload.route && String(payload.route.mode) === "A")) {
      badge.hidden = true;
      badge.className = "verify-badge";
      badge.textContent = "";
      return false;
    }
    var status = typeof payload.verification_status === "string"
      ? payload.verification_status.trim()
      : "";
    var rawPatch = payload.verification_patch_count;
    var patchCount = rawPatch != null && Number.isFinite(Number(rawPatch))
      ? Math.max(0, Math.round(Number(rawPatch)))
      : 0;
    if (status === "verified_pass") {
      badge.hidden = false;
      badge.className = "verify-badge verify-pass";
      badge.textContent = "已通过二阶段事实核验";
      return true;
    }
    if (status === "verified_patched") {
      badge.hidden = false;
      badge.className = "verify-badge verify-patched";
      badge.textContent = patchCount > 0
        ? ("已完成二阶段核验 · 已自动纠偏 " + String(patchCount) + " 处")
        : "已完成二阶段核验 · 已自动纠偏";
      return true;
    }
    if (status === "fallback") {
      badge.hidden = false;
      badge.className = "verify-badge verify-fallback";
      badge.textContent = "二阶段核验回退 · 请核对原文";
      return true;
    }
    if (status === "skipped" || (!status && verifyAnswer === false)) {
      badge.hidden = false;
      badge.className = "verify-badge verify-skipped";
      badge.textContent = "快速模式 · 未执行二阶段核验";
      return true;
    }
    badge.hidden = true;
    badge.className = "verify-badge";
    badge.textContent = "";
    return false;
  }

  function drainAndCancelReader(reader) {
    if (!reader) return Promise.resolve();
    var cancelSafe = function () {
      if (typeof reader.cancel === "function") {
        try {
          return Promise.resolve(reader.cancel()).catch(function () {});
        } catch (_err) {
          return Promise.resolve();
        }
      }
      return Promise.resolve();
    };
    if (typeof reader.read !== "function" || typeof Promise === "undefined" || typeof Promise.race !== "function") {
      return cancelSafe();
    }
    var timerId = null;
    var waitEof = reader.read().then(function () {
      if (timerId !== null) window.clearTimeout(timerId);
    }, function () {
      if (timerId !== null) window.clearTimeout(timerId);
    });
    var timeout = new Promise(function (resolve) {
      timerId = window.setTimeout(function () {
        timerId = null;
        resolve();
      }, 150);
    });
    return Promise.race([waitEof, timeout]).then(cancelSafe);
  }

  function resetLiveStreamPreview() {
    cancelLiveMechanismRaf();
    liveDraftText = "";
    liveDraftActive = false;
    liveVerifying = false;
    liveDraftFileNames = Object.create(null);
    var preview = document.getElementById("liveStreamPreview");
    if (preview) preview.hidden = true;
    var structWrap = document.getElementById("liveStructuredWrap");
    if (structWrap) structWrap.hidden = true;
    var structTableWrap = document.getElementById("liveStructuredTableWrap");
    if (structTableWrap) structTableWrap.hidden = false;
    var structBody = document.getElementById("liveStructuredBody");
    if (structBody) clearNode(structBody);
    var structMultiNote = document.getElementById("liveMultiConditionNote");
    if (structMultiNote) {
      structMultiNote.hidden = true;
      structMultiNote.textContent = "";
    }
    var structFallback = document.getElementById("liveStructuredFallback");
    if (structFallback) {
      clearNode(structFallback);
      structFallback.hidden = true;
    }
    var structBadge = document.getElementById("liveStructuredBadge");
    if (structBadge) structBadge.textContent = "硬门控物性已先出";
    var evWrap = document.getElementById("liveEvidenceWrap");
    if (evWrap) {
      evWrap.hidden = true;
      evWrap.removeAttribute("open");
    }
    var evSummary = document.getElementById("liveEvidenceSummary");
    if (evSummary) evSummary.textContent = "原文直摘速览（零改写对照）";
    var evList = document.getElementById("liveEvidenceList");
    if (evList) clearNode(evList);
    var mechWrap = document.getElementById("liveMechanismWrap");
    if (mechWrap) mechWrap.hidden = true;
    var mechBody = document.getElementById("liveMechanismBody");
    if (mechBody) clearNode(mechBody);
    setLiveVerifyBadge(liveVerifyEnabled ? "draft" : "fast");
  }

  function mergeFileNames(target, citations, factsRows) {
    if (Array.isArray(citations)) {
      for (var i = 0; i < citations.length; i += 1) {
        var c = citations[i];
        if (c && c.doc_id && c.file_name) target[String(c.doc_id)] = String(c.file_name);
      }
    }
    if (Array.isArray(factsRows)) {
      for (var j = 0; j < factsRows.length; j += 1) {
        var row = factsRows[j] || {};
        var docId = (row.citation && row.citation.doc_id) || row.doc_id;
        var fileName = (row.citation && row.citation.file_name) || row.file_name;
        if (docId && fileName && !target[String(docId)]) target[String(docId)] = String(fileName);
      }
    }
  }

  function renderLiveStructured(data) {
    var gated = data && data.gated_structured_facts;
    var rawRows = gated && Array.isArray(gated.rows) ? gated.rows : [];
    var rows = dedupeFactRows(rawRows);
    var buckets = gated && Array.isArray(gated.buckets) ? gated.buckets : [];
    var diffAnalysis = analyzeMultiConditionDiffs(buckets, rows);
    var fallbackText = data && typeof data.structured_answer_text === "string"
      ? data.structured_answer_text.trim()
      : "";
    if (!rows.length && !fallbackText) return;
    mergeFileNames(liveDraftFileNames, data.citations, rows);
    var preview = document.getElementById("liveStreamPreview");
    var wrap = document.getElementById("liveStructuredWrap");
    var tableWrap = document.getElementById("liveStructuredTableWrap");
    var tbody = document.getElementById("liveStructuredBody");
    var multiNote = document.getElementById("liveMultiConditionNote");
    var fallbackEl = document.getElementById("liveStructuredFallback");
    var badge = document.getElementById("liveStructuredBadge");
    if (!preview || !wrap || !tbody) return;
    document.getElementById("answer-empty").hidden = true;
    document.getElementById("answer-error").hidden = true;
    document.getElementById("answer-result").hidden = true;
    clearNode(tbody);
    if (multiNote) {
      var hasLiveMultiWarning = Boolean(gated && gated.multi_condition_bucket_warning);
      var liveWarnText = (hasLiveMultiWarning || diffAnalysis.diffs.length > 0)
        ? formatMultiConditionWarning(diffAnalysis.diffs)
        : "";
      if (hasLiveMultiWarning && !liveWarnText) {
        liveWarnText = "多条件桶提示：同牌号同物性命中不同测试条件，请勿直接混比。";
      }
      if (liveWarnText) {
        multiNote.hidden = false;
        multiNote.textContent = liveWarnText;
      } else {
        multiNote.hidden = true;
        multiNote.textContent = "";
      }
    }
    if (fallbackEl) {
      clearNode(fallbackEl);
      fallbackEl.hidden = true;
    }
    if (rows.length) {
      if (tableWrap) tableWrap.hidden = false;
      for (var i = 0; i < rows.length; i += 1) {
        appendFactRow(tbody, rows[i] || {}, liveDraftFileNames, diffAnalysis.diffDimsMap);
      }
    } else if (fallbackEl) {
      if (tableWrap) tableWrap.hidden = true;
      fallbackEl.hidden = false;
      renderProse(fallbackEl, fallbackText, liveDraftFileNames);
    }
    if (badge) {
      var ms = data && data.elapsed_ms != null && Number.isFinite(Number(data.elapsed_ms))
        ? Math.max(0, Math.round(Number(data.elapsed_ms)))
        : null;
      badge.textContent = ms !== null ? ("硬门控物性已先出 · " + String(ms) + " ms") : "硬门控物性已先出";
    }
    preview.hidden = false;
    wrap.hidden = false;
  }

  function renderLiveEvidence(data) {
    var highlights = data && Array.isArray(data.highlights) ? data.highlights : [];
    if (!highlights.length) return;
    for (var i = 0; i < highlights.length; i += 1) {
      var h = highlights[i] || {};
      if (h.doc_id && h.file_name) liveDraftFileNames[String(h.doc_id)] = String(h.file_name);
    }
    var preview = document.getElementById("liveStreamPreview");
    var wrap = document.getElementById("liveEvidenceWrap");
    var summary = document.getElementById("liveEvidenceSummary");
    var list = document.getElementById("liveEvidenceList");
    if (!preview || !wrap || !list) return;
    document.getElementById("answer-empty").hidden = true;
    document.getElementById("answer-error").hidden = true;
    document.getElementById("answer-result").hidden = true;
    clearNode(list);
    for (var j = 0; j < highlights.length; j += 1) {
      var item = highlights[j] || {};
      var card = document.createElement("div");
      card.className = "live-evidence-item";
      card.appendChild(
        citationButton(
          item.doc_id,
          item.block_id || "",
          item.page_no,
          null,
          "",
          liveDraftFileNames,
          item.file_name || ""
        )
      );
      if (item.excerpt) {
        var excerpt = document.createElement("p");
        excerpt.className = "live-evidence-excerpt";
        excerpt.textContent = String(item.excerpt);
        card.appendChild(excerpt);
      }
      list.appendChild(card);
    }
    if (summary) {
      summary.textContent = "原文直摘速览（零改写对照 · " + String(highlights.length) + " 条）";
    }
    preview.hidden = false;
    wrap.hidden = false;
  }

  function flushLiveMechanismRender(seq) {
    liveMechanismRaf = null;
    if (seq !== qaStreamSeq || !liveDraftActive || !liveDraftText) return;
    var body = document.getElementById("liveMechanismBody");
    if (!body) return;
    renderProse(body, liveDraftText, liveDraftFileNames);
  }

  function appendLiveToken(delta, seq) {
    if (seq !== qaStreamSeq || delta == null || delta === "") return;
    liveDraftActive = true;
    liveDraftText += String(delta);
    var preview = document.getElementById("liveStreamPreview");
    var wrap = document.getElementById("liveMechanismWrap");
    if (!preview || !wrap) return;
    document.getElementById("answer-empty").hidden = true;
    document.getElementById("answer-error").hidden = true;
    document.getElementById("answer-result").hidden = true;
    if (!liveVerifying) {
      setLiveVerifyBadge(liveVerifyEnabled ? "draft" : "fast");
    }
    preview.hidden = false;
    wrap.hidden = false;
    if (liveMechanismRaf === null) {
      if (typeof window.requestAnimationFrame === "function") {
        liveMechanismRaf = window.requestAnimationFrame(function () { flushLiveMechanismRender(seq); });
      } else {
        flushLiveMechanismRender(seq);
      }
    }
  }

  function parseSseFrames(buffer, flushFinal) {
    var normalized = String(buffer || "").replace(/\r\n/g, "\n");
    if (flushFinal) {
      normalized = normalized.replace(/\r/g, "\n") + "\n\n";
    } else {
      normalized = normalized.replace(/\r(?!$)/g, "\n");
    }
    var parts = normalized.split("\n\n");
    var rest = parts.pop();
    var events = [];
    for (var i = 0; i < parts.length; i += 1) {
      var block = parts[i];
      if (!block) continue;
      var eventName = "message";
      var dataLines = [];
      var lines = block.split("\n");
      for (var l = 0; l < lines.length; l += 1) {
        var line = lines[l];
        if (!line || line.charAt(0) === ":") continue;
        if (line.indexOf("event:") === 0) {
          eventName = line.slice(6).trim();
        } else if (line.indexOf("data:") === 0) {
          var chunk = line.slice(5);
          if (chunk.charAt(0) === " ") chunk = chunk.slice(1);
          dataLines.push(chunk);
        }
      }
      if (!dataLines.length) continue;
      var rawData = dataLines.join("\n");
      var parsed = null;
      try { parsed = JSON.parse(rawData); } catch (err) { parsed = null; }
      events.push({ event: eventName, data: parsed, raw: rawData });
    }
    return { events: events, rest: rest == null ? "" : rest };
  }

  function handleAnswerSuccess(queryText, payload, elapsedMs, options) {
    recordConversationTurn(queryText, payload, options.scope);
    sessionHistory.unshift({
      query: queryText,
      payload: payload,
      elapsedMs: elapsedMs,
      scope: options.scope,
      experimentId: options.experimentId,
      topK: options.topK,
      allowCross: options.allowCross,
      verifyAnswer: options.verifyAnswer
    });
    if (sessionHistory.length > 20) sessionHistory.pop();
    selectedHistory = 0;
    renderHistory();
    renderSuccess(payload, elapsedMs, options.verifyAnswer);
  }

  function runSyncAnswerFallback(queryText, body, options, started, seq, signal) {
    if (seq !== qaStreamSeq || (signal && signal.aborted)) return Promise.resolve();
    var fetchOpts = {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json", Accept: "application/json" }),
      body: JSON.stringify(body)
    };
    if (signal) fetchOpts.signal = signal;
    return fetch("/api/v1/answer", fetchOpts)
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (seq !== qaStreamSeq || (signal && signal.aborted)) return;
        var now = (window.performance && performance.now) ? performance.now() : Date.now();
        if (!result.ok || !result.data || typeof result.data !== "object" || Array.isArray(result.data)) {
          showError(describeError(result.data, result.status));
          return;
        }
        handleAnswerSuccess(queryText, result.data, now - started, options);
      });
  }

  function readSseStream(response, queryText, options, started, seq, signal) {
    var reader = response.body.getReader();
    var decoder = typeof TextDecoder === "function" ? new TextDecoder("utf-8") : null;
    var buffer = "";
    var finished = false;
    function isStale() {
      return seq !== qaStreamSeq || (signal && signal.aborted);
    }
    function consume(ev) {
      if (isStale()) return;
      if (ev.event === "stage" && ev.data && typeof ev.data === "object") {
        setStageProgress(ev.data.stage, ev.data.label);
        if (ev.data.stage === "verifying") {
          liveVerifying = true;
          setLiveVerifyBadge("verifying");
        }
      } else if (ev.event === "structured" && ev.data && typeof ev.data === "object") {
        renderLiveStructured(ev.data);
      } else if (ev.event === "evidence" && ev.data && typeof ev.data === "object") {
        renderLiveEvidence(ev.data);
      } else if (ev.event === "token" && ev.data && typeof ev.data === "object") {
        appendLiveToken(ev.data.delta || "", seq);
      } else if (ev.event === "done") {
        finished = true;
        resetLiveStreamPreview();
        if (ev.data && typeof ev.data === "object" && !Array.isArray(ev.data)) {
          var now = (window.performance && performance.now) ? performance.now() : Date.now();
          handleAnswerSuccess(queryText, ev.data, now - started, options);
        } else {
          showError("流式响应解析失败。");
        }
      } else if (ev.event === "error") {
        finished = true;
        resetLiveStreamPreview();
        var msg = (ev.data && typeof ev.data.message === "string" && ev.data.message)
          ? ev.data.message
          : "流式问答失败。";
        showError(msg);
      }
    }
    function pump() {
      if (isStale()) return drainAndCancelReader(reader).then(function () { return true; });
      return reader.read().then(function (step) {
        if (isStale()) return drainAndCancelReader(reader).then(function () { return true; });
        if (step.done) {
          if (decoder) buffer += decoder.decode();
          var tail = parseSseFrames(buffer, true);
          for (var t = 0; t < tail.events.length; t += 1) {
            if (isStale()) return true;
            consume(tail.events[t]);
            if (finished) break;
          }
          return finished;
        }
        if (decoder) buffer += decoder.decode(step.value, { stream: true });
        else buffer += String(step.value || "");
        var parsed = parseSseFrames(buffer, false);
        buffer = parsed.rest;
        for (var i = 0; i < parsed.events.length; i += 1) {
          if (isStale()) return drainAndCancelReader(reader).then(function () { return true; });
          consume(parsed.events[i]);
          if (finished) break;
        }
        if (finished) {
          return drainAndCancelReader(reader).then(function () { return true; });
        }
        return pump();
      });
    }
    return pump();
  }

  function runQuery() {
    if (busy) return;
    var queryText = document.getElementById("query-text").value.trim();
    if (!queryText) return;
    var options = readOptions();
    var historyPayload = buildConversationHistory(options.scope);
    var body = {
      query: queryText,
      experiment_id: options.experimentId,
      caller_scope_filter: options.scope,
      allow_cross_doc_join: options.allowCross,
      verify_answer: options.verifyAnswer,
      top_k: options.topK
    };
    if (historyPayload.length) body.conversation_history = historyPayload;
    var started = (window.performance && performance.now) ? performance.now() : Date.now();
    var seq = ++qaStreamSeq;
    var streamStarted = false;
    busy = true;
    liveVerifyEnabled = Boolean(options.verifyAnswer);
    resetLiveStreamPreview();
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    qaAbortController = ctrl;
    var signal = ctrl ? ctrl.signal : null;
    setBusy(true, started);
    setStageProgress("routing", "正在分析问题并路由模式...");
    var streamOpts = {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json", Accept: "text/event-stream" }),
      body: JSON.stringify(body)
    };
    if (signal) streamOpts.signal = signal;
    var terminalHttpError = false;
    fetch("/api/v1/answer/stream", streamOpts)
      .then(function (response) {
        if (seq !== qaStreamSeq || (signal && signal.aborted)) return;
        if (response.status === 404 || response.status === 405 || response.status === 501) {
          resetLiveStreamPreview();
          return runSyncAnswerFallback(queryText, body, options, started, seq, signal);
        }
        if (!response.ok) {
          terminalHttpError = true;
          resetLiveStreamPreview();
          return response.text().then(function (raw) {
            if (seq !== qaStreamSeq || (signal && signal.aborted)) return;
            var data = null;
            try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
            showError(describeError(data, response.status));
          });
        }
        var contentType = (response.headers && response.headers.get("content-type")) || "";
        if (
          contentType.toLowerCase().indexOf("text/event-stream") === -1
          || !response.body
          || typeof response.body.getReader !== "function"
        ) {
          resetLiveStreamPreview();
          return runSyncAnswerFallback(queryText, body, options, started, seq, signal);
        }
        streamStarted = true;
        return readSseStream(response, queryText, options, started, seq, signal).then(function (finished) {
          if (seq !== qaStreamSeq) return;
          if (signal && signal.aborted) {
            resetLiveStreamPreview();
            hideStageProgress();
            showError("已取消本次查询。");
            return;
          }
          if (!finished) {
            resetLiveStreamPreview();
            showError("流式连接中断，未收到完成事件，请重试。");
          }
        });
      })
      .catch(function (err) {
        if (seq !== qaStreamSeq) return;
        resetLiveStreamPreview();
        if (err && err.name === "AbortError") {
          showError("已取消本次查询。");
          return;
        }
        if (streamStarted) {
          showError("流式连接中断，未收到完成事件，请重试。");
          return;
        }
        if (terminalHttpError) {
          showError("无法连接问答接口。");
          return;
        }
        return runSyncAnswerFallback(queryText, body, options, started, seq, signal).catch(function (fallbackErr) {
          if (seq !== qaStreamSeq) return;
          resetLiveStreamPreview();
          if (fallbackErr && fallbackErr.name === "AbortError") {
            showError("已取消本次查询。");
            return;
          }
          showError("无法连接问答接口。");
        });
      })
      .then(function () {
        if (seq !== qaStreamSeq) return;
        hideStageProgress();
        qaAbortController = null;
        busy = false;
        setBusy(false);
      });
  }

  function cellText(value) {
    if (value == null) return "";
    if (typeof value === "object") return JSON.stringify(value);
    return String(value);
  }

  function normalizeGrid(grid) {
    if (Array.isArray(grid)) {
      if (!grid.length) return null;
      if (Array.isArray(grid[0])) {
        return grid.map(function (row) { return Array.isArray(row) ? row : [row]; });
      }
      if (typeof grid[0] === "object" && grid[0]) {
        var keys = [];
        for (var i = 0; i < grid.length; i += 1) {
          var rowKeys = Object.keys(grid[i] || {});
          for (var k = 0; k < rowKeys.length; k += 1) {
            if (keys.indexOf(rowKeys[k]) === -1) keys.push(rowKeys[k]);
          }
        }
        var table = [keys];
        for (var r = 0; r < grid.length; r += 1) {
          var line = [];
          var record = grid[r] || {};
          for (var c = 0; c < keys.length; c += 1) line.push(record[keys[c]]);
          table.push(line);
        }
        return table;
      }
      return [grid];
    }
    if (grid && typeof grid === "object") {
      var rows = Array.isArray(grid.rows) ? grid.rows : (Array.isArray(grid.data) ? grid.data : null);
      if (!rows) return null;
      var header = Array.isArray(grid.header) ? [grid.header] : (Array.isArray(grid.columns) ? [grid.columns] : []);
      var body = [];
      for (var n = 0; n < rows.length; n += 1) {
        if (Array.isArray(rows[n])) body.push(rows[n]);
        else if (rows[n] && typeof rows[n] === "object") {
          body.push(Object.keys(rows[n]).map(function (key) { return rows[n][key]; }));
        } else body.push([rows[n]]);
      }
      return header.concat(body);
    }
    return null;
  }

  function buildGridTable(rows) {
    var table = document.createElement("table");
    var tbody = document.createElement("tbody");
    for (var i = 0; i < rows.length; i += 1) {
      var tr = document.createElement("tr");
      var cells = rows[i] || [];
      for (var j = 0; j < cells.length; j += 1) {
        var td = document.createElement("td");
        td.textContent = cellText(cells[j]);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    return table;
  }

  function appendGrid(host, grid) {
    if (Array.isArray(grid) && grid.length === 0) return;
    var normalized = normalizeGrid(grid);
    if (normalized && normalized.length) {
      host.appendChild(buildGridTable(normalized));
      return;
    }
    var pre = document.createElement("pre");
    pre.textContent = typeof grid === "string" ? grid : JSON.stringify(grid, null, 2);
    host.appendChild(pre);
  }

  function tableFromHtml(source) {
    var table = document.createElement("table");
    var rows = source.rows || [];
    for (var i = 0; i < rows.length; i += 1) {
      var tr = document.createElement("tr");
      var cells = rows[i].cells || [];
      for (var j = 0; j < cells.length; j += 1) {
        var td = document.createElement("td");
        td.textContent = cells[j].textContent || "";
        tr.appendChild(td);
      }
      table.appendChild(tr);
    }
    return table;
  }

  function previewHtml(html) {
    var wrap = document.createElement("div");
    var parsed = null;
    try { parsed = new DOMParser().parseFromString(String(html), "text/html"); } catch (err) { parsed = null; }
    if (!parsed || !parsed.body) {
      var raw = document.createElement("pre");
      raw.textContent = String(html);
      wrap.appendChild(raw);
      return wrap;
    }
    var table = parsed.querySelector("table");
    if (table) {
      wrap.appendChild(tableFromHtml(table));
      return wrap;
    }
    var pre = document.createElement("pre");
    pre.textContent = parsed.body.textContent || "";
    wrap.appendChild(pre);
    return wrap;
  }

  function hasAudit(audit) {
    if (audit == null || audit === "") return false;
    if (Array.isArray(audit)) return audit.length > 0;
    if (typeof audit === "object") return Object.keys(audit).length > 0;
    return true;
  }

  function renderAudit(audit) {
    var section = document.getElementById("ev-audit-section");
    var host = document.getElementById("ev-audit");
    clearNode(host);
    if (!hasAudit(audit)) {
      section.hidden = true;
      return;
    }
    section.hidden = false;
    if (Array.isArray(audit) || typeof audit !== "object") {
      var pre = document.createElement("pre");
      pre.textContent = typeof audit === "string" ? audit : JSON.stringify(audit, null, 2);
      host.appendChild(pre);
      return;
    }
    var list = document.createElement("dl");
    list.className = "audit-list";
    var keys = Object.keys(audit);
    for (var i = 0; i < keys.length; i += 1) {
      var term = document.createElement("dt");
      term.textContent = keys[i];
      var detail = document.createElement("dd");
      var value = audit[keys[i]];
      detail.textContent = typeof value === "string" ? value : JSON.stringify(value);
      list.appendChild(term);
      list.appendChild(detail);
    }
    host.appendChild(list);
  }

  function renderEvidence(data, ok) {
    var payload = data && typeof data === "object" ? data : {};
    var banner = document.getElementById("ev-status");
    if (!ok || payload.found === false) {
      banner.hidden = false;
      banner.textContent = payload.reason ? String(payload.reason) : "未找到该证据块";
    } else {
      banner.hidden = true;
      banner.textContent = "";
    }
    document.getElementById("ev-heading").textContent = payload.block_id
      ? "证据来源 · " + payload.block_id
      : "证据来源";
    setText("ev-doc-id", payload.doc_id);
    setText("ev-file-name", payload.file_name);
    setText("ev-block-type", payload.block_type);
    setText("ev-page-no", payload.page_no);
    setText("ev-section-path", payload.section_path);
    var content = document.getElementById("ev-content");
    clearNode(content);
    var wrote = false;
    if (payload.content_text) {
      var pre = document.createElement("pre");
      pre.className = "evidence-text";
      pre.textContent = String(payload.content_text);
      content.appendChild(pre);
      wrote = true;
    }
    if (payload.table_grid_json != null && payload.table_grid_json !== "") {
      appendGrid(content, payload.table_grid_json);
      wrote = true;
    } else if (!payload.content_text && payload.content_html) {
      content.appendChild(previewHtml(payload.content_html));
      wrote = true;
    }
    if (!wrote) {
      var empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "这条证据没有可显示的正文。";
      content.appendChild(empty);
    }
    var footnote = document.getElementById("ev-footnote");
    clearNode(footnote);
    if (payload.linked_footnote_text) {
      document.getElementById("ev-footnote-section").hidden = false;
      var paragraph = document.createElement("p");
      paragraph.textContent = String(payload.linked_footnote_text);
      footnote.appendChild(paragraph);
    } else {
      document.getElementById("ev-footnote-section").hidden = true;
    }
    renderAudit(payload.property_audit);
  }

  function openEvidence(blockId, propId, scopeOverride) {
    if (!blockId) return;
    var serial = evidenceSerial + 1;
    evidenceSerial = serial;
    var root = document.getElementById("evidence-root");
    root.hidden = false;
    document.getElementById("ev-heading").textContent = "证据来源 · " + String(blockId);
    var banner = document.getElementById("ev-status");
    banner.hidden = false;
    banner.textContent = "正在读取证据…";
    setText("ev-doc-id", null);
    setText("ev-file-name", null);
    setText("ev-block-type", null);
    setText("ev-page-no", null);
    setText("ev-section-path", null);
    clearNode(document.getElementById("ev-content"));
    document.getElementById("ev-footnote-section").hidden = true;
    document.getElementById("ev-audit-section").hidden = true;
    var params = new URLSearchParams();
    if (propId) params.set("prop_id", String(propId));
    params.set("caller_scope_filter", scopeOverride || currentScope());
    var url = "/api/v1/evidence/" + encodeURIComponent(String(blockId)) + "?" + params.toString();
    fetch(url, { headers: buildAuthHeaders({ Accept: "application/json" }) })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, data: data };
        });
      })
      .then(function (result) {
        if (serial !== evidenceSerial) return;
        if (!result.data || typeof result.data !== "object") {
          renderEvidence({ found: false, reason: "读取证据失败。", block_id: blockId }, false);
          return;
        }
        renderEvidence(result.data, result.ok);
      })
      .catch(function () {
        if (serial !== evidenceSerial) return;
        renderEvidence({ found: false, reason: "读取证据失败。", block_id: blockId }, false);
      });
  }

  function closeDrawer() {
    document.getElementById("evidence-root").hidden = true;
  }

  function switchTab(tabId) {
    var active = (tabId === "exp" || tabId === "review") ? tabId : "qa";
    var tabs = ["qa", "exp", "review"];
    for (var i = 0; i < tabs.length; i += 1) {
      var key = tabs[i];
      var isCurrent = key === active;
      var btn = document.getElementById("tab-" + key);
      var panel = document.getElementById("panel-" + key);
      if (btn) {
        btn.className = isCurrent ? "tab-btn is-active" : "tab-btn";
        btn.setAttribute("aria-selected", isCurrent ? "true" : "false");
      }
      if (panel) panel.hidden = !isCurrent;
    }
    if (active === "exp" && !projectsLoaded) {
      refreshAuthorizedProjects();
    }
    if (active === "review" && !reviewLoaded) {
      loadReviewQueue(0);
    }
  }

  function showExpStatus(message) {
    var node = document.getElementById("expStatus");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function showExpError(message) {
    var node = document.getElementById("expError");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function showExpAdviseError(message) {
    var node = document.getElementById("expAdviseError");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function appendEmptyRow(tbody, colSpan, text) {
    var tr = document.createElement("tr");
    var td = document.createElement("td");
    td.colSpan = colSpan;
    td.className = "muted";
    td.textContent = text;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  function joinOrDash(list) {
    if (!Array.isArray(list) || list.length === 0) return "—";
    var clean = [];
    for (var i = 0; i < list.length; i += 1) {
      if (list[i] != null && String(list[i]).trim()) clean.push(String(list[i]));
    }
    return clean.length ? clean.join("；") : "—";
  }

  function renderProjectSnapshot(snapshot) {
    if (!snapshot || typeof snapshot !== "object") return;
    document.getElementById("expSummaryCard").hidden = false;
    document.getElementById("expTitle").textContent = snapshot.title || snapshot.project_code || "—";
    document.getElementById("expFamily").textContent = snapshot.polymer_family || "—";
    document.getElementById("expRunCount").textContent = String(snapshot.run_count || 0) + " runs";
    document.getElementById("expScope").textContent = snapshot.scope_tag || "—";
    document.getElementById("expProjectStatus").textContent = snapshot.status || "—";

    var jointBanner = document.getElementById("expJointBanner");
    if (snapshot.joint_summary) {
      jointBanner.hidden = false;
      if (snapshot.joint_must_total === 0) {
        jointBanner.className = "joint-banner";
        jointBanner.textContent = "无必须项指标 · " + String(snapshot.joint_summary);
      } else if (snapshot.joint_feasible === true) {
        jointBanner.className = "joint-banner is-feasible";
        jointBanner.textContent = "联合可行 · " + String(snapshot.joint_summary);
      } else if (snapshot.joint_feasible === false) {
        jointBanner.className = "joint-banner is-infeasible";
        var bestNote = snapshot.joint_best_run_code
          ? "（最优折中轮次：" + String(snapshot.joint_best_run_code) + "）"
          : "（无可用达标轮次）";
        jointBanner.textContent = "Pareto 权衡提示" + bestNote + " · " + String(snapshot.joint_summary);
      } else {
        jointBanner.className = "joint-banner";
        jointBanner.textContent = String(snapshot.joint_summary);
      }
    } else {
      jointBanner.hidden = true;
      jointBanner.textContent = "";
      jointBanner.className = "joint-banner";
    }

    var gapsBody = document.getElementById("expGapsBody");
    clearNode(gapsBody);
    var gaps = Array.isArray(snapshot.target_gaps) ? snapshot.target_gaps : [];
    if (!gaps.length) {
      appendEmptyRow(gapsBody, 5, "暂无目标规格记录。");
    } else {
      for (var i = 0; i < gaps.length; i += 1) {
        var gap = gaps[i] || {};
        var tr = document.createElement("tr");
        var tdProp = document.createElement("td");
        tdProp.textContent = gap.property_name_std || "—";
        tr.appendChild(tdProp);

        var tdTarget = document.createElement("td");
        tdTarget.textContent = [gap.op || "", gap.target_display || ""].join(" ").trim() || "—";
        tr.appendChild(tdTarget);

        var tdBest = document.createElement("td");
        var bestParts = [];
        if (gap.best_run_code) bestParts.push(String(gap.best_run_code));
        if (gap.best_value_display) bestParts.push(String(gap.best_value_display));
        tdBest.textContent = bestParts.length ? bestParts.join(": ") : "—";
        tr.appendChild(tdBest);

        var tdMet = document.createElement("td");
        var isMismatch = Boolean(gap.condition_mismatch)
          || (gap.status_note && String(gap.status_note).indexOf("condition_state_mismatch") !== -1);
        var pill = document.createElement("span");
        pill.className = gap.met ? "tag pill-met" : "tag pill-unmet";
        pill.textContent = gap.met ? "已达标" : "未达标";
        tdMet.appendChild(pill);
        if (isMismatch) {
          var mismatchPill = document.createElement("span");
          mismatchPill.className = "tag pill-mismatch";
          mismatchPill.textContent = "工况不匹配";
          mismatchPill.style.marginLeft = "0.3rem";
          tdMet.appendChild(mismatchPill);
        }
        tr.appendChild(tdMet);

        var tdNote = document.createElement("td");
        tdNote.textContent = gap.status_note || "—";
        tr.appendChild(tdNote);

        gapsBody.appendChild(tr);
      }
    }

    var deltasBody = document.getElementById("expDeltasBody");
    clearNode(deltasBody);
    var deltas = Array.isArray(snapshot.lineage_deltas) ? snapshot.lineage_deltas : [];
    if (!deltas.length) {
      appendEmptyRow(deltasBody, 5, "暂无父子轮次迭代对比。");
    } else {
      for (var d = 0; d < deltas.length; d += 1) {
        var delta = deltas[d] || {};
        var dtr = document.createElement("tr");
        var dPath = document.createElement("td");
        dPath.textContent = String(delta.parent_run_code || "?") + " -> " + String(delta.child_run_code || "?");
        dtr.appendChild(dPath);

        var dForm = document.createElement("td");
        dForm.textContent = joinOrDash(delta.formulation_changes);
        dtr.appendChild(dForm);

        var dProc = document.createElement("td");
        dProc.textContent = joinOrDash(delta.process_changes);
        dtr.appendChild(dProc);

        var dProp = document.createElement("td");
        dProp.textContent = joinOrDash(delta.property_changes);
        dtr.appendChild(dProp);

        var dStatus = document.createElement("td");
        dStatus.textContent = delta.child_status || "—";
        dtr.appendChild(dStatus);

        deltasBody.appendChild(dtr);
      }
    }

    var redlinesHost = document.getElementById("expRedlinesList");
    clearNode(redlinesHost);
    var redlines = Array.isArray(snapshot.redlines) ? snapshot.redlines : [];
    if (!redlines.length) {
      var none = document.createElement("p");
      none.className = "muted";
      none.textContent = "暂无阻断或预警红线记录。";
      redlinesHost.appendChild(none);
    } else {
      for (var r = 0; r < redlines.length; r += 1) {
        var rl = redlines[r] || {};
        var isBlocker = rl.severity === "blocker";
        var card = document.createElement("div");
        card.className = isBlocker ? "redline-card is-blocker" : "redline-card";

        var head = document.createElement("div");
        head.className = "redline-head";
        var sevPill = document.createElement("span");
        sevPill.className = isBlocker ? "tag pill-blocker" : "tag pill-warning";
        sevPill.textContent = rl.severity || "warning";
        head.appendChild(sevPill);

        var runTag = document.createElement("strong");
        runTag.textContent = rl.run_code || "—";
        head.appendChild(runTag);

        if (rl.failure_category) {
          var catTag = document.createElement("span");
          catTag.className = "badge";
          catTag.textContent = String(rl.failure_category);
          head.appendChild(catTag);
        }
        card.appendChild(head);

        var summary = document.createElement("div");
        summary.textContent = rl.summary_text || "—";
        card.appendChild(summary);

        if (rl.formulation_hint || rl.process_hint) {
          var hintLine = document.createElement("div");
          hintLine.className = "redline-meta";
          var hintParts = [];
          if (rl.formulation_hint) hintParts.push("配方：" + rl.formulation_hint);
          if (rl.process_hint) hintParts.push("工艺：" + rl.process_hint);
          hintLine.textContent = hintParts.join(" · ");
          card.appendChild(hintLine);
        }
        redlinesHost.appendChild(card);
      }
    }
  }

  function renderExpAdviseResult(payload) {
    if (!payload || typeof payload !== "object") return;
    if (payload.snapshot) renderProjectSnapshot(payload.snapshot);
    document.getElementById("expResultCard").hidden = false;

    var abstainBadge = document.getElementById("expAbstainBadge");
    if (payload.abstained) {
      abstainBadge.hidden = false;
      abstainBadge.textContent = "abstained" + (payload.abstention_reason ? " · " + payload.abstention_reason : "");
    } else {
      abstainBadge.hidden = true;
      abstainBadge.textContent = "";
    }

    var warnHost = document.getElementById("expWarnings");
    clearNode(warnHost);
    var warnings = Array.isArray(payload.guardrail_warnings) ? payload.guardrail_warnings : [];
    warnHost.hidden = warnings.length === 0;
    for (var w = 0; w < warnings.length; w += 1) {
      var item = warnings[w] || {};
      var chip = document.createElement("span");
      chip.className = item.severity === "blocker" ? "tag pill-blocker" : "tag pill-warning";
      chip.textContent = (item.code ? String(item.code) + ": " : "") + String(item.message || "");
      warnHost.appendChild(chip);
    }

    var fileNames = Object.create(null);
    var refs = Array.isArray(payload.literature_refs) ? payload.literature_refs : [];
    for (var i = 0; i < refs.length; i += 1) {
      var ref = refs[i] || {};
      if (ref.doc_id && ref.file_name) fileNames[String(ref.doc_id)] = String(ref.file_name);
    }
    renderProse(document.getElementById("expProposalBody"), payload.proposal_text || "", fileNames, "public");

    var litSection = document.getElementById("expLitSection");
    var litList = document.getElementById("expLitList");
    clearNode(litList);
    if (refs.length) {
      litSection.hidden = false;
      for (var l = 0; l < refs.length; l += 1) {
        var lref = refs[l] || {};
        litList.appendChild(
          citationButton(
            lref.doc_id,
            lref.block_id,
            lref.page_no,
            null,
            "",
            fileNames,
            lref.file_name || "",
            "public"
          )
        );
      }
    } else {
      litSection.hidden = true;
    }

    if (payload.doe_recommendation && typeof payload.doe_recommendation === "object") {
      renderDoeRecommendation(payload.doe_recommendation);
    }
  }

  function showNodeMsg(id, message) {
    var node = document.getElementById(id);
    if (!node) return;
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = String(message);
    }
  }

  function invalidateCloneDryRun() {
    cloneDryRunPassed = false;
    var submitBtn = document.getElementById("expCloneSubmitBtn");
    if (submitBtn) submitBtn.disabled = true;
  }

  function updateCloneWtSum() {
    var tbody = document.getElementById("expCloneFormBody");
    var meter = document.getElementById("expCloneWtSum");
    if (!tbody || !meter) return;
    var rows = tbody.querySelectorAll("tr");
    var sum = 0;
    var wtCount = 0;
    for (var i = 0; i < rows.length; i += 1) {
      var valInput = rows[i].querySelector(".clone-comp-val");
      var unitSel = rows[i].querySelector(".clone-comp-unit");
      if (!valInput || !unitSel) continue;
      if (unitSel.value === "wt%") {
        var num = Number(valInput.value);
        if (Number.isFinite(num)) {
          sum += num;
          wtCount += 1;
        }
      }
    }
    var fixed = sum.toFixed(2);
    if (wtCount === 0) {
      meter.className = "badge";
      meter.textContent = "当前 wt% 合计：" + fixed + "%";
    } else if (sum >= 99.5 && sum <= 100.5) {
      meter.className = "badge wt-meter-ok";
      meter.textContent = "当前 wt% 合计：" + fixed + "% ✓";
    } else {
      meter.className = "badge wt-meter-bad";
      meter.textContent = "当前 wt% 合计：" + fixed + "%（需在 99.5~100.5%）";
    }
  }

  function makeSelect(options, selectedValue, className) {
    var sel = document.createElement("select");
    if (className) sel.className = className;
    var target = selectedValue == null ? "" : String(selectedValue);
    var matched = false;
    for (var i = 0; i < options.length; i += 1) {
      var opt = document.createElement("option");
      opt.value = options[i];
      opt.textContent = options[i];
      if (options[i] === target) {
        opt.selected = true;
        matched = true;
      }
      sel.appendChild(opt);
    }
    if (target && !matched) {
      var extra = document.createElement("option");
      extra.value = target;
      extra.textContent = target;
      extra.selected = true;
      sel.appendChild(extra);
    }
    return sel;
  }

  function appendCloneFormulationRow(item) {
    var tbody = document.getElementById("expCloneFormBody");
    if (!tbody) return;
    var comp = item && typeof item === "object" ? item : {};
    var tr = document.createElement("tr");

    var tdRole = document.createElement("td");
    var roleSel = makeSelect(COMPONENT_ROLES, comp.component_role || "other", "clone-comp-role");
    roleSel.addEventListener("change", invalidateCloneDryRun);
    tdRole.appendChild(roleSel);
    tr.appendChild(tdRole);

    var tdName = document.createElement("td");
    var nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.className = "clone-comp-name";
    nameInput.placeholder = "物料名称";
    nameInput.spellcheck = false;
    nameInput.value = comp.material_name == null ? "" : String(comp.material_name);
    nameInput.addEventListener("input", invalidateCloneDryRun);
    tdName.appendChild(nameInput);
    tr.appendChild(tdName);

    var tdVal = document.createElement("td");
    var valInput = document.createElement("input");
    valInput.type = "number";
    valInput.step = "0.01";
    valInput.className = "clone-comp-val";
    valInput.value = comp.amount_value != null ? String(comp.amount_value) : "";
    valInput.addEventListener("input", function () {
      updateCloneWtSum();
      invalidateCloneDryRun();
    });
    tdVal.appendChild(valInput);
    tr.appendChild(tdVal);

    var tdUnit = document.createElement("td");
    var unitSel = makeSelect(AMOUNT_UNITS, comp.amount_unit || "wt%", "clone-comp-unit");
    unitSel.addEventListener("change", function () {
      updateCloneWtSum();
      invalidateCloneDryRun();
    });
    tdUnit.appendChild(unitSel);
    tr.appendChild(tdUnit);

    var tdOp = document.createElement("td");
    var delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-xs is-danger";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", function () {
      if (tr.parentNode) tr.parentNode.removeChild(tr);
      updateCloneWtSum();
      invalidateCloneDryRun();
    });
    tdOp.appendChild(delBtn);
    tr.appendChild(tdOp);

    tbody.appendChild(tr);
    updateCloneWtSum();
  }

  function parseLeadingFloat(raw) {
    var text = String(raw == null ? "" : raw).trim();
    if (!text) return null;
    if (/\d\s*[-~–—±]\s*\d/.test(text) || /[+-]?(?:\d+\.?\d*|\.\d+)\s*(?:to|至)\s*[+-]?(?:\d+\.?\d*|\.\d+)/i.test(text)) {
      return null;
    }
    var m = /^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(?:\s*[^\d\s].*)?$/.exec(text);
    if (!m) return null;
    var num = Number(m[1]);
    return Number.isFinite(num) ? num : null;
  }

  function appendCloneProcessRow(item) {
    var tbody = document.getElementById("expCloneProcBody");
    if (!tbody) return;
    var param = item && typeof item === "object" ? item : {};
    var tr = document.createElement("tr");
    if (param.si_value != null && param.si_value !== "" && Number.isFinite(Number(param.si_value))) {
      tr.dataset.siValue = String(Number(param.si_value));
    } else {
      tr.dataset.siValue = "";
    }

    var tdStage = document.createElement("td");
    var stageSel = makeSelect(PROCESS_STAGES, param.stage || "compounding", "clone-proc-stage");
    stageSel.addEventListener("change", invalidateCloneDryRun);
    tdStage.appendChild(stageSel);
    tr.appendChild(tdStage);

    var tdName = document.createElement("td");
    var nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.className = "clone-proc-name";
    nameInput.placeholder = "如 melt_temp";
    nameInput.spellcheck = false;
    nameInput.value = param.param_name_std == null ? "" : String(param.param_name_std);
    nameInput.addEventListener("input", invalidateCloneDryRun);
    tdName.appendChild(nameInput);
    tr.appendChild(tdName);

    var tdVal = document.createElement("td");
    var valInput = document.createElement("input");
    valInput.type = "text";
    valInput.className = "clone-proc-val";
    valInput.placeholder = "如 280";
    valInput.spellcheck = false;
    valInput.value = param.raw_value_str == null ? "" : String(param.raw_value_str);
    valInput.addEventListener("input", function () {
      var parsed = parseLeadingFloat(valInput.value);
      tr.dataset.siValue = parsed != null ? String(parsed) : "";
      invalidateCloneDryRun();
    });
    tdVal.appendChild(valInput);
    tr.appendChild(tdVal);

    var tdUnit = document.createElement("td");
    var unitInput = document.createElement("input");
    unitInput.type = "text";
    unitInput.className = "clone-proc-unit";
    unitInput.placeholder = "可选";
    unitInput.spellcheck = false;
    unitInput.value = param.si_unit == null ? "" : String(param.si_unit);
    unitInput.addEventListener("input", invalidateCloneDryRun);
    tdUnit.appendChild(unitInput);
    tr.appendChild(tdUnit);

    var tdOp = document.createElement("td");
    var delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-xs is-danger";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", function () {
      if (tr.parentNode) tr.parentNode.removeChild(tr);
      invalidateCloneDryRun();
    });
    tdOp.appendChild(delBtn);
    tr.appendChild(tdOp);

    tbody.appendChild(tr);
  }

  function suggestNextRunCode(runs) {
    var maxNum = 0;
    var prefix = "Run-";
    var padLen = 2;
    if (Array.isArray(runs)) {
      for (var i = 0; i < runs.length; i += 1) {
        var code = String((runs[i] && runs[i].run_code) || "").trim();
        var m = /^([A-Za-z_-]*?)(\d+)$/.exec(code);
        if (m) {
          var n = Number(m[2]);
          if (Number.isFinite(n) && n > maxNum) {
            maxNum = n;
            prefix = m[1] || "Run-";
            padLen = Math.max(m[2].length, 2);
          }
        }
      }
    }
    var nextStr = String(maxNum + 1);
    while (nextStr.length < padLen) nextStr = "0" + nextStr;
    return prefix + nextStr;
  }

  function findRunByCode(runCode) {
    var target = String(runCode || "").trim();
    if (!target) return null;
    for (var i = 0; i < loadedSnapshotRuns.length; i += 1) {
      var r = loadedSnapshotRuns[i];
      if (r && String(r.run_code || "") === target) return r;
    }
    return null;
  }

  function populateCloneFromRun(runObj) {
    var formBody = document.getElementById("expCloneFormBody");
    var procBody = document.getElementById("expCloneProcBody");
    clearNode(formBody);
    clearNode(procBody);
    if (runObj && Array.isArray(runObj.formulation)) {
      for (var i = 0; i < runObj.formulation.length; i += 1) {
        appendCloneFormulationRow(runObj.formulation[i]);
      }
    }
    if (runObj && Array.isArray(runObj.process_params)) {
      for (var p = 0; p < runObj.process_params.length; p += 1) {
        appendCloneProcessRow(runObj.process_params[p]);
      }
    }
    updateCloneWtSum();
    invalidateCloneDryRun();
  }

  function syncCloneParentOptions(runs) {
    loadedSnapshotRuns = Array.isArray(runs) ? runs : [];
    var sel = document.getElementById("expCloneParentSelect");
    if (!sel) return;
    var prev = sel.value;
    clearNode(sel);
    var emptyOpt = document.createElement("option");
    emptyOpt.value = "";
    emptyOpt.textContent = "— 选择历史批次（可选） —";
    sel.appendChild(emptyOpt);
    var latestCode = "";
    for (var i = 0; i < loadedSnapshotRuns.length; i += 1) {
      var r = loadedSnapshotRuns[i] || {};
      var code = String(r.run_code || "").trim();
      if (!code) continue;
      latestCode = code;
      var opt = document.createElement("option");
      opt.value = code;
      opt.textContent = code + (r.overall_status ? " · " + String(r.overall_status) : "");
      sel.appendChild(opt);
    }
    var newCodeInput = document.getElementById("expCloneNewCode");
    if (newCodeInput && !newCodeInput.value.trim()) {
      newCodeInput.value = suggestNextRunCode(loadedSnapshotRuns);
    }
    if (prev && findRunByCode(prev)) {
      sel.value = prev;
    } else if (latestCode) {
      sel.value = latestCode;
      if (!document.getElementById("expCloneFormBody").children.length) {
        populateCloneFromRun(findRunByCode(latestCode));
      }
    }
  }

  function applyDoeCandidateToCloneForm(cand) {
    if (!cand || typeof cand !== "object") return;
    var formBody = document.getElementById("expCloneFormBody");
    var procBody = document.getElementById("expCloneProcBody");
    var parentSel = document.getElementById("expCloneParentSelect");
    var parentCode = parentSel ? parentSel.value : "";
    var baseRun = findRunByCode(parentCode);

    var roleMap = Object.create(null);
    for (var ri = 0; ri < loadedSnapshotRuns.length; ri += 1) {
      var runItem = loadedSnapshotRuns[ri];
      if (!runItem || !Array.isArray(runItem.formulation)) continue;
      for (var rc = 0; rc < runItem.formulation.length; rc += 1) {
        var compItem = runItem.formulation[rc];
        if (compItem && compItem.material_name) {
          var normMat = String(compItem.material_name).trim().toLowerCase();
          if (normMat && compItem.component_role) {
            roleMap[normMat] = compItem.component_role;
          }
        }
      }
    }
    if (baseRun && Array.isArray(baseRun.formulation)) {
      for (var r = 0; r < baseRun.formulation.length; r += 1) {
        var bc = baseRun.formulation[r];
        if (bc && bc.material_name) {
          var baseKey = String(bc.material_name).trim().toLowerCase();
          if (baseKey && bc.component_role) {
            roleMap[baseKey] = bc.component_role;
          }
        }
      }
    }

    if (cand.formulation_wt_pct && typeof cand.formulation_wt_pct === "object") {
      var fKeys = Object.keys(cand.formulation_wt_pct);
      if (fKeys.length) {
        clearNode(formBody);
        for (var i = 0; i < fKeys.length; i += 1) {
          var matName = fKeys[i];
          var matKey = String(matName || "").trim().toLowerCase();
          appendCloneFormulationRow({
            component_role: roleMap[matKey] || "other",
            material_name: matName,
            amount_value: cand.formulation_wt_pct[matName],
            amount_unit: "wt%"
          });
        }
      }
    }

    if (cand.process_settings && typeof cand.process_settings === "object") {
      var pKeys = Object.keys(cand.process_settings);
      if (pKeys.length) {
        clearNode(procBody);
        var used = Object.create(null);
        if (baseRun && Array.isArray(baseRun.process_params)) {
          for (var bp = 0; bp < baseRun.process_params.length; bp += 1) {
            var pCopy = Object.assign({}, baseRun.process_params[bp]);
            var pname = String(pCopy.param_name_std || "");
            var stageName = String(pCopy.stage || "other");
            var matchedKey = null;
            if (Object.prototype.hasOwnProperty.call(cand.process_settings, pname)) matchedKey = pname;
            else if (Object.prototype.hasOwnProperty.call(cand.process_settings, stageName + "." + pname)) matchedKey = stageName + "." + pname;
            if (matchedKey !== null) {
              var candVal = cand.process_settings[matchedKey];
              var existingRaw = String(pCopy.raw_value_str == null ? "" : pCopy.raw_value_str).trim();
              var siUnit = String(pCopy.si_unit == null ? "" : pCopy.si_unit).trim();
              if (!siUnit && existingRaw) {
                var uMatch = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s+([^\d\s].*)$/.exec(existingRaw);
                if (uMatch) siUnit = uMatch[1].trim();
              }
              var numCand = (typeof candVal === "number") ? candVal : Number(candVal);
              if (candVal !== "" && candVal != null && Number.isFinite(numCand)) {
                pCopy.si_value = numCand;
                pCopy.raw_value_str = siUnit ? (String(numCand) + " " + siUnit) : String(numCand);
              } else {
                pCopy.raw_value_str = String(candVal);
                pCopy.si_value = parseLeadingFloat(pCopy.raw_value_str);
              }
              used[matchedKey] = true;
            }
            appendCloneProcessRow(pCopy);
          }
        }
        for (var k = 0; k < pKeys.length; k += 1) {
          var pk = pKeys[k];
          if (!used[pk]) {
            var dotIdx = pk.indexOf(".");
            var st = dotIdx > 0 ? pk.slice(0, dotIdx) : "other";
            var nm = dotIdx > 0 ? pk.slice(dotIdx + 1) : pk;
            if (PROCESS_STAGES.indexOf(st) === -1) {
              st = "other";
              nm = pk;
            }
            var unmatchedVal = cand.process_settings[pk];
            var unmatchedNum = (typeof unmatchedVal === "number") ? unmatchedVal : Number(unmatchedVal);
            var unmatchedSi = (unmatchedVal !== "" && unmatchedVal != null && Number.isFinite(unmatchedNum))
              ? unmatchedNum
              : parseLeadingFloat(unmatchedVal);
            appendCloneProcessRow({
              stage: st,
              param_name_std: nm,
              raw_value_str: String(unmatchedVal),
              si_value: unmatchedSi
            });
          }
        }
      }
    }

    var hypInput = document.getElementById("expCloneHypothesis");
    if (hypInput) {
      var label = cand.candidate_code || "DoE";
      hypInput.value = cand.rationale ? (String(label) + ": " + String(cand.rationale)) : ("来自 DoE 候选 " + String(label));
    }
    updateCloneWtSum();
    invalidateCloneDryRun();
    showNodeMsg("expCloneStatusMsg", "已从 DoE 候选 " + String(cand.candidate_code || "") + " 预填配方与工艺，请检查 wt% 合计并先执行预检校验。");
    var cloneCard = document.getElementById("expCloneCard");
    if (cloneCard && typeof cloneCard.scrollIntoView === "function") {
      cloneCard.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  function formatKvList(items, suffix) {
    if (!items || typeof items !== "object") return "—";
    var keys = Object.keys(items);
    if (!keys.length) return "—";
    var out = [];
    for (var k = 0; k < keys.length; k += 1) {
      var val = items[keys[k]];
      out.push(keys[k] + ": " + String(val) + (suffix ? " " + suffix : ""));
    }
    return out.join("；");
  }

  function renderDoeRecommendation(doe) {
    if (!doe || typeof doe !== "object") return;
    var doeSection = document.getElementById("expDoeSection");
    if (doeSection) doeSection.hidden = false;
    document.getElementById("expDoeMethod").textContent = doe.method || "—";
    var confParts = [];
    if (doe.confidence) confParts.push("confidence: " + String(doe.confidence));
    if (doe.n_runs_used != null) confParts.push("n=" + String(doe.n_runs_used));
    document.getElementById("expDoeConfidence").textContent = confParts.length ? confParts.join(" · ") : "—";
    var notesText = Array.isArray(doe.notes) ? doe.notes.join("；") : "";
    showNodeMsg("expDoeRationale", notesText);

    var factorsBody = document.getElementById("expDoeFactorsBody");
    clearNode(factorsBody);
    var factors = Array.isArray(doe.active_factors) ? doe.active_factors : [];
    if (!factors.length) {
      appendEmptyRow(factorsBody, 4, "暂无可用因子敏感度统计。");
    } else {
      for (var i = 0; i < factors.length; i += 1) {
        var f = factors[i] || {};
        var ftr = document.createElement("tr");
        var tdName = document.createElement("td");
        tdName.textContent = (f.label || f.factor_key || "—") + (f.factor_kind ? " (" + String(f.factor_kind) + ")" : "");
        ftr.appendChild(tdName);

        var tdRange = document.createElement("td");
        var rangeText = String(f.observed_min != null ? f.observed_min : "?")
          + " ~ " + String(f.observed_max != null ? f.observed_max : "?")
          + (f.unit ? " " + String(f.unit) : "");
        if (f.best_run_value != null) rangeText += "（最优: " + String(f.best_run_value) + "）";
        tdRange.textContent = rangeText;
        ftr.appendChild(tdRange);

        var tdEffect = document.createElement("td");
        tdEffect.textContent = formatKvList(f.sensitivity_by_target, "");
        ftr.appendChild(tdEffect);

        var tdDir = document.createElement("td");
        tdDir.textContent = f.effect_direction || "—";
        ftr.appendChild(tdDir);

        factorsBody.appendChild(ftr);
      }
    }

    var candsBody = document.getElementById("expDoeCandidatesBody");
    clearNode(candsBody);
    var candidates = Array.isArray(doe.candidates) ? doe.candidates : [];
    if (!candidates.length) {
      appendEmptyRow(candsBody, 5, "暂无候选 DoE 试验点。");
    } else {
      for (var c = 0; c < candidates.length; c += 1) {
        (function (cand, idx) {
          var ctr = document.createElement("tr");
          var tdId = document.createElement("td");
          tdId.textContent = cand.candidate_code || ("DoE-" + String(idx + 1));
          ctr.appendChild(tdId);

          var tdForm = document.createElement("td");
          tdForm.textContent = formatKvList(cand.formulation_wt_pct, "wt%");
          if (cand.wt_sum_ok === false) {
            var badWt = makeBadge("wt%需核对", "badge-error");
            badWt.style.marginLeft = "0.3rem";
            tdForm.appendChild(badWt);
          }
          ctr.appendChild(tdForm);

          var tdProc = document.createElement("td");
          tdProc.textContent = formatKvList(cand.process_settings, "");
          ctr.appendChild(tdProc);

          var tdNote = document.createElement("td");
          var noteParts = [];
          if (cand.strategy) noteParts.push("[" + String(cand.strategy) + "]");
          if (cand.desirability_score != null) noteParts.push("D=" + Number(cand.desirability_score).toFixed(2));
          if (cand.avoids_blockers === false) noteParts.push("⚠ 接近红线");
          if (cand.rationale) noteParts.push(String(cand.rationale));
          tdNote.textContent = noteParts.length ? noteParts.join(" ") : "—";
          ctr.appendChild(tdNote);

          var tdOp = document.createElement("td");
          var fillBtn = document.createElement("button");
          fillBtn.type = "button";
          fillBtn.className = "btn-xs";
          fillBtn.textContent = "带入微调表单";
          fillBtn.addEventListener("click", function () { applyDoeCandidateToCloneForm(cand); });
          tdOp.appendChild(fillBtn);
          ctr.appendChild(tdOp);

          candsBody.appendChild(ctr);
        })(candidates[c] || {}, c);
      }
    }
  }

  function loadProjectDoe() {
    var code = normalizeProjectCode(document.getElementById("expProjectCode").value);
    if (!code) {
      showNodeMsg("expDoeError", "请先输入课题代号（如 pa66_fr_demo）。");
      return;
    }
    var doeSection = document.getElementById("expDoeSection");
    if (doeSection) doeSection.hidden = false;
    var btn = document.getElementById("expLoadDoeBtn");
    btn.disabled = true;
    showNodeMsg("expDoeError", "");
    showNodeMsg("expDoeStatus", "正在计算确定性 DoE 建议…");
    var scope = "project:" + code;
    var url = "/api/v1/projects/" + encodeURIComponent(code)
      + "/doe?caller_scope_filter=" + encodeURIComponent(scope);
    fetch(url, { headers: buildAuthHeaders({ Accept: "application/json" }) })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok || !result.data || typeof result.data !== "object") {
          showNodeMsg("expDoeStatus", "");
          showNodeMsg("expDoeError", describeError(result.data, result.status));
          return;
        }
        renderDoeRecommendation(result.data);
        showNodeMsg("expDoeStatus", "已生成 DoE 建议（方法：" + String(result.data.method || "—") + "）。");
      })
      .catch(function () {
        showNodeMsg("expDoeStatus", "");
        showNodeMsg("expDoeError", "无法连接 DoE 建议接口。");
      })
      .then(function () {
        btn.disabled = false;
      });
  }

  function collectClonePayload(dryRun) {
    var formulation = [];
    var fRows = document.getElementById("expCloneFormBody").querySelectorAll("tr");
    for (var i = 0; i < fRows.length; i += 1) {
      var name = fRows[i].querySelector(".clone-comp-name").value.trim();
      var rawVal = fRows[i].querySelector(".clone-comp-val").value;
      var numVal = Number(rawVal);
      if (!name || rawVal === "" || !Number.isFinite(numVal)) continue;
      formulation.push({
        component_role: fRows[i].querySelector(".clone-comp-role").value,
        material_name: name,
        amount_value: numVal,
        amount_unit: fRows[i].querySelector(".clone-comp-unit").value
      });
    }
    var processParams = [];
    var pRows = document.getElementById("expCloneProcBody").querySelectorAll("tr");
    for (var p = 0; p < pRows.length; p += 1) {
      var pname = pRows[p].querySelector(".clone-proc-name").value.trim();
      var pval = pRows[p].querySelector(".clone-proc-val").value.trim();
      if (!pname || !pval) continue;
      var punit = pRows[p].querySelector(".clone-proc-unit").value.trim();
      var storedSi = pRows[p].dataset ? pRows[p].dataset.siValue : "";
      var siVal = null;
      if (storedSi !== "" && storedSi != null && Number.isFinite(Number(storedSi))) {
        siVal = Number(storedSi);
      } else {
        var parsedSi = parseLeadingFloat(pval);
        if (parsedSi != null) siVal = parsedSi;
      }
      var entry = {
        stage: pRows[p].querySelector(".clone-proc-stage").value,
        param_name_std: pname,
        raw_value_str: pval,
        si_value: siVal
      };
      if (punit) entry.si_unit = punit;
      processParams.push(entry);
    }
    var parentCode = document.getElementById("expCloneParentSelect").value.trim();
    var newCode = document.getElementById("expCloneNewCode").value.trim();
    var hyp = document.getElementById("expCloneHypothesis").value.trim();
    var payload = {
      new_run_code: newCode,
      parent_run_code: parentCode,
      overall_status: document.getElementById("expCloneStatus").value,
      hypothesis_text: hyp || null,
      formulation: formulation,
      process_params: processParams,
      dry_run: Boolean(dryRun),
      enqueue_outbox: true,
      sync: false,
      allow_v1_write: false
    };
    return payload;
  }

  function renderValidationIssues(host, issues) {
    if (!Array.isArray(issues) || !issues.length) return;
    var heading = document.createElement("h3");
    heading.className = "section-gap";
    heading.textContent = "校验问题 (" + String(issues.length) + ")";
    host.appendChild(heading);
    var wrap = document.createElement("div");
    wrap.className = "table-wrap";
    var table = document.createElement("table");
    var thead = document.createElement("thead");
    var headTr = document.createElement("tr");
    var cols = ["severity", "field", "message"];
    for (var c = 0; c < cols.length; c += 1) {
      var th = document.createElement("th");
      th.scope = "col";
      th.textContent = cols[c];
      headTr.appendChild(th);
    }
    thead.appendChild(headTr);
    table.appendChild(thead);
    var tbody = document.createElement("tbody");
    for (var i = 0; i < issues.length; i += 1) {
      var issue = issues[i] || {};
      var tr = document.createElement("tr");
      var tdSev = document.createElement("td");
      var pill = document.createElement("span");
      var sev = String(issue.severity || "warning");
      pill.className = (sev === "error" || sev === "blocker") ? "tag pill-blocker" : "tag pill-warning";
      pill.textContent = sev;
      tdSev.appendChild(pill);
      tr.appendChild(tdSev);
      var tdField = document.createElement("td");
      tdField.textContent = issue.field || "—";
      tr.appendChild(tdField);
      var tdMsg = document.createElement("td");
      tdMsg.textContent = issue.message || "—";
      tr.appendChild(tdMsg);
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    wrap.appendChild(table);
    host.appendChild(wrap);
  }

  function renderCloneResult(data) {
    var host = document.getElementById("expCloneResult");
    clearNode(host);
    if (!data || typeof data !== "object") {
      host.hidden = true;
      return;
    }
    host.hidden = false;
    var row = document.createElement("div");
    row.className = "import-summary-row";
    row.appendChild(makeBadge(data.dry_run ? "Dry-Run 预检" : "已提交入库", data.dry_run ? "" : "badge-safe"));
    row.appendChild(makeBadge(data.valid ? "校验通过" : "校验未通过", data.valid ? "badge-safe" : "badge-error"));
    if (data.new_run_code) row.appendChild(makeBadge("new_run_code: " + String(data.new_run_code)));
    if (data.outbox_enqueued != null) row.appendChild(makeBadge("outbox: " + String(data.outbox_enqueued)));
    host.appendChild(row);
    var changes = Array.isArray(data.changed_variables) ? data.changed_variables : [];
    if (changes.length) {
      var p = document.createElement("p");
      p.className = "hint";
      p.textContent = "谱系变更变量 (changed_variables)：" + changes.join("；");
      host.appendChild(p);
    }
    renderValidationIssues(host, data.issues);
  }

  function runCloneRequest(dryRun) {
    if (cloneBusy) return;
    if (!dryRun && !cloneDryRunPassed) return;
    var code = normalizeProjectCode(document.getElementById("expProjectCode").value);
    if (!code) {
      showNodeMsg("expCloneError", "请先输入课题代号（如 pa66_fr_demo）。");
      return;
    }
    var payload = collectClonePayload(dryRun);
    if (!payload.parent_run_code) {
      showNodeMsg("expCloneError", "请先选择父批次 (parent_run_code)。");
      return;
    }
    if (!payload.new_run_code) {
      showNodeMsg("expCloneError", "请填写新批次编号 (new_run_code)。");
      return;
    }
    cloneBusy = true;
    document.getElementById("expCloneDryRunBtn").disabled = true;
    document.getElementById("expCloneSubmitBtn").disabled = true;
    showNodeMsg("expCloneError", "");
    showNodeMsg("expCloneStatusMsg", dryRun ? "正在预检谱系与配方守恒…" : "正在提交新批次…");
    var url = "/api/v1/projects/" + encodeURIComponent(code) + "/runs/clone";
    fetch(url, {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json", Accept: "application/json" }),
      body: JSON.stringify(payload)
    })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok || !result.data || typeof result.data !== "object") {
          if (dryRun) invalidateCloneDryRun();
          showNodeMsg("expCloneStatusMsg", "");
          showNodeMsg("expCloneError", describeError(result.data, result.status));
          return;
        }
        renderCloneResult(result.data);
        if (dryRun) {
          cloneDryRunPassed = Boolean(result.data.valid);
          showNodeMsg(
            "expCloneStatusMsg",
            cloneDryRunPassed
              ? "预检通过，可点击“确认提交新批次”。"
              : "预检未通过，请修正下方校验问题后重试。"
          );
        } else if (result.data.valid) {
          cloneDryRunPassed = false;
          showNodeMsg("expCloneStatusMsg", "新批次已提交：" + String(result.data.new_run_code || ""));
          document.getElementById("expCloneNewCode").value = "";
          loadProjectSnapshot();
        } else {
          showNodeMsg("expCloneStatusMsg", "提交未完成，请检查校验问题。");
        }
      })
      .catch(function () {
        if (dryRun) invalidateCloneDryRun();
        showNodeMsg("expCloneStatusMsg", "");
        showNodeMsg("expCloneError", "无法连接克隆微调接口。");
      })
      .then(function () {
        cloneBusy = false;
        document.getElementById("expCloneDryRunBtn").disabled = false;
        document.getElementById("expCloneSubmitBtn").disabled = !cloneDryRunPassed;
      });
  }

  function renderReportDraftPreview(data) {
    var preview = document.getElementById("expReportDraftPreview");
    var badges = document.getElementById("expReportDraftBadges");
    var issuesHost = document.getElementById("expReportDraftIssues");
    clearNode(badges);
    clearNode(issuesHost);
    showNodeMsg("expReportActionStatus", "");
    if (!data || typeof data !== "object") {
      reportDraftReviewId = null;
      reportDraftProjectCode = "";
      reportDraftScopeTag = "";
      var draftJsonEl = document.getElementById("expReportDraftJson");
      if (draftJsonEl) draftJsonEl.value = "";
      var confirmNoteEl = document.getElementById("expReportConfirmNote");
      if (confirmNoteEl) confirmNoteEl.value = "";
      showNodeMsg("expReportStatus", "");
      showNodeMsg("expReportError", "");
      issuesHost.hidden = true;
      preview.hidden = true;
      var confirmBtn = document.getElementById("expReportConfirmBtn");
      if (confirmBtn) confirmBtn.disabled = true;
      var dismissBtn = document.getElementById("expReportDismissBtn");
      if (dismissBtn) dismissBtn.disabled = true;
      return;
    }
    reportDraftReviewId = data.review_id != null ? data.review_id : null;
    reportDraftProjectCode = normalizeProjectCode(data.project_code || "");
    reportDraftScopeTag = data.scope_tag || (reportDraftProjectCode ? ("project:" + reportDraftProjectCode) : "");
    preview.hidden = false;
    badges.appendChild(makeBadge("review_id: " + String(reportDraftReviewId != null ? reportDraftReviewId : "—")));
    badges.appendChild(makeBadge("待人工确认 pending_review", "badge-error"));
    if (data.extractor_mode) badges.appendChild(makeBadge("extractor_mode: " + String(data.extractor_mode)));
    if (typeof data.valid === "boolean") {
      badges.appendChild(makeBadge(data.valid ? "草稿预检通过" : "草稿待补全", data.valid ? "badge-safe" : "badge-error"));
    }
    var issues = Array.isArray(data.issues) ? data.issues : [];
    issuesHost.hidden = issues.length === 0;
    for (var i = 0; i < issues.length; i += 1) {
      var iss = issues[i] || {};
      var chip = document.createElement("span");
      chip.className = (iss.severity === "error" || iss.severity === "blocker") ? "tag pill-blocker" : "tag pill-warning";
      chip.textContent = (iss.field ? String(iss.field) + ": " : "") + String(iss.message || iss);
      issuesHost.appendChild(chip);
    }
    var draftObj = data.draft != null ? data.draft : {};
    document.getElementById("expReportDraftJson").value = prettyJsonText(draftObj);
    document.getElementById("expReportConfirmBtn").disabled = reportDraftReviewId == null;
    document.getElementById("expReportDismissBtn").disabled = reportDraftReviewId == null;
  }

  function extractReportDraft() {
    if (reportDraftBusy) return;
    var code = normalizeProjectCode(document.getElementById("expProjectCode").value);
    if (!code) {
      showNodeMsg("expReportError", "请先输入课题代号（如 pa66_fr_demo）。");
      return;
    }
    var input = document.getElementById("expReportFileInput");
    var file = input && input.files && input.files.length > 0 ? input.files[0] : null;
    if (!file) {
      showNodeMsg("expReportError", "请先选择 .docx、.pdf、.txt 或 .md 周报文件。");
      return;
    }
    reportDraftBusy = true;
    document.getElementById("expReportExtractBtn").disabled = true;
    showNodeMsg("expReportError", "");
    showNodeMsg("expReportStatus", "正在抽取候选实验草稿并写入待审队列…");
    var formData = new FormData();
    formData.append("file", file);
    formData.append("use_llm", document.getElementById("expReportUseLlm").checked ? "true" : "false");
    formData.append("allow_v1_write", "false");
    var url = "/api/v1/projects/" + encodeURIComponent(code) + "/report-drafts/extract";
    fetch(url, {
      method: "POST",
      headers: buildAuthHeaders({ Accept: "application/json" }),
      body: formData
    })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok || !result.data || typeof result.data !== "object") {
          showNodeMsg("expReportStatus", "");
          showNodeMsg("expReportError", describeError(result.data, result.status));
          return;
        }
        renderReportDraftPreview(result.data);
        showNodeMsg("expReportStatus", "已抽取草稿进入待审队列（review_id=" + String(result.data.review_id) + "），请人工核对后确认入库。");
      })
      .catch(function () {
        showNodeMsg("expReportStatus", "");
        showNodeMsg("expReportError", "无法连接周报草稿抽取接口。");
      })
      .then(function () {
        reportDraftBusy = false;
        document.getElementById("expReportExtractBtn").disabled = false;
      });
  }

  function confirmReportDraft() {
    if (reportDraftBusy || reportDraftReviewId == null) return;
    var code = reportDraftProjectCode;
    if (!code) {
      showNodeMsg("expReportError", "草稿缺少关联课题代号，请重新抽取草稿。");
      return;
    }
    var rawJson = document.getElementById("expReportDraftJson").value;
    var parsedDraft = null;
    try {
      parsedDraft = JSON.parse(rawJson);
    } catch (err) {
      showNodeMsg("expReportError", "草稿 JSON 格式无效，请修正后再确认入库。");
      return;
    }
    if (!parsedDraft || typeof parsedDraft !== "object" || Array.isArray(parsedDraft)) {
      showNodeMsg("expReportError", "草稿 JSON 必须是合法的对象（不能为 null 或数组）。");
      return;
    }
    reportDraftBusy = true;
    document.getElementById("expReportConfirmBtn").disabled = true;
    document.getElementById("expReportDismissBtn").disabled = true;
    showNodeMsg("expReportError", "");
    showNodeMsg("expReportActionStatus", "");
    showNodeMsg("expReportStatus", "正在人工确认并正式入库…");
    var payload = {
      draft: parsedDraft,
      reviewer_note: document.getElementById("expReportConfirmNote").value.trim(),
      enqueue_outbox: true,
      sync: false,
      allow_v1_write: false
    };
    var url = "/api/v1/projects/" + encodeURIComponent(code)
      + "/report-drafts/" + encodeURIComponent(String(reportDraftReviewId)) + "/confirm";
    fetch(url, {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json", Accept: "application/json" }),
      body: JSON.stringify(payload)
    })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok) {
          showNodeMsg("expReportStatus", "");
          if (result.status === 422 && result.data && Array.isArray(result.data.issues)) {
            var issuesHost = document.getElementById("expReportDraftIssues");
            clearNode(issuesHost);
            issuesHost.hidden = false;
            for (var i = 0; i < result.data.issues.length; i += 1) {
              var iss = result.data.issues[i] || {};
              var chip = document.createElement("span");
              var sev = String(iss.severity || "warning").toLowerCase();
              chip.className = (sev === "error" || sev === "blocker") ? "tag pill-blocker" : "tag pill-warning";
              chip.textContent = (iss.field ? String(iss.field) + ": " : "") + String(iss.message || iss);
              issuesHost.appendChild(chip);
            }
          }
          if (result.status === 409) {
            var errCode = result.data && result.data.error ? result.data.error.code : (result.data && result.data.code);
            if (errCode === "REVIEW_ALREADY_CLOSED") {
              reportDraftReviewId = null;
              reportDraftProjectCode = "";
              reportDraftScopeTag = "";
            }
          }
          showNodeMsg("expReportError", describeError(result.data, result.status));
          return;
        }
        showNodeMsg("expReportStatus", "");
        showNodeMsg("expReportActionStatus", "已人工确认并正式入库：" + String((result.data && result.data.new_run_code) || ""));
        reportDraftReviewId = null;
        reportDraftProjectCode = "";
        reportDraftScopeTag = "";
        if (normalizeProjectCode(document.getElementById("expProjectCode").value) === code) {
          loadProjectSnapshot();
        }
      })
      .catch(function () {
        showNodeMsg("expReportStatus", "");
        showNodeMsg("expReportError", "无法连接草稿确认入库接口。");
      })
      .then(function () {
        reportDraftBusy = false;
        document.getElementById("expReportConfirmBtn").disabled = reportDraftReviewId == null;
        document.getElementById("expReportDismissBtn").disabled = reportDraftReviewId == null;
      });
  }

  function dismissReportDraft() {
    if (reportDraftBusy || reportDraftReviewId == null) return;
    var code = reportDraftProjectCode;
    var scope = reportDraftScopeTag || (code ? ("project:" + code) : "");
    if (!scope) {
      showNodeMsg("expReportError", "草稿缺少作用域信息，请重新抽取草稿。");
      return;
    }
    reportDraftBusy = true;
    document.getElementById("expReportConfirmBtn").disabled = true;
    document.getElementById("expReportDismissBtn").disabled = true;
    showNodeMsg("expReportError", "");
    showNodeMsg("expReportActionStatus", "");
    showNodeMsg("expReportStatus", "正在驳回候选草稿…");
    var url = "/api/v1/review/" + encodeURIComponent(String(reportDraftReviewId)) + "/decision";
    fetch(url, {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json", Accept: "application/json" }),
      body: JSON.stringify({
        action: "dismiss",
        caller_scope_filter: scope,
        reviewer_note: document.getElementById("expReportConfirmNote").value.trim() || "dismissed from report draft panel"
      })
    })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok) {
          showNodeMsg("expReportStatus", "");
          showNodeMsg("expReportError", describeError(result.data, result.status));
          return;
        }
        showNodeMsg("expReportStatus", "");
        showNodeMsg("expReportActionStatus", "已驳回候选草稿（review_id=" + String(reportDraftReviewId) + "）。");
        reportDraftReviewId = null;
        reportDraftProjectCode = "";
        reportDraftScopeTag = "";
      })
      .catch(function () {
        showNodeMsg("expReportStatus", "");
        showNodeMsg("expReportError", "无法连接审核驳回接口。");
      })
      .then(function () {
        reportDraftBusy = false;
        document.getElementById("expReportConfirmBtn").disabled = reportDraftReviewId == null;
        document.getElementById("expReportDismissBtn").disabled = reportDraftReviewId == null;
      });
  }

  function resetProjectWorkbenchSubpanels() {
    var doeMethod = document.getElementById("expDoeMethod");
    if (doeMethod) doeMethod.textContent = "—";
    var doeConf = document.getElementById("expDoeConfidence");
    if (doeConf) doeConf.textContent = "—";
    showNodeMsg("expDoeStatus", "");
    showNodeMsg("expDoeError", "");
    showNodeMsg("expDoeRationale", "");
    clearNode(document.getElementById("expDoeFactorsBody"));
    clearNode(document.getElementById("expDoeCandidatesBody"));

    loadedSnapshotRuns = [];
    syncCloneParentOptions([]);
    var newCodeInput = document.getElementById("expCloneNewCode");
    if (newCodeInput) newCodeInput.value = "";
    var hypInput = document.getElementById("expCloneHypothesis");
    if (hypInput) hypInput.value = "";
    clearNode(document.getElementById("expCloneFormBody"));
    clearNode(document.getElementById("expCloneProcBody"));
    updateCloneWtSum();
    cloneDryRunPassed = false;
    var submitBtn = document.getElementById("expCloneSubmitBtn");
    if (submitBtn) submitBtn.disabled = true;
    var cloneResult = document.getElementById("expCloneResult");
    if (cloneResult) {
      clearNode(cloneResult);
      cloneResult.hidden = true;
    }
    showNodeMsg("expCloneStatusMsg", "");
    showNodeMsg("expCloneError", "");

    renderReportDraftPreview(null);
    var reportFileInput = document.getElementById("expReportFileInput");
    if (reportFileInput) reportFileInput.value = "";
  }

  var expSnapshotSeq = 0;

  function loadProjectSnapshot() {
    var code = normalizeProjectCode(document.getElementById("expProjectCode").value);
    if (!code) {
      showExpError("请先输入课题代号（如 pa66_fr_demo）。");
      return;
    }
    var seq = expSnapshotSeq + 1;
    expSnapshotSeq = seq;
    if (code !== loadedProjectCode) {
      abortActiveExpStream();
      document.getElementById("expResultCard").hidden = true;
      showNodeMsg("expAdviseStatus", "");
      showExpAdviseError("");
      resetProjectWorkbenchSubpanels();
    }
    showExpError("");
    showExpStatus("正在加载课题看板…");
    var btn = document.getElementById("expLoadBtn");
    btn.disabled = true;
    var scope = "project:" + code;
    var url = "/api/v1/projects/" + encodeURIComponent(code)
      + "/snapshot?caller_scope_filter=" + encodeURIComponent(scope);
    fetch(url, { headers: buildAuthHeaders({ Accept: "application/json" }) })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (seq !== expSnapshotSeq) return;
        if (!result.ok || !result.data || typeof result.data !== "object") {
          document.getElementById("expSummaryCard").hidden = true;
          document.getElementById("expResultCard").hidden = true;
          loadedProjectCode = "";
          showExpStatus("");
          showExpError(describeError(result.data, result.status));
          return;
        }
        loadedProjectCode = normalizeProjectCode(result.data.project_code || code);
        var expSelect = document.getElementById("expProjectSelect");
        if (expSelect) {
          for (var optIdx = 0; optIdx < expSelect.options.length; optIdx += 1) {
            var optVal = expSelect.options[optIdx].value;
            if (optVal && normalizeProjectCode(optVal) === loadedProjectCode) {
              expSelect.value = optVal;
              break;
            }
          }
        }
        showExpStatus("已加载课题：" + (result.data.project_code || code));
        renderProjectSnapshot(result.data);
        var doeSection = document.getElementById("expDoeSection");
        if (doeSection) doeSection.hidden = false;
        syncCloneParentOptions(result.data.runs);
      })
      .catch(function () {
        if (seq !== expSnapshotSeq) return;
        document.getElementById("expSummaryCard").hidden = true;
        document.getElementById("expResultCard").hidden = true;
        loadedProjectCode = "";
        showExpStatus("");
        showExpError("无法连接课题看板接口。");
      })
      .then(function () {
        if (seq === expSnapshotSeq && !expBusy) btn.disabled = false;
      });
  }

  var expBusy = false;
  function stopExpTimer() {
    if (expTimerId !== null) {
      window.clearInterval(expTimerId);
      expTimerId = null;
    }
  }

  function setExpBusy(isBusy, startedMs) {
    document.getElementById("expLoadBtn").disabled = isBusy;
    document.getElementById("expAdviseBtn").disabled = isBusy;
    document.getElementById("expAdviseCancel").hidden = !isBusy;
    document.getElementById("expQueryInput").disabled = isBusy;
    document.getElementById("expAdviseSpinner").hidden = !isBusy;
    var projectSelect = document.getElementById("expProjectSelect");
    if (projectSelect) projectSelect.disabled = isBusy;
    var projectCodeInput = document.getElementById("expProjectCode");
    if (projectCodeInput) projectCodeInput.disabled = isBusy;
    var label = document.getElementById("expAdviseLabel");
    stopExpTimer();
    if (isBusy) {
      var origin = startedMs != null ? startedMs : ((window.performance && performance.now) ? performance.now() : Date.now());
      var update = function () {
        var now = (window.performance && performance.now) ? performance.now() : Date.now();
        var sec = Math.max(0, (now - origin) / 1000).toFixed(1);
        label.textContent = "处理中 " + sec + "s...";
      };
      update();
      expTimerId = window.setInterval(update, 100);
    } else {
      label.textContent = "生成下轮实验方案";
    }
  }

  function setExpVerifyBadge(visible, text) {
    var badge = document.getElementById("expVerifyBadge");
    if (!badge) return;
    if (visible && text) {
      badge.hidden = false;
      badge.className = "verify-badge verify-pending";
      badge.textContent = String(text);
    } else {
      badge.hidden = true;
      badge.className = "verify-badge verify-pending";
      badge.textContent = "";
    }
  }

  function cancelExpStreamRaf() {
    if (expStreamRaf !== null) {
      if (typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(expStreamRaf);
      } else {
        window.clearTimeout(expStreamRaf);
      }
      expStreamRaf = null;
    }
  }

  function clearExpStreamState() {
    cancelExpStreamRaf();
    expStreamText = "";
    expStreamActive = false;
    expStreamFileNames = Object.create(null);
    setExpVerifyBadge(false, "");
  }

  function abortActiveExpStream() {
    expStreamSeq += 1;
    if (expAbortController) {
      try { expAbortController.abort(); } catch (err) { /* ignore */ }
      expAbortController = null;
    }
    clearExpStreamState();
    expBusy = false;
    setExpBusy(false);
  }

  function flushExpStreamRender(seq) {
    expStreamRaf = null;
    if (seq !== expStreamSeq || !expStreamActive || !expStreamText) return;
    var bodyEl = document.getElementById("expProposalBody");
    if (!bodyEl) return;
    renderProse(bodyEl, expStreamText, expStreamFileNames, "public");
  }

  function runSyncExpAdviseFallback(code, body, seq, signal) {
    if (seq !== expStreamSeq || (signal && signal.aborted)) return Promise.resolve();
    var syncUrl = "/api/v1/projects/" + encodeURIComponent(code) + "/advise";
    var fetchOpts = {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json", Accept: "application/json" }),
      body: JSON.stringify(body)
    };
    if (signal) fetchOpts.signal = signal;
    return fetch(syncUrl, fetchOpts)
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (seq !== expStreamSeq || (signal && signal.aborted)) return;
        showNodeMsg("expAdviseStatus", "");
        clearExpStreamState();
        if (!result.ok || !result.data || typeof result.data !== "object") {
          document.getElementById("expResultCard").hidden = true;
          showExpAdviseError(describeError(result.data, result.status));
          return;
        }
        loadedProjectCode = normalizeProjectCode((result.data.snapshot && result.data.snapshot.project_code) || code);
        renderExpAdviseResult(result.data);
      });
  }

  function readExpAdviseStream(response, code, seq, signal, includeLit) {
    var reader = response.body.getReader();
    var decoder = typeof TextDecoder === "function" ? new TextDecoder("utf-8") : null;
    var buffer = "";
    var finished = false;
    function isStale() {
      return seq !== expStreamSeq || (signal && signal.aborted);
    }
    function consume(ev) {
      if (isStale()) return;
      if (ev.event === "snapshot" && ev.data && typeof ev.data === "object") {
        if (ev.data.snapshot) {
          loadedProjectCode = normalizeProjectCode(ev.data.snapshot.project_code || code);
          renderProjectSnapshot(ev.data.snapshot);
        }
        if (ev.data.doe_recommendation && typeof ev.data.doe_recommendation === "object") {
          renderDoeRecommendation(ev.data.doe_recommendation);
        }
        showNodeMsg("expAdviseStatus", "已先出课题看板与确定性 DoE，正在检索文献并生成方案…");
      } else if (ev.event === "literature" && ev.data && typeof ev.data === "object") {
        var refs = Array.isArray(ev.data.literature_refs) ? ev.data.literature_refs : [];
        for (var i = 0; i < refs.length; i += 1) {
          var ref = refs[i] || {};
          if (ref.doc_id && ref.file_name) expStreamFileNames[String(ref.doc_id)] = String(ref.file_name);
        }
        if (!includeLit) {
          showNodeMsg("expAdviseStatus", "已完成内部实验分析，正在流式生成实验方案…");
        } else {
          showNodeMsg("expAdviseStatus", "已召回 " + String(refs.length) + " 篇外部公开文献，正在流式生成实验方案…");
        }
      } else if (ev.event === "token" && ev.data && typeof ev.data === "object") {
        var delta = ev.data.delta;
        if (delta != null && delta !== "") {
          if (!expStreamActive) {
            expStreamActive = true;
            setExpVerifyBadge(true, "方案生成中 · 待确定性护栏校验");
          }
          expStreamText += String(delta);
          document.getElementById("expResultCard").hidden = false;
          if (expStreamRaf === null) {
            if (typeof window.requestAnimationFrame === "function") {
              expStreamRaf = window.requestAnimationFrame(function () { flushExpStreamRender(seq); });
            } else {
              flushExpStreamRender(seq);
            }
          }
        }
      } else if (ev.event === "done") {
        finished = true;
        clearExpStreamState();
        showNodeMsg("expAdviseStatus", "");
        if (ev.data && typeof ev.data === "object" && !Array.isArray(ev.data)) {
          loadedProjectCode = normalizeProjectCode((ev.data.snapshot && ev.data.snapshot.project_code) || code);
          renderExpAdviseResult(ev.data);
        } else {
          document.getElementById("expResultCard").hidden = true;
          showExpAdviseError("流式响应解析失败。");
        }
      } else if (ev.event === "error") {
        finished = true;
        clearExpStreamState();
        showNodeMsg("expAdviseStatus", "");
        document.getElementById("expResultCard").hidden = true;
        var msg = (ev.data && typeof ev.data.message === "string" && ev.data.message)
          ? ev.data.message
          : "流式实验方案生成失败。";
        showExpAdviseError(msg);
      }
    }
    function pump() {
      if (isStale()) return drainAndCancelReader(reader).then(function () { return true; });
      return reader.read().then(function (step) {
        if (isStale()) return drainAndCancelReader(reader).then(function () { return true; });
        if (step.done) {
          if (decoder) buffer += decoder.decode();
          var tail = parseSseFrames(buffer, true);
          for (var t = 0; t < tail.events.length; t += 1) {
            if (isStale()) return true;
            consume(tail.events[t]);
            if (finished) break;
          }
          return finished;
        }
        if (decoder) buffer += decoder.decode(step.value, { stream: true });
        else buffer += String(step.value || "");
        var parsed = parseSseFrames(buffer, false);
        buffer = parsed.rest;
        for (var i = 0; i < parsed.events.length; i += 1) {
          if (isStale()) return drainAndCancelReader(reader).then(function () { return true; });
          consume(parsed.events[i]);
          if (finished) break;
        }
        if (finished) {
          return drainAndCancelReader(reader).then(function () { return true; });
        }
        return pump();
      });
    }
    return pump();
  }

  function runExpAdvise() {
    if (expBusy) return;
    var code = normalizeProjectCode(document.getElementById("expProjectCode").value);
    var query = document.getElementById("expQueryInput").value.trim();
    if (!code) {
      showExpAdviseError("请先输入课题代号（如 pa66_fr_demo）。");
      return;
    }
    if (!query) {
      showExpAdviseError("请输入下一轮实验优化目标或问题。");
      return;
    }
    var seq = ++expStreamSeq;
    var streamStarted = false;
    var includeLit = Boolean(document.getElementById("expIncludeLit").checked);
    showExpAdviseError("");
    clearExpStreamState();
    clearNode(document.getElementById("expProposalBody"));
    clearNode(document.getElementById("expWarnings"));
    document.getElementById("expWarnings").hidden = true;
    clearNode(document.getElementById("expLitList"));
    document.getElementById("expLitSection").hidden = true;
    var abstainBadge = document.getElementById("expAbstainBadge");
    if (abstainBadge) {
      abstainBadge.hidden = true;
      abstainBadge.textContent = "";
    }
    document.getElementById("expResultCard").hidden = true;
    showNodeMsg("expAdviseStatus", "正在分析课题看板与确定性 DoE…");
    var started = (window.performance && performance.now) ? performance.now() : Date.now();
    expBusy = true;
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    expAbortController = ctrl;
    var signal = ctrl ? ctrl.signal : null;
    setExpBusy(true, started);
    var streamUrl = "/api/v1/projects/" + encodeURIComponent(code) + "/advise/stream";
    var body = {
      query: query,
      caller_scope_filter: "project:" + code,
      include_literature: includeLit,
      top_k: 5
    };
    var streamOpts = {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json", Accept: "text/event-stream" }),
      body: JSON.stringify(body)
    };
    if (signal) streamOpts.signal = signal;
    var terminalHttpError = false;
    fetch(streamUrl, streamOpts)
      .then(function (response) {
        if (seq !== expStreamSeq || (signal && signal.aborted)) return;
        if (response.status === 405 || response.status === 501) {
          return runSyncExpAdviseFallback(code, body, seq, signal);
        }
        if (!response.ok) {
          terminalHttpError = true;
          return response.text().then(function (raw) {
            if (seq !== expStreamSeq || (signal && signal.aborted)) return;
            var data = null;
            try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
            clearExpStreamState();
            showNodeMsg("expAdviseStatus", "");
            document.getElementById("expResultCard").hidden = true;
            showExpAdviseError(describeError(data, response.status));
          });
        }
        var contentType = (response.headers && response.headers.get("content-type")) || "";
        if (
          contentType.toLowerCase().indexOf("text/event-stream") === -1
          || !response.body
          || typeof response.body.getReader !== "function"
        ) {
          return runSyncExpAdviseFallback(code, body, seq, signal);
        }
        streamStarted = true;
        return readExpAdviseStream(response, code, seq, signal, includeLit).then(function (finished) {
          if (seq !== expStreamSeq) return;
          if (signal && signal.aborted) {
            clearExpStreamState();
            showNodeMsg("expAdviseStatus", "");
            document.getElementById("expResultCard").hidden = true;
            showExpAdviseError("已取消本次方案生成。");
            return;
          }
          if (!finished) {
            clearExpStreamState();
            showNodeMsg("expAdviseStatus", "");
            document.getElementById("expResultCard").hidden = true;
            showExpAdviseError("流式连接中断，未收到完成事件，请重试。");
          }
        });
      })
      .catch(function (err) {
        if (seq !== expStreamSeq) return;
        clearExpStreamState();
        if (err && err.name === "AbortError") {
          showNodeMsg("expAdviseStatus", "");
          document.getElementById("expResultCard").hidden = true;
          showExpAdviseError("已取消本次方案生成。");
          return;
        }
        if (streamStarted) {
          showNodeMsg("expAdviseStatus", "");
          document.getElementById("expResultCard").hidden = true;
          showExpAdviseError("流式连接中断，未收到完成事件，请重试。");
          return;
        }
        if (terminalHttpError) {
          showNodeMsg("expAdviseStatus", "");
          document.getElementById("expResultCard").hidden = true;
          showExpAdviseError("无法连接 Mode D 建议接口。");
          return;
        }
        return runSyncExpAdviseFallback(code, body, seq, signal).catch(function (fallbackErr) {
          if (seq !== expStreamSeq) return;
          clearExpStreamState();
          showNodeMsg("expAdviseStatus", "");
          if (fallbackErr && fallbackErr.name === "AbortError") {
            showExpAdviseError("已取消本次方案生成。");
            return;
          }
          document.getElementById("expResultCard").hidden = true;
          showExpAdviseError("无法连接 Mode D 建议接口。");
        });
      })
      .then(function () {
        if (seq !== expStreamSeq) return;
        clearExpStreamState();
        expAbortController = null;
        expBusy = false;
        setExpBusy(false);
      });
  }

  function formatFileSize(bytes) {
    var num = Number(bytes || 0);
    if (!Number.isFinite(num) || num < 0) return "0 B";
    if (num < 1024) return String(Math.round(num)) + " B";
    if (num < 1024 * 1024) return (num / 1024).toFixed(1) + " KB";
    return (num / (1024 * 1024)).toFixed(2) + " MB";
  }

  function showExpImportStatus(message) {
    var node = document.getElementById("expImportStatus");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function showExpImportError(message) {
    var node = document.getElementById("expImportError");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function updateImportButtons() {
    var hasFile = selectedImportFile !== null;
    document.getElementById("expDryRunBtn").disabled = importBusy || !hasFile;
    document.getElementById("expConfirmImportBtn").disabled = importBusy || !hasFile || !dryRunPassed;
    document.getElementById("expDownloadSampleBtn").disabled = importBusy;
    document.getElementById("expDownloadBlankBtn").disabled = importBusy;
  }

  function setSelectedImportFile(file) {
    var meta = document.getElementById("expFileMeta");
    var resultNode = document.getElementById("expImportResult");
    dryRunPassed = false;
    showExpImportError("");
    showExpImportStatus("");
    clearNode(resultNode);
    resultNode.hidden = true;
    if (!file) {
      selectedImportFile = null;
      meta.textContent = "未选择文件";
      updateImportButtons();
      return;
    }
    var lower = String(file.name || "").toLowerCase();
    if (!/\.(xlsx|json)$/.test(lower)) {
      selectedImportFile = null;
      meta.textContent = "未选择文件";
      showExpImportError("仅支持 .xlsx 或 .json 文件。");
      updateImportButtons();
      return;
    }
    selectedImportFile = file;
    meta.textContent = String(file.name) + " · " + formatFileSize(file.size) + "（请先执行预检校验）";
    updateImportButtons();
  }

  function refreshAuthorizedProjects(preferredCode) {
    var select = document.getElementById("expProjectSelect");
    var hint = document.getElementById("expProjectListHint");
    var btn = document.getElementById("expRefreshProjectsBtn");
    btn.disabled = true;
    hint.textContent = "正在加载课题列表…";
    return fetch("/api/v1/projects?discover=true", {
      headers: buildAuthHeaders({ Accept: "application/json" })
    })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        projectsLoaded = true;
        clearNode(select);
        var placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "— 选择已授权课题 —";
        select.appendChild(placeholder);
        if (!result.ok || !result.data || typeof result.data !== "object") {
          hint.textContent = describeError(result.data, result.status);
          return;
        }
        var projects = Array.isArray(result.data.projects) ? result.data.projects : [];
        if (!projects.length) {
          hint.textContent = "暂无已导入课题，可下方下载模板并上传 .xlsx 导入";
          return;
        }
        var targetCode = preferredCode ? normalizeProjectCode(preferredCode) : normalizeProjectCode(document.getElementById("expProjectCode").value);
        for (var i = 0; i < projects.length; i += 1) {
          var proj = projects[i] || {};
          var code = String(proj.project_code || "");
          if (!code) continue;
          var opt = document.createElement("option");
          opt.value = code;
          var labelParts = [code];
          if (proj.title) labelParts.push(String(proj.title));
          if (proj.run_count != null) labelParts.push(String(proj.run_count) + " runs");
          opt.textContent = labelParts.join(" · ");
          if (targetCode && normalizeProjectCode(code) === targetCode) opt.selected = true;
          select.appendChild(opt);
        }
        hint.textContent = "共 " + String(projects.length) + " 个已授权课题";
      })
      .catch(function () {
        projectsLoaded = true;
        hint.textContent = "无法获取课题列表。";
      })
      .then(function () {
        btn.disabled = false;
      });
  }

  function downloadFilenameFromHeader(disposition, fallbackName) {
    if (!disposition) return fallbackName;
    var match = /filename\*=UTF-8''([^;\r\n]+)/i.exec(disposition);
    if (match && match[1]) {
      try { return decodeURIComponent(match[1]).replace(/[/\\]/g, "_"); } catch (err) { /* ignore */ }
    }
    var plain = /filename="([^"]+)"/i.exec(disposition) || /filename=([^;\r\n]+)/i.exec(disposition);
    if (plain && plain[1]) return String(plain[1]).trim().replace(/[/\\]/g, "_");
    return fallbackName;
  }

  function downloadProjectTemplate(sample) {
    var fallbackName = sample ? "polymer_experiment_sample.xlsx" : "polymer_experiment_template.xlsx";
    var url = "/api/v1/projects/template.xlsx?sample=" + (sample ? "true" : "false");
    showExpImportError("");
    showExpImportStatus("正在下载模板…");
    fetch(url, {
      headers: buildAuthHeaders({
        Accept: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, application/json"
      })
    })
      .then(function (response) {
        if (!response.ok) {
          return response.text().then(function (raw) {
            var data = null;
            try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
            throw new Error(describeError(data, response.status));
          });
        }
        var fname = downloadFilenameFromHeader(
          response.headers && response.headers.get("content-disposition"),
          fallbackName
        );
        return response.blob().then(function (blob) {
          return { blob: blob, fileName: fname };
        });
      })
      .then(function (payload) {
        var objUrl = window.URL.createObjectURL(payload.blob);
        var link = document.createElement("a");
        link.href = objUrl;
        link.download = payload.fileName;
        link.style.display = "none";
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        window.setTimeout(function () { window.URL.revokeObjectURL(objUrl); }, 1000);
        showExpImportStatus("已下载模板：" + payload.fileName);
      })
      .catch(function (err) {
        showExpImportStatus("");
        showExpImportError(err && err.message ? String(err.message) : "下载模板失败。");
      });
  }

  function makeBadge(text, extraClass) {
    var span = document.createElement("span");
    span.className = extraClass ? "badge " + extraClass : "badge";
    span.textContent = text;
    return span;
  }

  function renderImportResult(data) {
    var host = document.getElementById("expImportResult");
    clearNode(host);
    if (!data || typeof data !== "object") {
      host.hidden = true;
      return;
    }
    host.hidden = false;
    var summaryRow = document.createElement("div");
    summaryRow.className = "import-summary-row";
    summaryRow.appendChild(makeBadge(data.dry_run ? "Dry-Run 预检" : "正式入库", data.dry_run ? "" : "badge-safe"));
    summaryRow.appendChild(makeBadge(data.valid ? "校验通过" : "校验未通过", data.valid ? "badge-safe" : "badge-error"));
    if (data.project_code) summaryRow.appendChild(makeBadge("project_code: " + String(data.project_code)));
    if (data.scope_tag) summaryRow.appendChild(makeBadge("scope: " + String(data.scope_tag)));
    summaryRow.appendChild(makeBadge("runs: " + String(data.runs_imported != null ? data.runs_imported : 0)));
    summaryRow.appendChild(makeBadge("properties: " + String(data.properties_imported != null ? data.properties_imported : 0)));
    summaryRow.appendChild(makeBadge("outcomes: " + String(data.outcomes_imported != null ? data.outcomes_imported : 0)));
    summaryRow.appendChild(makeBadge("outbox: " + String(data.outbox_enqueued != null ? data.outbox_enqueued : 0)));
    host.appendChild(summaryRow);

    if (data.sync_summary) {
      var syncP = document.createElement("p");
      syncP.className = "hint";
      syncP.textContent = "索引同步结果：" + (
        typeof data.sync_summary === "string" ? data.sync_summary : JSON.stringify(data.sync_summary)
      );
      host.appendChild(syncP);
    }

    var warnings = Array.isArray(data.warnings) ? data.warnings : [];
    if (warnings.length) {
      var warnRow = document.createElement("div");
      warnRow.className = "tag-row";
      for (var w = 0; w < warnings.length; w += 1) {
        var wChip = document.createElement("span");
        wChip.className = "tag pill-warning";
        wChip.textContent = String(warnings[w]);
        warnRow.appendChild(wChip);
      }
      host.appendChild(warnRow);
    }

    var issues = Array.isArray(data.issues) ? data.issues : [];
    if (issues.length) {
      var heading = document.createElement("h3");
      heading.className = "section-gap";
      heading.textContent = "校验问题列表 (" + String(issues.length) + ")";
      host.appendChild(heading);

      var wrap = document.createElement("div");
      wrap.className = "table-wrap";
      var table = document.createElement("table");
      var thead = document.createElement("thead");
      var headTr = document.createElement("tr");
      var cols = ["severity", "sheet", "run_code", "field", "message"];
      for (var c = 0; c < cols.length; c += 1) {
        var th = document.createElement("th");
        th.scope = "col";
        th.textContent = cols[c];
        headTr.appendChild(th);
      }
      thead.appendChild(headTr);
      table.appendChild(thead);

      var tbody = document.createElement("tbody");
      for (var i = 0; i < issues.length; i += 1) {
        var issue = issues[i] || {};
        var tr = document.createElement("tr");
        var tdSev = document.createElement("td");
        var sevPill = document.createElement("span");
        var sevText = String(issue.severity || "info");
        sevPill.className = sevText === "error" || sevText === "blocker" ? "tag pill-blocker" : "tag pill-warning";
        sevPill.textContent = sevText;
        tdSev.appendChild(sevPill);
        tr.appendChild(tdSev);

        var values = [issue.sheet, issue.run_code, issue.field, issue.message];
        for (var v = 0; v < values.length; v += 1) {
          var td = document.createElement("td");
          td.textContent = values[v] == null || values[v] === "" ? "—" : String(values[v]);
          tr.appendChild(td);
        }
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      host.appendChild(wrap);
    }
  }

  function runProjectImport(dryRun) {
    if (importBusy || !selectedImportFile) return;
    if (!dryRun && !dryRunPassed) return;
    importBusy = true;
    updateImportButtons();
    showExpImportError("");
    showExpImportStatus(dryRun ? "正在执行预检校验 (Dry-Run)…" : "正在导入实验数据…");
    var formData = new FormData();
    formData.append("file", selectedImportFile);
    formData.append("dry_run", dryRun ? "true" : "false");
    formData.append("enqueue_outbox", "true");
    formData.append("sync", (!dryRun && document.getElementById("expSyncAfterImport").checked) ? "true" : "false");
    formData.append("allow_v1_write", "false");

    fetch("/api/v1/projects/import", {
      method: "POST",
      headers: buildAuthHeaders({ Accept: "application/json" }),
      body: formData
    })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok || !result.data || typeof result.data !== "object") {
          if (dryRun) dryRunPassed = false;
          showExpImportStatus("");
          showExpImportError(describeError(result.data, result.status));
          return;
        }
        renderImportResult(result.data);
        if (dryRun) {
          dryRunPassed = Boolean(result.data.valid);
          showExpImportStatus(
            dryRunPassed
              ? "预检通过，可点击“确认正式入库”提交写入。"
              : "预检存在阻断问题，请修正文件后重新上传预检。"
          );
        } else if (result.data.valid) {
          dryRunPassed = false;
          showExpImportStatus("已成功导入课题：" + String(result.data.project_code || ""));
          if (result.data.project_code) {
            var importedCode = String(result.data.project_code);
            document.getElementById("expProjectCode").value = importedCode;
            refreshAuthorizedProjects(importedCode);
            loadProjectSnapshot();
          }
        } else {
          showExpImportStatus("导入未完成，请检查下方校验问题。");
        }
      })
      .catch(function () {
        if (dryRun) dryRunPassed = false;
        showExpImportStatus("");
        showExpImportError("无法连接导入接口。");
      })
      .then(function () {
        importBusy = false;
        updateImportButtons();
      });
  }

  function reviewCurrentScope() {
    var value = document.getElementById("reviewScopeInput").value.trim();
    return value || "public";
  }

  function showReviewStatus(message) {
    var node = document.getElementById("reviewStatus");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function showReviewError(message) {
    var node = document.getElementById("reviewError");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function showReviewActionStatus(message) {
    var node = document.getElementById("reviewActionStatus");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function showReviewActionError(message) {
    var node = document.getElementById("reviewActionError");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
    } else {
      node.hidden = false;
      node.textContent = message;
    }
  }

  function hideReviewConflictBox() {
    pendingConflictIds = [];
    document.getElementById("reviewConflictBox").hidden = true;
    document.getElementById("reviewConflictMessage").textContent = "";
    document.getElementById("reviewSupersedeCheck").checked = false;
    clearNode(document.getElementById("reviewConflictList"));
  }

  function showReviewConflictBox(message, conflictIds) {
    pendingConflictIds = Array.isArray(conflictIds)
      ? conflictIds.filter(function (id) { return id != null && String(id).trim() !== ""; }).map(String)
      : [];
    document.getElementById("reviewConflictBox").hidden = false;
    document.getElementById("reviewConflictMessage").textContent = message || "该牌号与物性已存在受保护的专家值，直接通过可能造成冲突。";
    document.getElementById("reviewSupersedeCheck").checked = false;
    var list = document.getElementById("reviewConflictList");
    clearNode(list);
    if (pendingConflictIds.length) {
      for (var i = 0; i < pendingConflictIds.length; i += 1) {
        list.appendChild(makeBadge("prop_id: " + pendingConflictIds[i], "badge-error"));
      }
    } else {
      list.appendChild(makeBadge("未返回具体 prop_id", "badge-error"));
    }
  }

  function updateReviewActionButtons() {
    var item = selectedReviewItem;
    var isOpen = Boolean(item && item.status === "open");
    var hasProp = Boolean(item && item.prop_id != null && String(item.prop_id).trim() !== "");
    var dismissBtn = document.getElementById("reviewDismissBtn");
    document.getElementById("reviewApproveBtn").disabled = reviewBusy || !isOpen || !hasProp;
    document.getElementById("reviewEditApproveBtn").disabled = reviewBusy || !isOpen || !hasProp;
    document.getElementById("reviewRejectBtn").disabled = reviewBusy || !isOpen || !hasProp;
    dismissBtn.disabled = reviewBusy || !isOpen || hasProp;
    dismissBtn.title = hasProp ? "关联物性行请使用「驳回」或「通过」" : "";
  }

  function prettyJsonText(raw) {
    if (raw == null || raw === "") return "—";
    if (typeof raw === "object") {
      try { return JSON.stringify(raw, null, 2); } catch (err) { return String(raw); }
    }
    var text = String(raw);
    try { return JSON.stringify(JSON.parse(text), null, 2); } catch (err) { return text; }
  }

  function selectSelectValue(selectEl, value, fallback) {
    var candidate = value == null ? "" : String(value);
    for (var i = 0; i < selectEl.options.length; i += 1) {
      if (selectEl.options[i].value === candidate) {
        selectEl.value = candidate;
        return;
      }
    }
    selectEl.value = fallback;
  }

  function renderReviewActionMeta(item) {
    var metaHost = document.getElementById("reviewActionMeta");
    clearNode(metaHost);
    if (!item) return;
    var pairs = [
      ["review_id", item.review_id],
      ["prop_id", item.prop_id],
      ["doc_id", item.doc_id],
      ["file_name", item.file_name],
      ["canonical_grade", item.canonical_grade || item.grade_id],
      ["property_name_std", item.property_name_std],
      ["reason_code", item.reason_code],
      ["status", item.status],
      ["scope_tag", item.scope_tag],
      ["is_safe_deferral", item.is_safe_deferral ? "true" : "false"]
    ];
    for (var i = 0; i < pairs.length; i += 1) {
      var dt = document.createElement("dt");
      dt.textContent = pairs[i][0];
      var dd = document.createElement("dd");
      dd.textContent = pairs[i][1] == null || pairs[i][1] === "" ? "—" : String(pairs[i][1]);
      metaHost.appendChild(dt);
      metaHost.appendChild(dd);
    }
  }

  function openReviewItem(item) {
    if (reviewBusy) return;
    selectedReviewItem = item || null;
    hideReviewConflictBox();
    showReviewActionStatus("");
    showReviewActionError("");
    var card = document.getElementById("reviewActionCard");
    if (!selectedReviewItem) {
      card.hidden = true;
      updateReviewActionButtons();
      renderReviewTableRows();
      return;
    }
    card.hidden = false;
    renderReviewActionMeta(selectedReviewItem);
    document.getElementById("reviewPayloadPre").textContent = prettyJsonText(selectedReviewItem.payload_json);
    document.getElementById("reviewEditValue").value = selectedReviewItem.raw_value_str == null ? "" : String(selectedReviewItem.raw_value_str);
    document.getElementById("reviewEditUnit").value = selectedReviewItem.raw_unit == null ? "" : String(selectedReviewItem.raw_unit);
    selectSelectValue(document.getElementById("reviewEditRole"), selectedReviewItem.value_role, "unspecified");
    selectSelectValue(document.getElementById("reviewEditState"), selectedReviewItem.condition_state, "unspecified");
    document.getElementById("reviewNoteInput").value = selectedReviewItem.reviewer_note == null ? "" : String(selectedReviewItem.reviewer_note);
    updateReviewActionButtons();
    renderReviewTableRows();
  }

  function renderReviewTableRows() {
    var tbody = document.getElementById("reviewTableBody");
    clearNode(tbody);
    if (!reviewItems.length) {
      appendEmptyRow(tbody, 7, "当前筛选条件下暂无审核项。");
      return;
    }
    for (var i = 0; i < reviewItems.length; i += 1) {
      (function (item) {
        var tr = document.createElement("tr");
        var isSel = selectedReviewItem && selectedReviewItem.review_id === item.review_id;
        tr.className = isSel ? "review-row is-selected" : "review-row";

        var tdId = document.createElement("td");
        tdId.textContent = item.review_id == null ? "—" : String(item.review_id);
        tr.appendChild(tdId);

        var tdDoc = document.createElement("td");
        if (item.block_id) {
          var evBtn = citationButton(
            item.doc_id || "",
            item.block_id,
            null,
            item.prop_id || null,
            "",
            null,
            item.file_name || item.doc_id || "",
            item.scope_tag || reviewCurrentScope()
          );
          tdDoc.appendChild(evBtn);
        } else {
          tdDoc.textContent = item.file_name || item.doc_id || "—";
        }
        if (item.doc_id && item.file_name) {
          var sub = document.createElement("div");
          sub.className = "muted";
          sub.textContent = String(item.doc_id);
          tdDoc.appendChild(sub);
        }
        tr.appendChild(tdDoc);

        var tdGrade = document.createElement("td");
        tdGrade.textContent = item.canonical_grade || item.grade_id || "—";
        tr.appendChild(tdGrade);

        var tdProp = document.createElement("td");
        tdProp.textContent = item.property_name_std || "—";
        tr.appendChild(tdProp);

        var tdVal = document.createElement("td");
        var valMain = [item.raw_value_str, item.raw_unit].filter(function (v) { return v != null && String(v) !== ""; }).join(" ");
        var valMeta = [item.value_role, item.condition_state].filter(function (v) { return v != null && String(v) !== ""; }).join(" / ");
        var mainDiv = document.createElement("div");
        mainDiv.textContent = valMain || "—";
        tdVal.appendChild(mainDiv);
        if (valMeta) {
          var metaDiv = document.createElement("div");
          metaDiv.className = "muted";
          metaDiv.textContent = valMeta;
          tdVal.appendChild(metaDiv);
        }
        tr.appendChild(tdVal);

        var tdReason = document.createElement("td");
        var rSpan = document.createElement("span");
        rSpan.textContent = item.reason_code || "—";
        tdReason.appendChild(rSpan);
        if (item.is_safe_deferral) {
          var safeTag = makeBadge("safe", "badge-safe");
          safeTag.style.marginLeft = "0.35rem";
          tdReason.appendChild(safeTag);
        }
        tr.appendChild(tdReason);

        var tdOp = document.createElement("td");
        var opBtn = document.createElement("button");
        opBtn.type = "button";
        opBtn.className = "btn-subtle";
        opBtn.textContent = "操作";
        opBtn.addEventListener("click", function () { openReviewItem(item); });
        tdOp.appendChild(opBtn);
        tr.appendChild(tdOp);

        tbody.appendChild(tr);
      })(reviewItems[i] || {});
    }
  }

  function updateReviewPager() {
    document.getElementById("reviewTotalBadge").textContent = "共 " + String(reviewTotal) + " 条";
    var pageNo = reviewLimit > 0 ? Math.floor(reviewOffset / reviewLimit) + 1 : 1;
    var pageCount = reviewLimit > 0 ? Math.max(1, Math.ceil(reviewTotal / reviewLimit)) : 1;
    document.getElementById("reviewPageInfo").textContent = "第 " + String(pageNo) + " / " + String(pageCount) + " 页";
    document.getElementById("reviewPrevBtn").disabled = reviewBusy || reviewOffset <= 0;
    document.getElementById("reviewNextBtn").disabled = reviewBusy || (reviewOffset + reviewLimit >= reviewTotal);
  }

  function loadReviewQueue(offsetOverride) {
    if (offsetOverride != null) reviewOffset = Math.max(0, Number(offsetOverride) || 0);
    var seq = reviewQueueSeq + 1;
    reviewQueueSeq = seq;
    showReviewError("");
    showReviewStatus("正在加载审核队列…");
    var params = new URLSearchParams();
    params.set("status", document.getElementById("reviewStatusSelect").value || "open");
    params.set("caller_scope_filter", reviewCurrentScope());
    params.set("safe_deferral_only", document.getElementById("reviewSafeOnly").checked ? "true" : "false");
    params.set("limit", String(reviewLimit));
    params.set("offset", String(reviewOffset));
    var docFilter = document.getElementById("reviewDocIdInput").value.trim();
    var reasonFilter = document.getElementById("reviewReasonInput").value.trim();
    if (docFilter) params.set("doc_id", docFilter);
    if (reasonFilter) params.set("reason_code", reasonFilter);

    return fetch("/api/v1/review/queue?" + params.toString(), {
      headers: buildAuthHeaders({ Accept: "application/json" })
    })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (seq !== reviewQueueSeq) return;
        reviewLoaded = true;
        if (!result.ok || !result.data || typeof result.data !== "object") {
          reviewItems = [];
          reviewTotal = 0;
          renderReviewTableRows();
          updateReviewPager();
          showReviewStatus("");
          showReviewError(describeError(result.data, result.status));
          return;
        }
        reviewItems = Array.isArray(result.data.items) ? result.data.items : [];
        reviewTotal = Number(result.data.total != null ? result.data.total : reviewItems.length);
        if (result.data.offset != null) reviewOffset = Number(result.data.offset) || 0;
        renderReviewTableRows();
        updateReviewPager();
        showReviewStatus("已加载 " + String(reviewItems.length) + " 条记录");
      })
      .catch(function () {
        if (seq !== reviewQueueSeq) return;
        reviewLoaded = true;
        showReviewStatus("");
        showReviewError("无法连接人工审核队列接口。");
      });
  }

  function submitReviewDecision(action) {
    if (reviewBusy || !selectedReviewItem) return;
    var reviewId = selectedReviewItem.review_id;
    var scope = selectedReviewItem.scope_tag || reviewCurrentScope();
    var payload = {
      action: action,
      caller_scope_filter: scope,
      reviewer_note: document.getElementById("reviewNoteInput").value.trim()
    };
    if (action === "edit_approve") {
      var rawVal = document.getElementById("reviewEditValue").value.trim();
      var rawUnit = document.getElementById("reviewEditUnit").value.trim();
      payload.raw_value_str = rawVal ? rawVal : null;
      payload.raw_unit = rawUnit ? rawUnit : null;
      payload.value_role = document.getElementById("reviewEditRole").value;
      payload.condition_state = document.getElementById("reviewEditState").value;
    }
    if (
      (action === "approve" || action === "edit_approve")
      && document.getElementById("reviewSupersedeCheck").checked
      && pendingConflictIds.length
    ) {
      payload.supersede_existing = pendingConflictIds.slice();
    }

    reviewBusy = true;
    updateReviewActionButtons();
    updateReviewPager();
    showReviewActionStatus("");
    showReviewActionError("");

    fetch("/api/v1/review/" + encodeURIComponent(String(reviewId)) + "/decision", {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json", Accept: "application/json" }),
      body: JSON.stringify(payload)
    })
      .then(function (response) {
        return response.text().then(function (raw) {
          var data = null;
          try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (
          result.status === 409
          && result.data
          && typeof result.data === "object"
          && result.data.code === "EXPERT_CONFLICT_BLOCKED"
        ) {
          var conflicts = Array.isArray(result.data.conflicting_prop_ids) ? result.data.conflicting_prop_ids : [];
          var conflictMsg = result.data.message || result.data.detail || "检测到专家值冲突";
          showReviewConflictBox(String(conflictMsg), conflicts);
          showReviewActionError("提交被阻断（409）：请核对冲突专家值后再决定是否勾选覆盖。");
          return;
        }
        if (result.status === 409) {
          hideReviewConflictBox();
          showReviewActionError(describeError(result.data, result.status));
          loadReviewQueue();
          return;
        }
        if (!result.ok || !result.data || typeof result.data !== "object") {
          showReviewActionError(describeError(result.data, result.status));
          return;
        }
        hideReviewConflictBox();
        selectedReviewItem.status = (action === "dismiss") ? "dismissed" : "resolved";
        renderReviewActionMeta(selectedReviewItem);
        var outboxCount = Array.isArray(result.data.outbox_seq_ids) ? result.data.outbox_seq_ids.length : 0;
        var summaryParts = ["裁决已提交：" + String(result.data.action || action)];
        if (result.data.review_status) summaryParts.push("review_status=" + String(result.data.review_status));
        if (result.data.trust_level) summaryParts.push("trust_level=" + String(result.data.trust_level));
        if (outboxCount > 0) summaryParts.push("outbox=" + String(outboxCount));
        showReviewActionStatus(summaryParts.join(" · "));
        updateReviewActionButtons();
        if (reviewOffset > 0 && reviewItems.length <= 1) {
          reviewOffset = Math.max(0, reviewOffset - reviewLimit);
        }
        loadReviewQueue();
      })
      .catch(function () {
        showReviewActionError("无法连接审核裁决接口。");
      })
      .then(function () {
        reviewBusy = false;
        updateReviewActionButtons();
        updateReviewPager();
      });
  }

  document.getElementById("api-key-input").addEventListener("input", function () {
    apiKeyMemory = this.value || "";
    qaStreamSeq += 1;
    if (qaAbortController) {
      try { qaAbortController.abort(); } catch (err) { /* ignore */ }
      qaAbortController = null;
    }
    resetLiveStreamPreview();
    hideStageProgress();
    busy = false;
    setBusy(false);
    abortActiveExpStream();
    projectsLoaded = false;
    reviewLoaded = false;
    loadedProjectCode = "";
    expSnapshotSeq += 1;
    reviewQueueSeq += 1;
    var expSelect = document.getElementById("expProjectSelect");
    if (expSelect) {
      clearNode(expSelect);
      var opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "— 选择已授权课题 —";
      expSelect.appendChild(opt);
    }
    var expListHint = document.getElementById("expProjectListHint");
    if (expListHint) expListHint.textContent = "";
    var expSummaryCard = document.getElementById("expSummaryCard");
    if (expSummaryCard) expSummaryCard.hidden = true;
    var expResultCard = document.getElementById("expResultCard");
    if (expResultCard) expResultCard.hidden = true;
    showExpStatus("");
    showExpError("");
    showNodeMsg("expAdviseStatus", "");
    showExpAdviseError("");
    resetProjectWorkbenchSubpanels();
    reviewItems = [];
    reviewTotal = 0;
    reviewOffset = 0;
    selectedReviewItem = null;
    clearNode(document.getElementById("reviewTableBody"));
    document.getElementById("reviewActionCard").hidden = true;
    hideReviewConflictBox();
    showReviewStatus("");
    showReviewError("");
    showReviewActionStatus("");
    showReviewActionError("");
    updateReviewPager();
    updateReviewActionButtons();
    if (typeof refreshReady === "function") refreshReady(true);
  });
  document.getElementById("tab-qa").addEventListener("click", function () { switchTab("qa"); });
  document.getElementById("tab-exp").addEventListener("click", function () { switchTab("exp"); });
  document.getElementById("tab-review").addEventListener("click", function () { switchTab("review"); });
  document.getElementById("expRefreshProjectsBtn").addEventListener("click", function () { refreshAuthorizedProjects(); });
  document.getElementById("expProjectSelect").addEventListener("change", function () {
    var chosen = this.value || "";
    if (!chosen) return;
    if (normalizeProjectCode(chosen) !== loadedProjectCode) {
      abortActiveExpStream();
    }
    document.getElementById("expProjectCode").value = chosen;
    loadProjectSnapshot();
  });
  document.getElementById("expDownloadSampleBtn").addEventListener("click", function () { downloadProjectTemplate(true); });
  document.getElementById("expDownloadBlankBtn").addEventListener("click", function () { downloadProjectTemplate(false); });
  var expDropzone = document.getElementById("expDropzone");
  var expFileInput = document.getElementById("expFileInput");
  expFileInput.addEventListener("click", function (event) { event.stopPropagation(); });
  expDropzone.addEventListener("click", function (event) {
    if (event.target === expFileInput) return;
    expFileInput.value = "";
    expFileInput.click();
  });
  expDropzone.addEventListener("keydown", function (event) {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      expFileInput.value = "";
      expFileInput.click();
    }
  });
  expDropzone.addEventListener("dragover", function (event) {
    event.preventDefault();
    expDropzone.classList.add("is-dragover");
  });
  expDropzone.addEventListener("dragenter", function (event) {
    event.preventDefault();
    expDropzone.classList.add("is-dragover");
  });
  expDropzone.addEventListener("dragleave", function () {
    expDropzone.classList.remove("is-dragover");
  });
  expDropzone.addEventListener("drop", function (event) {
    event.preventDefault();
    expDropzone.classList.remove("is-dragover");
    var files = event.dataTransfer && event.dataTransfer.files;
    if (files && files.length > 0) setSelectedImportFile(files[0]);
  });
  expFileInput.addEventListener("change", function () {
    var files = this.files;
    setSelectedImportFile(files && files.length > 0 ? files[0] : null);
  });
  document.getElementById("expDryRunBtn").addEventListener("click", function () { runProjectImport(true); });
  document.getElementById("expConfirmImportBtn").addEventListener("click", function () { runProjectImport(false); });
  document.getElementById("expLoadBtn").addEventListener("click", loadProjectSnapshot);
  document.getElementById("expLoadDoeBtn").addEventListener("click", loadProjectDoe);
  document.getElementById("expCloneParentSelect").addEventListener("change", function () {
    var chosen = findRunByCode(this.value);
    if (chosen) populateCloneFromRun(chosen);
  });
  document.getElementById("expCloneNewCode").addEventListener("input", invalidateCloneDryRun);
  document.getElementById("expCloneStatus").addEventListener("change", invalidateCloneDryRun);
  document.getElementById("expCloneHypothesis").addEventListener("input", invalidateCloneDryRun);
  document.getElementById("expCloneAddCompBtn").addEventListener("click", function () {
    appendCloneFormulationRow({});
    invalidateCloneDryRun();
  });
  document.getElementById("expCloneAddProcBtn").addEventListener("click", function () {
    appendCloneProcessRow({});
    invalidateCloneDryRun();
  });
  document.getElementById("expCloneDryRunBtn").addEventListener("click", function () { runCloneRequest(true); });
  document.getElementById("expCloneSubmitBtn").addEventListener("click", function () { runCloneRequest(false); });
  document.getElementById("expReportExtractBtn").addEventListener("click", extractReportDraft);
  document.getElementById("expReportConfirmBtn").addEventListener("click", confirmReportDraft);
  document.getElementById("expReportDismissBtn").addEventListener("click", dismissReportDraft);
  updateCloneWtSum();
  document.getElementById("reviewLoadBtn").addEventListener("click", function () { loadReviewQueue(0); });
  document.getElementById("reviewPrevBtn").addEventListener("click", function () { loadReviewQueue(Math.max(0, reviewOffset - reviewLimit)); });
  document.getElementById("reviewNextBtn").addEventListener("click", function () { loadReviewQueue(reviewOffset + reviewLimit); });
  document.getElementById("reviewActionCloseBtn").addEventListener("click", function () { openReviewItem(null); });
  document.getElementById("reviewApproveBtn").addEventListener("click", function () { submitReviewDecision("approve"); });
  document.getElementById("reviewEditApproveBtn").addEventListener("click", function () { submitReviewDecision("edit_approve"); });
  document.getElementById("reviewRejectBtn").addEventListener("click", function () { submitReviewDecision("reject"); });
  document.getElementById("reviewDismissBtn").addEventListener("click", function () { submitReviewDecision("dismiss"); });
  updateImportButtons();
  updateReviewPager();
  updateReviewActionButtons();
  document.getElementById("expProjectCode").addEventListener("keydown", function (event) {
    if (event.key === "Enter") {
      event.preventDefault();
      loadProjectSnapshot();
    }
  });
  document.getElementById("expAdviseForm").addEventListener("submit", function (event) {
    event.preventDefault();
    runExpAdvise();
  });
  document.getElementById("expQueryInput").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      runExpAdvise();
    }
  });
  document.getElementById("expAdviseCancel").addEventListener("click", function () {
    if (expAbortController) expAbortController.abort();
  });
  document.getElementById("ask-cancel").addEventListener("click", function () {
    if (qaAbortController) qaAbortController.abort();
  });
  document.getElementById("clear-context-btn").addEventListener("click", clearConversationContext);
  updateContextBadge();

  document.getElementById("query-form").addEventListener("submit", function (event) {
    event.preventDefault();
    runQuery();
  });
  document.getElementById("query-text").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      submitForm();
    }
  });
  var examples = document.querySelectorAll(".example-chip");
  for (var chip = 0; chip < examples.length; chip += 1) {
    examples[chip].addEventListener("click", function () {
      document.getElementById("query-text").value = this.textContent.trim();
      submitForm();
    });
  }
  document.getElementById("ready-indicator").addEventListener("click", function () { refreshReady(true); });
  document.getElementById("evidence-close").addEventListener("click", closeDrawer);
  document.getElementById("evidence-backdrop").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") closeDrawer();
  });
  refreshReady(true);
  window.setInterval(function () { refreshReady(false); }, 20000);
})();
</script>
</body>
</html>
"""
