"""Offline selective VLM figure enrichment for public polymer-kb papers (W10-03).

SAFETY & PRIVACY:
- STRICTLY refuses frozen PG DB ``polymer_kb`` and frozen Milvus collection
  ``polymer_knowledge_chunks``.
- Processes ``scope_tag == "public"`` documents ONLY; confidential ``project:*``
  images are never sent to any cloud VLM endpoint.
- NEVER writes to PostgreSQL ``material_properties`` (zero Mode A pollution!).
  When ``--upsert-v2`` is explicitly passed, upserts ONLY ``parsed_chunk``
  figure summary context chunks (``trust_level="model_extracted"``, ``is_noise=False``)
  into a non-frozen V2 Milvus collection.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx
import psycopg
from psycopg.rows import dict_row

from polymer_kb.config import get_settings
from polymer_kb.domain.text_clean import clean_mineru_text
from polymer_kb.sync.property_card import (
    ChunkDocument,
    build_v2_parsed_chunks,
    format_figure_summary_text,
)

DEFAULT_PG_DB = "polymer_kb_stress100"
DEFAULT_COLLECTION = "polymer_knowledge_chunks_stress100_v2"
DEFAULT_VLM_MODEL = "qwen3-vl-plus"
DEFAULT_EMBEDDING_MODEL = "qwen3.7-text-embedding"
DEFAULT_MIN_IMAGE_BYTES = 5 * 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024
PROMPT_VERSION = "figure_vlm_v1"
SCHEMA_VERSION = "figure_summary_v1"

FROZEN_PG_DB = "polymer_kb"
FROZEN_COLLECTION = "polymer_knowledge_chunks"
ALLOWED_SCOPE = "public"

_SCHEMA_KEYS = (
    "figure_type",
    "x_axis",
    "y_axis",
    "curves",
    "key_trends",
    "peak_values",
    "summary",
)
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "api-key",
        "apikey",
        "authorization",
        "dashscope_api_key",
        "x-api-key",
        "secret",
        "token",
    }
)
_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.IGNORECASE | re.DOTALL)

# High-value scientific figure keywords with selection weights.
_SCIENTIFIC_KEYWORDS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("stress_strain", re.compile(r"\bstress[\s\-–—]+strain\b|应力[\s\-–—]*应变", re.IGNORECASE), 5),
    ("tga_dtg", re.compile(r"\b(?:tga|tg|dtg|thermogravimetric|thermal\s+degradation|weight\s+loss|mass\s+loss)\b|热重|热失重|热分解", re.IGNORECASE), 5),
    ("dsc", re.compile(r"\b(?:dsc|differential\s+scanning\s+calorimetr)\b|差示扫描|熔融曲线|结晶曲线", re.IGNORECASE), 5),
    ("dma", re.compile(r"\b(?:dma|dynamic\s+mechanical|storage\s+modulus|loss\s+modulus|tan\s*[δd])\b|动态热机械|储能模量|损耗模量", re.IGNORECASE), 5),
    ("ftir", re.compile(r"\b(?:ft[\-\s]?ir|infrared\s+spectr|transmittance|absorbance|wavenumber)\b|红外光谱|透射率|吸收峰", re.IGNORECASE), 5),
    ("xrd", re.compile(r"\b(?:xrd|waxd|saxs|x[\-\s]?ray\s+diffraction|2\s*theta)\b|X射线衍射|衍射峰", re.IGNORECASE), 4),
    ("cone_calorimetry", re.compile(r"\b(?:cone\s+calorim|phrr|hrr|thr|heat\s+release|smoke\s+production|spr|tsr)\b|锥形量热|热释放|总热释放", re.IGNORECASE), 5),
    ("rheology", re.compile(r"\b(?:rheolog|viscosity|shear\s+rate|shear\s+thinning|complex\s+modulus)\b|流变|黏度|粘度|剪切速率", re.IGNORECASE), 4),
    ("sem_tem", re.compile(r"\b(?:fe[\-\s]?sem|sem|tem|hr[\-\s]?tem|afm|eds|edx)\b|扫描电镜|透射电镜|微观形貌", re.IGNORECASE), 3),
    ("raman_xps", re.compile(r"\b(?:raman|xps|nmr|photoelectron\s+spectr)\b|拉曼|光电子能谱", re.IGNORECASE), 3),
    ("mechanical_plot", re.compile(r"\b(?:tensile|flexural|impact|compressive|elongation|modulus|strength|hardness)\b|拉伸|弯曲|冲击|压缩|伸长率|强度|模量", re.IGNORECASE), 3),
    ("membrane_perf", re.compile(r"\b(?:flux|permeability|rejection|selectivity|contact\s+angle|porosity|water\s+uptake|swelling)\b|通量|截留率|接触角|孔隙率|吸水率", re.IGNORECASE), 3),
    ("curve_chart", re.compile(r"\b(?:curve|curves|spectrum|spectra|plot|bar\s+chart|histogram|thermo|flame|loi|ul[\-\s]?94)\b|曲线|谱图|柱状图|阻燃", re.IGNORECASE), 2),
)

_SKIP_CAPTION_RE = re.compile(
    r"^\s*abstract\s*[:：]|"
    r"\b(?:logo|journal\s+cover|graphical\s+abstract|table\s+of\s+contents|"
    r"copyright|orcid|creative\s+commons|qr\s*code|check\s+for\s+updates)\b|"
    r"期刊封面|微信二维码|公众号|版权",
    re.IGNORECASE,
)

_VLM_SYSTEM_PROMPT = (
    "You are a polymer materials science figure analyst. Inspect the attached "
    "scientific figure (and optional caption) and return ONLY a single valid "
    "JSON object with exactly these keys:\n"
    "{\n"
    '  "figure_type": "e.g. TGA curve | DSC curve | FTIR spectrum | XRD pattern | '
    'stress-strain curve | DMA curve | cone calorimetry HRR | rheology curve | '
    'SEM micrograph | bar chart | other",\n'
    '  "x_axis": "label and unit, or empty string if N/A",\n'
    '  "y_axis": "label and unit, or empty string if N/A",\n'
    '  "curves": ["concise list of curve/sample/series labels visible in legend"],\n'
    '  "key_trends": ["2-4 concise, factual trends directly visible in the figure"],\n'
    '  "peak_values": ["notable peaks, onset temperatures, maxima/minima with units '
    'ONLY if clearly legible; otherwise empty list"],\n'
    '  "summary": "2-3 concise bilingual-friendly sentences summarizing what the figure shows '
    '(never invent numbers that are not clearly readable)"\n'
    "}\n"
    "Return JSON only with no markdown commentary."
)


@dataclass(frozen=True, slots=True)
class FigureCandidate:
    """One MinerU image candidate selected for optional VLM enrichment."""

    doc_id: str
    doc_type: str
    polymer_family: str
    manufacturer: str
    scope_tag: str
    file_name: str
    page_no: int
    bbox: list[dict[str, Any]]
    caption: str
    img_path_rel: str
    img_abs_path: Path
    img_bytes: int
    img_sha256: str
    matched_tags: tuple[str, ...]
    score: int


def assert_safe_targets(
    *,
    pg_database: str,
    collection_name: str = DEFAULT_COLLECTION,
    alias: str = "",
) -> None:
    """Refuse to touch frozen v1 PostgreSQL database or Milvus collection."""

    if pg_database.strip() == FROZEN_PG_DB:
        raise ValueError(f"REFUSING to target frozen PostgreSQL DB {FROZEN_PG_DB!r}")
    if collection_name.strip() == FROZEN_COLLECTION:
        raise ValueError(f"REFUSING to write frozen Milvus collection {FROZEN_COLLECTION!r}")
    if alias.strip() == FROZEN_COLLECTION:
        raise ValueError(f"REFUSING to hijack frozen Milvus collection name {FROZEN_COLLECTION!r}")


def assert_public_scope(scope_tag: str) -> None:
    """Allow only ``scope_tag == 'public'`` to send images to a cloud VLM."""

    normalized = (scope_tag or "").strip()
    if normalized != ALLOWED_SCOPE:
        raise ValueError(
            f"REFUSING non-public scope_tag={scope_tag!r}; cloud VLM figure enrichment "
            f"is strictly restricted to scope_tag={ALLOWED_SCOPE!r}"
        )


def redact_secrets(value: Any, *, extra_secret: str = "") -> Any:
    """Recursively scrub API keys, bearer tokens, and sensitive dict keys."""

    if isinstance(value, str):
        text = _BEARER_RE.sub("Bearer [REDACTED]", value)
        text = _SK_KEY_RE.sub("[REDACTED]", text)
        if extra_secret and len(extra_secret) >= 6:
            text = text.replace(extra_secret, "[REDACTED]")
        return text
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_s = str(k)
            if key_s.casefold() in _SENSITIVE_KEYS:
                cleaned[key_s] = "[REDACTED]"
            else:
                cleaned[key_s] = redact_secrets(v, extra_secret=extra_secret)
        return cleaned
    if isinstance(value, list):
        return [redact_secrets(item, extra_secret=extra_secret) for item in value]
    if isinstance(value, tuple):
        return [redact_secrets(item, extra_secret=extra_secret) for item in value]
    return value


def score_scientific_figure(
    caption: str,
    *,
    img_bytes: int,
    min_bytes: int = DEFAULT_MIN_IMAGE_BYTES,
) -> tuple[bool, int, tuple[str, ...]]:
    """Return ``(keep, score, matched_tags)`` for a MinerU image candidate."""

    if img_bytes < min_bytes:
        return False, 0, ()
    cleaned = " ".join((caption or "").split())
    if not cleaned:
        return False, 0, ()
    if _SKIP_CAPTION_RE.search(cleaned):
        return False, 0, ()
    # Skip bare panel fragments like "(a) (b)" with no scientific descriptor.
    if len(cleaned) < 16:
        return False, 0, ()
    score = 0
    tags: list[str] = []
    for tag, pattern, weight in _SCIENTIFIC_KEYWORDS:
        if pattern.search(cleaned):
            score += weight
            tags.append(tag)
    if score <= 0:
        return False, 0, ()
    return True, score, tuple(tags)


def compute_vlm_cache_key(
    *,
    img_sha256: str,
    model_id: str,
    caption: str,
    prompt_version: str = PROMPT_VERSION,
    schema_version: str = SCHEMA_VERSION,
) -> str:
    """Deterministic SHA-256 disk cache key for one VLM figure analysis."""

    caption_norm = " ".join((caption or "").split())
    material = json.dumps(
        [img_sha256, model_id, prompt_version, schema_version, caption_norm],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = " ".join(value.split())
        return [text] if text else []
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        out: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                kv = ", ".join(
                    f"{k}: {' '.join(str(v).split())}"
                    for k, v in item.items()
                    if v is not None and str(v).strip()
                )
                if kv:
                    out.append(kv)
            else:
                text = " ".join(str(item).split()) if item is not None else ""
                if text:
                    out.append(text)
        return out
    text = " ".join(str(value).split())
    return [text] if text else []


def parse_figure_vlm_json(raw_text: str) -> tuple[dict[str, Any], str]:
    """Parse VLM response into strict schema dict. Returns ``(parsed, parse_status)``."""

    text = (raw_text or "").strip()
    if not text:
        return _empty_summary("Empty VLM response."), "fallback"
    candidates: list[str] = [text]
    for match in _FENCE_RE.finditer(text):
        candidates.insert(0, match.group(1).strip())
    brace_start = text.find("{")
    brace_end = text.rfind("}")
    if brace_start >= 0 and brace_end > brace_start:
        candidates.append(text[brace_start : brace_end + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, Mapping):
            normalized = {
                "figure_type": " ".join(str(obj.get("figure_type") or "").split()) or "unknown",
                "x_axis": " ".join(str(obj.get("x_axis") or "").split()),
                "y_axis": " ".join(str(obj.get("y_axis") or "").split()),
                "curves": _as_str_list(obj.get("curves")),
                "key_trends": _as_str_list(obj.get("key_trends")),
                "peak_values": _as_str_list(obj.get("peak_values")),
                "summary": " ".join(str(obj.get("summary") or "").split()),
            }
            if not normalized["summary"] and (normalized["key_trends"] or normalized["curves"]):
                normalized["summary"] = "; ".join(normalized["key_trends"][:2])
            return normalized, "ok"
    return _empty_summary(" ".join(text.split())[:400]), "fallback"


def _empty_summary(summary_text: str) -> dict[str, Any]:
    return {
        "figure_type": "unknown",
        "x_axis": "",
        "y_axis": "",
        "curves": [],
        "key_trends": [],
        "peak_values": [],
        "summary": summary_text,
    }


def read_vlm_cache(cache_dir: Path, cache_key: str) -> dict[str, Any] | None:
    path = cache_dir / f"{cache_key}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def write_vlm_cache(
    cache_dir: Path,
    cache_key: str,
    record: Mapping[str, Any],
    *,
    api_key: str = "",
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    sanitized = redact_secrets(dict(record), extra_secret=api_key)
    encoded = json.dumps(sanitized, ensure_ascii=False, indent=2, sort_keys=True)
    target = cache_dir / f"{cache_key}.json"
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=cache_dir,
        prefix=f".{cache_key[:8]}.",
        suffix=".tmp",
        delete=False,
    ) as tmp:
        tmp.write(encoded)
        tmp_path = Path(tmp.name)
    tmp_path.replace(target)
    return target


def sniff_image_mime(header: bytes) -> str | None:
    """Detect image MIME type strictly from file magic bytes."""

    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def validate_figure_image_path(
    raw_img_path: str,
    *,
    base_dir: Path,
    cache_root: Path,
) -> Path | None:
    """Resolve ``raw_img_path`` and reject absolute paths, ``..``, and symlink escapes."""

    cleaned = (raw_img_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        return None
    if cleaned.startswith(("/", "\\")):
        return None
    if PurePosixPath(cleaned).is_absolute() or PureWindowsPath(cleaned).is_absolute():
        return None
    parts = [seg for seg in re.split(r"[/\\]+", cleaned) if seg]
    if not parts or any(seg == ".." for seg in parts):
        return None
    base_resolved = base_dir.resolve()
    root_resolved = cache_root.resolve()
    candidate = (base_resolved / cleaned).resolve()
    if not candidate.is_file():
        return None
    if not candidate.is_relative_to(base_resolved):
        return None
    if not candidate.is_relative_to(root_resolved):
        return None
    return candidate


def _read_verified_image_bytes(
    img_path: Path,
    *,
    min_bytes: int = 0,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> tuple[bytes, str] | None:
    """Read image bytes only when size is bounded and magic bytes match an image."""

    try:
        size = img_path.stat().st_size
    except OSError:
        return None
    if size < min_bytes or size > max_bytes:
        return None
    raw = img_path.read_bytes()
    if len(raw) > max_bytes:
        return None
    mime = sniff_image_mime(raw[:16])
    if mime is None:
        return None
    return raw, mime


def call_figure_vlm(
    *,
    candidate: FigureCandidate,
    cache_dir: Path,
    model_id: str = DEFAULT_VLM_MODEL,
    api_key: str = "",
    base_url: str = "",
    offline_only: bool = False,
    timeout_s: float = 60.0,
) -> tuple[dict[str, Any], bool]:
    """Return ``(cache_record, cache_hit)`` for one public scientific figure."""

    assert_public_scope(candidate.scope_tag)
    cache_key = compute_vlm_cache_key(
        img_sha256=candidate.img_sha256,
        model_id=model_id,
        caption=candidate.caption,
    )
    cached = read_vlm_cache(cache_dir, cache_key)
    if (
        cached is not None
        and isinstance(cached.get("parsed_summary"), dict)
        and (offline_only or cached.get("parse_status") == "ok")
    ):
        return cached, True
    if offline_only:
        raise RuntimeError(
            f"VLM cache miss in --offline-only mode for {candidate.doc_id} p.{candidate.page_no}"
        )
    if not api_key.strip():
        raise RuntimeError("DASHSCOPE_API_KEY is not configured for live qwen3-vl-plus call")
    verified = _read_verified_image_bytes(candidate.img_abs_path, max_bytes=MAX_IMAGE_BYTES)
    if verified is None:
        raise ValueError(
            f"Image rejected (size > {MAX_IMAGE_BYTES} bytes or invalid magic bytes): "
            f"{candidate.img_path_rel!r}"
        )
    raw_bytes, mime = verified
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    user_text = (
        f"Document: {candidate.file_name} (polymer_family={candidate.polymer_family})\n"
        f"Page: {candidate.page_no}\n"
        f"Caption: {candidate.caption}\n"
        "Analyze this figure and return the required JSON object."
    )
    payload: dict[str, Any] = {
        "model": model_id,
        "temperature": 0,
        "max_tokens": 700,
        "enable_thinking": False,
        "messages": [
            {"role": "system", "content": _VLM_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    },
                ],
            },
        ],
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    t0 = time.perf_counter()
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.post(endpoint, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"VLM request failed: {redact_secrets(str(exc), extra_secret=api_key)}") from exc
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    if resp.status_code >= 400:
        detail = redact_secrets(resp.text[:300], extra_secret=api_key)
        raise RuntimeError(f"VLM HTTP {resp.status_code}: {detail}")
    body = resp.json()
    choices = body.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], Mapping):
        msg = choices[0].get("message") or {}
        if isinstance(msg, Mapping):
            raw_content = msg.get("content")
            if isinstance(raw_content, str):
                content = raw_content
            elif isinstance(raw_content, list):
                content = "\n".join(
                    str(part.get("text") or "")
                    for part in raw_content
                    if isinstance(part, Mapping) and part.get("type") == "text"
                )
    parsed, parse_status = parse_figure_vlm_json(content)
    record: dict[str, Any] = {
        "cache_key": cache_key,
        "cached_at": datetime.now(UTC).isoformat(),
        "model_id": model_id,
        "prompt_version": PROMPT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "temperature": 0,
        "enable_thinking": False,
        "doc_id": candidate.doc_id,
        "page_no": candidate.page_no,
        "img_path": candidate.img_path_rel,
        "img_sha256": candidate.img_sha256,
        "caption": candidate.caption,
        "parse_status": parse_status,
        "parsed_summary": parsed,
        "raw_response": redact_secrets(content, extra_secret=api_key),
        "usage": redact_secrets(body.get("usage") or {}, extra_secret=api_key),
        "latency_ms": elapsed_ms,
    }
    write_vlm_cache(cache_dir, cache_key, record, api_key=api_key)
    return record, False


def build_figure_chunk_id(doc_id: str, page_no: int, img_sha256: str) -> str:
    """Deterministic figure summary chunk ID: ``{doc_id}_p{page}_fig_{hash12}``."""

    return f"{doc_id}_p{page_no}_fig_{img_sha256[:12]}"


_FIG_SPLIT_RE = re.compile(r"(?=(?:\b(?:Figure|Fig\.?)\s*\d+\b))")
_FIG_DUP_HEADER_RE = re.compile(
    r"\b(Figure|Fig\.?)\s*(\d+)[.:]?\s+(?=(?:Figure|Fig\.?)\s*\2\b)",
    re.IGNORECASE,
)
_LEADING_PANEL_FIG_RE = re.compile(
    r"^\s*[\(\[]\s*(?:[a-zA-Z]|[ivxIVX]{1,4})\s*[\)\]]\s*(?=(?:Figure|Fig\.?)\s*\d+\b)",
    re.IGNORECASE,
)
_TRAILING_PANEL_STUB_RE = re.compile(
    r"\s*[\(\[]\s*(?:[a-zA-Z]|[ivxIVX]{1,4})\s*[\)\]]\s*[,;:\-–—.]?\s*$"
)
_FIG_REF_RE = re.compile(r"\b(?:Figure|Fig\.?)\s*(\d+)(?:\s*\(\s*([A-Za-z0-9IVX]+)\s*\))?", re.IGNORECASE)
_PANEL_REF_RE = re.compile(r"\(\s*([a-mA-M])\s*\)")


def trim_figure_caption(
    caption: str,
    parsed_summary: Mapping[str, Any] | None = None,
    *,
    max_chars: int = 320,
) -> str:
    """Clean PUA artifacts and trim multi-subfigure captions to prevent crosstalk.

    When a caption bundles multiple ``Figure N.`` entries or long ``(a)...(m)``
    panel lists, prefers the figure/panel referenced by ``parsed_summary`` and
    caps the caption at ``max_chars`` so ``#c0`` stays focused on the VLM summary.
    """

    cleaned = " ".join(clean_mineru_text(caption or "", mode="storage").split())
    if not cleaned:
        return ""
    # Collapse duplicate consecutive headers like "Figure 8 Figure 8. SEM images...".
    cleaned = _FIG_DUP_HEADER_RE.sub("", cleaned)
    # Strip stray leading subfigure labels like "(d) Figure 14." / "(III) Figure 9.".
    cleaned = _LEADING_PANEL_FIG_RE.sub("", cleaned).strip()
    summary_text = ""
    if isinstance(parsed_summary, Mapping):
        summary_text = " ".join(str(parsed_summary.get("summary") or "").split())

    raw_segments = [seg.strip() for seg in _FIG_SPLIT_RE.split(cleaned) if seg.strip()]
    segments: list[str] = []
    for idx, seg in enumerate(raw_segments):
        seg_clean = _LEADING_PANEL_FIG_RE.sub("", seg).strip()
        if idx < len(raw_segments) - 1:
            # Drop dangling panel stub (e.g. "(d)", "(III)", "(e)") right before next Figure N.
            seg_clean = _TRAILING_PANEL_STUB_RE.sub("", seg_clean).strip()
        if seg_clean:
            segments.append(seg_clean)

    selected = cleaned
    if len(segments) > 1 and summary_text:
        ref = _FIG_REF_RE.search(summary_text)
        if ref is not None:
            fig_num = ref.group(1)
            matches = [
                seg
                for seg in segments
                if re.match(rf"^(?:Figure|Fig\.?)\s*{re.escape(fig_num)}\b", seg, re.IGNORECASE)
            ]
            if matches:
                # Prefer the most informative segment instead of a bare duplicate heading stub.
                selected = max(matches, key=len)

    if len(selected) <= max_chars:
        return selected
    cut = max(
        selected.rfind(". ", 0, max_chars - 3),
        selected.rfind("; ", 0, max_chars - 3),
        selected.rfind(" ", 0, max_chars - 3),
    )
    if cut < max_chars // 2:
        cut = max_chars - 3
    return selected[:cut].rstrip(" ,;:") + "..."


def build_figure_chunk_documents(
    candidate: FigureCandidate,
    parsed_summary: Mapping[str, Any],
    *,
    model_id: str = DEFAULT_VLM_MODEL,
    max_caption_chars: int = 320,
) -> list[ChunkDocument]:
    """Build all V2 ``parsed_chunk`` rows (1 or ``#c0/#c1``) for an enriched figure."""

    assert_public_scope(candidate.scope_tag)
    trimmed_caption = trim_figure_caption(
        candidate.caption,
        parsed_summary,
        max_chars=max_caption_chars,
    )
    formatted_text = clean_mineru_text(
        format_figure_summary_text(parsed_summary, caption=trimmed_caption),
        mode="storage",
    )
    chunk_id = build_figure_chunk_id(candidate.doc_id, candidate.page_no, candidate.img_sha256)
    block_row = {
        "block_id": chunk_id,
        "doc_id": candidate.doc_id,
        "block_type": "text",
        "page_no": candidate.page_no,
        "bbox": candidate.bbox,
        "section_path": f"Figure p.{candidate.page_no}",
        "caption": trimmed_caption,
        "content_text": formatted_text,
        "merge_audit_json": {
            "kind": "figure_summary",
            "evidence_role": "raw_figure_context",
            "img_path": candidate.img_path_rel,
            "img_sha256": candidate.img_sha256,
            "vlm_enriched": True,
            "vlm_model": model_id,
            "matched_tags": list(candidate.matched_tags),
            "trimmed_caption": trimmed_caption,
            "raw_caption_len": len(candidate.caption or ""),
        },
    }
    doc_row = {
        "doc_id": candidate.doc_id,
        "doc_type": candidate.doc_type,
        "polymer_family": candidate.polymer_family,
        "manufacturer": candidate.manufacturer,
        "scope_tag": candidate.scope_tag,
        "title": candidate.file_name,
        "file_name": candidate.file_name,
    }
    return build_v2_parsed_chunks(block_row, doc_row)


def build_figure_chunk_document(
    candidate: FigureCandidate,
    parsed_summary: Mapping[str, Any],
    *,
    model_id: str = DEFAULT_VLM_MODEL,
    max_caption_chars: int = 320,
) -> ChunkDocument:
    """Build the primary V2 ``parsed_chunk`` (``#c0`` if split) for an enriched figure."""

    return build_figure_chunk_documents(
        candidate,
        parsed_summary,
        model_id=model_id,
        max_caption_chars=max_caption_chars,
    )[0]


def discover_public_candidates(
    *,
    dsn: str,
    parsed_cache_dir: Path,
    max_docs: int,
    max_figures: int,
    min_bytes: int = DEFAULT_MIN_IMAGE_BYTES,
    collection_name: str = DEFAULT_COLLECTION,
) -> tuple[list[dict[str, Any]], list[FigureCandidate]]:
    """Read-only discovery of public ``stress100`` papers and scientific figure files."""

    pg_db = urlparse(dsn).path.lstrip("/")
    assert_safe_targets(pg_database=pg_db, collection_name=collection_name)

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET default_transaction_read_only = on")
        rows = conn.execute(
            """
            SELECT doc_id, doc_type, polymer_family, manufacturer, scope_tag,
                   file_name, sha256
            FROM raw_documents
            WHERE is_latest_revision = TRUE
              AND scope_tag = %s
              AND doc_type = 'PAPER'
            ORDER BY doc_id
            """,
            (ALLOWED_SCOPE,),
        ).fetchall()

    scored_docs: list[tuple[int, dict[str, Any], list[FigureCandidate]]] = []
    for row in rows:
        scope_tag = str(row.get("scope_tag") or "")
        if scope_tag != ALLOWED_SCOPE:
            continue
        sha = str(row.get("sha256") or "").strip()
        if not sha:
            continue
        cache_root = parsed_cache_dir / sha
        if not cache_root.is_dir():
            continue
        content_lists = sorted(cache_root.rglob("*_content_list.json"))
        if not content_lists:
            continue
        cl_path = content_lists[0]
        try:
            items = json.loads(cl_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(items, list):
            continue
        doc_cands: list[FigureCandidate] = []
        seen_hashes: set[str] = set()
        for item in items:
            if not isinstance(item, dict) or str(item.get("type") or "").lower() != "image":
                continue
            raw_img_path = str(item.get("img_path") or item.get("image_path") or "").strip()
            if not raw_img_path:
                continue
            abs_img = validate_figure_image_path(
                raw_img_path,
                base_dir=cl_path.parent,
                cache_root=cache_root,
            )
            if abs_img is None:
                continue
            verified = _read_verified_image_bytes(
                abs_img,
                min_bytes=min_bytes,
                max_bytes=MAX_IMAGE_BYTES,
            )
            if verified is None:
                continue
            img_bytes_raw, _mime = verified
            img_size = len(img_bytes_raw)
            raw_cap = item.get("image_caption") or item.get("img_caption") or []
            caption = (
                " ".join(str(x).strip() for x in raw_cap if str(x).strip())
                if isinstance(raw_cap, list)
                else str(raw_cap).strip()
            )
            keep, score, tags = score_scientific_figure(
                caption,
                img_bytes=img_size,
                min_bytes=min_bytes,
            )
            if not keep:
                continue
            img_sha = hashlib.sha256(img_bytes_raw).hexdigest()
            if img_sha in seen_hashes:
                continue
            seen_hashes.add(img_sha)
            page_idx = item.get("page_idx")
            try:
                page_no = int(page_idx) + 1
            except (TypeError, ValueError):
                page_no = 1
            raw_bbox = item.get("bbox")
            bbox = [{"page": page_no, "coords": [0.0, 0.0, 0.0, 0.0]}]
            if isinstance(raw_bbox, list) and len(raw_bbox) >= 4:
                try:
                    bbox = [{"page": page_no, "coords": [float(v) for v in raw_bbox[:4]]}]
                except (TypeError, ValueError):
                    pass
            doc_cands.append(
                FigureCandidate(
                    doc_id=str(row["doc_id"]),
                    doc_type=str(row["doc_type"]),
                    polymer_family=str(row["polymer_family"]),
                    manufacturer=str(row.get("manufacturer") or ""),
                    scope_tag=scope_tag,
                    file_name=str(row.get("file_name") or row["doc_id"]),
                    page_no=max(page_no, 1),
                    bbox=bbox,
                    caption=caption,
                    img_path_rel=raw_img_path,
                    img_abs_path=abs_img,
                    img_bytes=img_size,
                    img_sha256=img_sha,
                    matched_tags=tags,
                    score=score,
                )
            )
        if not doc_cands:
            continue
        doc_cands.sort(key=lambda c: (-c.score, c.page_no, c.img_sha256))
        best_score = doc_cands[0].score
        scored_docs.append((best_score, dict(row), doc_cands))

    # Prefer papers containing the richest quantitative scientific curves/spectra.
    scored_docs.sort(key=lambda entry: (-entry[0], str(entry[1]["doc_id"])))
    top_docs = scored_docs[:max_docs]
    selected_docs = [entry[1] for entry in top_docs]
    per_doc_candidates = [entry[2] for entry in top_docs]

    # Round-robin across selected docs so every paper contributes high-value figures.
    chosen: list[FigureCandidate] = []
    depth = 0
    while len(chosen) < max_figures:
        added_any = False
        for cands in per_doc_candidates:
            if depth < len(cands):
                chosen.append(cands[depth])
                added_any = True
                if len(chosen) >= max_figures:
                    break
        if not added_any:
            break
        depth += 1
    return selected_docs, chosen


def _embed_chunks(
    chunks: Sequence[ChunkDocument],
    *,
    embedding_model: str,
    embedder: Any | None = None,
) -> list[ChunkDocument]:
    from dataclasses import replace

    owned_client: Any | None = None
    if embedder is None:
        from polymer_kb.clients.dashscope import DashScopeClient
        from polymer_kb.sync.worker import dashscope_embedder

        settings = get_settings()
        owned_client = DashScopeClient(
            settings.llm_cache_dir,
            api_key=settings.dashscope_api_key,
            base_url=settings.dashscope_base_url,
            tenant_prefix=getattr(settings, "llm_cache_tenant_prefix", ""),
            circuit_breaker_threshold=getattr(
                settings, "gateway_circuit_breaker_threshold", 5
            ),
            circuit_breaker_reset_s=getattr(
                settings, "gateway_circuit_breaker_reset_s", 30.0
            ),
            share_circuit_breaker=True,
        )
        embedder = dashscope_embedder(owned_client, model_id=embedding_model)
    try:
        texts = [c.searchable_text for c in chunks]
        vectors = embedder(texts)
        return [replace(c, dense_vector=vec) for c, vec in zip(chunks, vectors, strict=True)]
    finally:
        if owned_client is not None:
            owned_client.close()


def _persist_figure_blocks_pg(
    *,
    dsn: str,
    collection_name: str,
    entries: Sequence[tuple[FigureCandidate, ChunkDocument, Mapping[str, Any], str]],
) -> dict[str, Any]:
    """Idempotently upsert public figure_summary blocks into ``parsed_blocks``.

    NEVER touches ``material_properties`` or frozen ``polymer_kb``.
    """

    pg_db = urlparse(dsn).path.lstrip("/")
    assert_safe_targets(pg_database=pg_db, collection_name=collection_name)
    upserted = 0
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.transaction():
        before_mp = int(conn.execute("SELECT COUNT(*) AS n FROM material_properties").fetchone()["n"])
        before_vp = int(conn.execute("SELECT COUNT(*) AS n FROM v_searchable_properties").fetchone()["n"])
        next_ord_by_doc: dict[str, int] = {}
        run_id_by_doc: dict[str, str] = {}
        for cand, chunk_doc, parsed_summary, model_id in entries:
            assert_public_scope(cand.scope_tag)
            doc_row = conn.execute(
                """
                SELECT scope_tag, is_latest_revision, parse_status
                FROM raw_documents
                WHERE doc_id = %s
                """,
                (cand.doc_id,),
            ).fetchone()
            if doc_row is None:
                raise ValueError(f"doc_id={cand.doc_id!r} not found in {pg_db}")
            assert_public_scope(str(doc_row["scope_tag"] or ""))
            if doc_row["is_latest_revision"] is not True or str(doc_row["parse_status"]) != "ready_for_index":
                raise ValueError(
                    f"REFUSING non-ready doc_id={cand.doc_id!r} "
                    f"(is_latest_revision={doc_row['is_latest_revision']!r}, "
                    f"parse_status={doc_row['parse_status']!r})"
                )
            if cand.doc_id not in run_id_by_doc:
                meta = conn.execute(
                    """
                    SELECT parser_run_id, COALESCE(MAX(reading_order_idx), 0) AS max_ord
                    FROM parsed_blocks
                    WHERE doc_id = %s AND is_active_parse IS TRUE
                    GROUP BY parser_run_id
                    ORDER BY max_ord DESC
                    LIMIT 1
                    """,
                    (cand.doc_id,),
                ).fetchone()
                if meta is not None:
                    run_id_by_doc[cand.doc_id] = str(meta["parser_run_id"])
                    next_ord_by_doc[cand.doc_id] = int(meta["max_ord"]) + 1
                else:
                    run_id_by_doc[cand.doc_id] = f"fig_vlm_{cand.doc_id}"
                    next_ord_by_doc[cand.doc_id] = 1
            ord_idx = next_ord_by_doc[cand.doc_id]
            next_ord_by_doc[cand.doc_id] = ord_idx + 1
            trimmed_caption = trim_figure_caption(cand.caption, parsed_summary)
            content_text = clean_mineru_text(
                format_figure_summary_text(parsed_summary, caption=trimmed_caption),
                mode="storage",
            )
            content_hash = hashlib.sha256(content_text.encode("utf-8")).hexdigest()
            audit = {
                "kind": "figure_summary",
                "evidence_role": "raw_figure_context",
                "img_path": cand.img_path_rel,
                "img_sha256": cand.img_sha256,
                "vlm_enriched": True,
                "vlm_model": model_id,
                "matched_tags": list(cand.matched_tags),
                "trimmed_caption": trimmed_caption,
                "raw_caption_len": len(cand.caption or ""),
            }
            conn.execute(
                """
                INSERT INTO parsed_blocks (
                    block_id, doc_id, parser_run_id, is_active_parse,
                    page_no, page_span, reading_order_idx, block_type,
                    section_path, bbox, content_text, merge_audit_json,
                    content_hash
                ) VALUES (
                    %(block_id)s, %(doc_id)s, %(parser_run_id)s, TRUE,
                    %(page_no)s, %(page_span)s::jsonb, %(reading_order_idx)s, 'text',
                    %(section_path)s, %(bbox)s::jsonb, %(content_text)s, %(merge_audit_json)s::jsonb,
                    %(content_hash)s
                )
                ON CONFLICT (block_id) DO UPDATE SET
                    is_active_parse = TRUE,
                    page_no = EXCLUDED.page_no,
                    page_span = EXCLUDED.page_span,
                    block_type = 'text',
                    section_path = EXCLUDED.section_path,
                    bbox = EXCLUDED.bbox,
                    content_text = EXCLUDED.content_text,
                    merge_audit_json = EXCLUDED.merge_audit_json,
                    content_hash = EXCLUDED.content_hash
                """,
                {
                    "block_id": chunk_doc.block_id,
                    "doc_id": cand.doc_id,
                    "parser_run_id": run_id_by_doc[cand.doc_id],
                    "page_no": cand.page_no,
                    "page_span": json.dumps([cand.page_no]),
                    "reading_order_idx": ord_idx,
                    "section_path": f"Figure p.{cand.page_no}",
                    "bbox": json.dumps(cand.bbox),
                    "content_text": content_text,
                    "merge_audit_json": json.dumps(audit, ensure_ascii=False),
                    "content_hash": content_hash,
                },
            )
            upserted += 1
        after_mp = int(conn.execute("SELECT COUNT(*) AS n FROM material_properties").fetchone()["n"])
        after_vp = int(conn.execute("SELECT COUNT(*) AS n FROM v_searchable_properties").fetchone()["n"])
        if after_mp != before_mp or after_vp != before_vp:
            raise RuntimeError("Invariant violated: material_properties changed during figure upsert")
    return {
        "pg_database": pg_db,
        "upserted_figure_blocks": upserted,
        "material_properties_before": before_mp,
        "material_properties_after": after_mp,
        "v_searchable_properties_before": before_vp,
        "v_searchable_properties_after": after_vp,
    }


def _upsert_v2_chunks(
    *,
    milvus_uri: str,
    collection_name: str,
    chunks: Sequence[ChunkDocument],
    embedding_model: str,
    pg_database: str = DEFAULT_PG_DB,
) -> dict[str, Any]:
    from polymer_kb.sync.milvus_store import MilvusIndexStore

    assert_safe_targets(pg_database=pg_database, collection_name=collection_name)
    embedded = _embed_chunks(chunks, embedding_model=embedding_model)
    store = MilvusIndexStore(
        uri=milvus_uri,
        collection_name=collection_name,
        schema_version="v2",
        expected_embedding_model=embedding_model,
    )
    try:
        store.ensure_ready()
        store.upsert_chunks(embedded)
        return {"collection": collection_name, "upserted": len(embedded)}
    finally:
        store.close()


def _run_temp_recall_smoke(
    *,
    milvus_uri: str,
    temp_collection: str,
    chunks: Sequence[ChunkDocument],
    embedding_model: str,
    queries: Sequence[str],
    pg_database: str = DEFAULT_PG_DB,
) -> dict[str, Any]:
    """Index enriched figure chunks into a temp V2 collection, verify recall, and drop it."""

    from pymilvus import MilvusClient

    from polymer_kb.clients.dashscope import DashScopeClient
    from polymer_kb.sync.milvus_store import MilvusIndexStore
    from polymer_kb.sync.worker import dashscope_embedder

    assert_safe_targets(pg_database=pg_database, collection_name=temp_collection)
    if temp_collection == DEFAULT_COLLECTION:
        raise ValueError(f"Refusing to drop primary V2 collection {DEFAULT_COLLECTION!r}")
    settings = get_settings()
    ds = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
        tenant_prefix=getattr(settings, "llm_cache_tenant_prefix", ""),
        circuit_breaker_threshold=getattr(
            settings, "gateway_circuit_breaker_threshold", 5
        ),
        circuit_breaker_reset_s=getattr(
            settings, "gateway_circuit_breaker_reset_s", 30.0
        ),
        share_circuit_breaker=True,
    )
    admin = MilvusClient(uri=milvus_uri, timeout=20)
    store = MilvusIndexStore(
        uri=milvus_uri,
        collection_name=temp_collection,
        schema_version="v2",
        expected_embedding_model=embedding_model,
    )
    dropped = False
    results: list[dict[str, Any]] = []
    try:
        embedder = dashscope_embedder(ds, model_id=embedding_model)
        embedded = _embed_chunks(chunks, embedding_model=embedding_model, embedder=embedder)
        if admin.has_collection(temp_collection):
            admin.drop_collection(temp_collection)
        store.ensure_ready()
        store.upsert_chunks(embedded)
        admin.flush(temp_collection)
        admin.load_collection(temp_collection)
        for q in queries:
            q_vec = embedder([q])[0]
            hits = store.hybrid_search(q, query_vector=q_vec, top_k=3)
            results.append(
                {
                    "query": q,
                    "hits": [
                        {
                            "chunk_id": h.chunk_id,
                            "doc_id": h.doc_id,
                            "polymer_family": h.polymer_family,
                            "page_no": h.page_no,
                            "score": round(float(h.score), 6),
                            "channels": list(h.channels),
                            "preview": h.body_text[:180],
                        }
                        for h in hits
                    ],
                }
            )
    finally:
        store.close()
        ds.close()
        if admin.has_collection(temp_collection):
            admin.drop_collection(temp_collection)
            dropped = True
    return {
        "temp_collection": temp_collection,
        "indexed_chunks": len(embedded),
        "dropped_after_check": dropped,
        "queries": results,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline selective VLM figure enrichment for public polymer-kb papers."
    )
    parser.add_argument("--pg-db", default=DEFAULT_PG_DB)
    parser.add_argument("--collection", default=DEFAULT_COLLECTION)
    parser.add_argument("--vlm-model", default=DEFAULT_VLM_MODEL)
    parser.add_argument("--embedding-model", default=DEFAULT_EMBEDDING_MODEL)
    parser.add_argument("--max-docs", type=int, default=10)
    parser.add_argument("--max-figures", type=int, default=20)
    parser.add_argument("--min-bytes", type=int, default=DEFAULT_MIN_IMAGE_BYTES)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--offline-only", action="store_true")
    parser.add_argument("--persist-pg", action="store_true")
    parser.add_argument("--upsert-v2", action="store_true")
    parser.add_argument("--smoke-recall-collection", default="")
    parser.add_argument(
        "--smoke-query",
        action="append",
        default=[],
        help="Query string to test against --smoke-recall-collection (repeatable).",
    )
    parser.add_argument(
        "--output",
        default="docs/w10_03_figure_enrichment_sample.json",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    assert_safe_targets(pg_database=args.pg_db, collection_name=args.collection)
    if (args.upsert_v2 or args.persist_pg) and args.dry_run:
        raise SystemExit("Cannot combine --persist-pg / --upsert-v2 with --dry-run")

    settings = get_settings()
    dsn = (
        f"postgresql://{quote_plus(settings.pg_user)}:{quote_plus(settings.pg_password)}"
        f"@{settings.pg_host}:{settings.pg_port}/{args.pg_db}"
    )
    cache_dir = Path(settings.llm_cache_dir) / "figure_vlm"
    parsed_cache_dir = Path(settings.parsed_cache_dir)

    docs, candidates = discover_public_candidates(
        dsn=dsn,
        parsed_cache_dir=parsed_cache_dir,
        max_docs=max(1, args.max_docs),
        max_figures=max(1, args.max_figures),
        min_bytes=max(0, args.min_bytes),
        collection_name=args.collection,
    )
    print(f"Discovered {len(docs)} public docs, selected {len(candidates)} scientific figures")

    records: list[dict[str, Any]] = []
    chunks: list[ChunkDocument] = []
    pg_entries: list[tuple[FigureCandidate, ChunkDocument, Mapping[str, Any], str]] = []
    cache_hits = 0
    live_calls = 0

    for idx, cand in enumerate(candidates, start=1):
        assert_public_scope(cand.scope_tag)
        if args.dry_run:
            key = compute_vlm_cache_key(
                img_sha256=cand.img_sha256,
                model_id=args.vlm_model,
                caption=cand.caption,
            )
            hit = read_vlm_cache(cache_dir, key) is not None
            records.append(
                {
                    "doc_id": cand.doc_id,
                    "polymer_family": cand.polymer_family,
                    "file_name": cand.file_name,
                    "page_no": cand.page_no,
                    "img_path": cand.img_path_rel,
                    "img_bytes": cand.img_bytes,
                    "matched_tags": list(cand.matched_tags),
                    "score": cand.score,
                    "caption": cand.caption,
                    "cache_hit": hit,
                    "dry_run": True,
                }
            )
            continue

        rec, hit = call_figure_vlm(
            candidate=cand,
            cache_dir=cache_dir,
            model_id=args.vlm_model,
            api_key=settings.dashscope_api_key,
            base_url=settings.dashscope_base_url,
            offline_only=args.offline_only,
        )
        if hit:
            cache_hits += 1
        else:
            live_calls += 1
        chunk_docs = build_figure_chunk_documents(
            cand,
            rec["parsed_summary"],
            model_id=args.vlm_model,
        )
        chunk_doc = chunk_docs[0]
        parse_status = rec.get("parse_status")
        skipped_reason: str | None = None
        if parse_status == "ok":
            chunks.extend(chunk_docs)
            pg_entries.append((cand, chunk_doc, rec["parsed_summary"], args.vlm_model))
        else:
            skipped_reason = f"parse_status={parse_status!r}"
        records.append(
            {
                "chunk_id": chunk_doc.chunk_id,
                "doc_id": cand.doc_id,
                "polymer_family": cand.polymer_family,
                "file_name": cand.file_name,
                "page_no": cand.page_no,
                "img_path": cand.img_path_rel,
                "img_bytes": cand.img_bytes,
                "img_sha256": cand.img_sha256,
                "matched_tags": list(cand.matched_tags),
                "score": cand.score,
                "caption": cand.caption,
                "cache_hit": hit,
                "parse_status": parse_status,
                "skipped_index_reason": skipped_reason,
                "latency_ms": rec.get("latency_ms"),
                "usage": rec.get("usage"),
                "parsed_summary": rec["parsed_summary"],
                "formatted_chunk_body": chunk_doc.body_text,
                "header_context": chunk_doc.header_context,
                "trust_level": chunk_doc.trust_level,
                "is_noise": chunk_doc.is_noise,
            }
        )
        print(
            f"  [{idx}/{len(candidates)}] {cand.doc_id} p.{cand.page_no} "
            f"tags={list(cand.matched_tags)} hit={hit} type={rec['parsed_summary']['figure_type']} "
            f"status={rec.get('parse_status')}"
        )

    pg_result: dict[str, Any] | None = None
    if args.persist_pg and pg_entries:
        pg_result = _persist_figure_blocks_pg(
            dsn=dsn,
            collection_name=args.collection,
            entries=pg_entries,
        )
        print(
            f"Persisted {pg_result['upserted_figure_blocks']} figure_summary blocks into "
            f"{pg_result['pg_database']}.parsed_blocks "
            f"(material_properties {pg_result['material_properties_before']}->{pg_result['material_properties_after']})"
        )

    upsert_result: dict[str, Any] | None = None
    if args.upsert_v2 and chunks:
        upsert_result = _upsert_v2_chunks(
            milvus_uri=settings.milvus_uri,
            collection_name=args.collection,
            chunks=chunks,
            embedding_model=args.embedding_model,
            pg_database=args.pg_db,
        )
        print(f"Upserted {upsert_result['upserted']} figure chunks into {upsert_result['collection']}")

    smoke_result: dict[str, Any] | None = None
    if args.smoke_recall_collection and chunks:
        queries = args.smoke_query or [
            "FTIR transmittance PVDF",
            "TGA thermal degradation curve",
            "stress-strain",
        ]
        smoke_result = _run_temp_recall_smoke(
            milvus_uri=settings.milvus_uri,
            temp_collection=args.smoke_recall_collection,
            chunks=chunks,
            embedding_model=args.embedding_model,
            queries=queries,
            pg_database=args.pg_db,
        )
        print(
            f"Temp recall smoke on {smoke_result['temp_collection']} "
            f"(dropped={smoke_result['dropped_after_check']}): "
            f"{len(smoke_result['queries'])} queries verified"
        )

    tag_counts = Counter(tag for cand in candidates for tag in cand.matched_tags)
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "pg_database_read_only": args.pg_db,
        "scope_filter": ALLOWED_SCOPE,
        "vlm_model": args.vlm_model,
        "embedding_model": args.embedding_model,
        "dry_run": bool(args.dry_run),
        "offline_only": bool(args.offline_only),
        "docs_selected": len(docs),
        "docs": [
            {
                "doc_id": d["doc_id"],
                "polymer_family": d["polymer_family"],
                "scope_tag": d["scope_tag"],
                "file_name": d["file_name"],
            }
            for d in docs
        ],
        "figures_selected": len(candidates),
        "cache_hits": cache_hits,
        "live_calls": live_calls,
        "tag_counts": dict(tag_counts),
        "pg_mutated": bool(pg_result is not None and pg_result["upserted_figure_blocks"] > 0),
        "pg_figure_upsert_result": pg_result,
        "frozen_v1_mutated": False,
        "upsert_v2_result": upsert_result,
        "temp_v2_recall_smoke": smoke_result,
        "figures": records,
    }
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(redact_secrets(report, extra_secret=settings.dashscope_api_key), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Wrote report to {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
