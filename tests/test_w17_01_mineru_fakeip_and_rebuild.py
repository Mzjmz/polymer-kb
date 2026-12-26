"""W17-01 regression tests: MinerU Fake-IP opt-in & rebuild_v2_index 009 columns."""

from __future__ import annotations

import importlib.util
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import httpx
import pytest
import yaml

from polymer_kb.api.document_upload import (
    DocumentUploadJobManager,
    _run_upload_pipeline,
)
from polymer_kb.clients.mineru import (
    MinerUClient,
    MinerUConfigError,
    MinerUExtractionError,
)
from polymer_kb.config import Settings
from polymer_kb.ingestion.pipeline import ingest_pdf_file
from polymer_kb.sync.property_card import build_v2_property_card_chunks

ROOT = Path(__file__).resolve().parents[1]


def _fake_dns(*ips: str):
    def _resolve(_host: str, port: int) -> list[tuple[Any, ...]]:
        out: list[tuple[Any, ...]] = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            out.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return out

    return _resolve


def _host_map_dns(mapping: dict[str, tuple[str, ...]]):
    def _resolve(host: str, port: int) -> list[tuple[Any, ...]]:
        ips = mapping.get(host.lower().rstrip("."), ())
        if not ips:
            raise OSError(f"no mock dns entry for {host}")
        return _fake_dns(*ips)(host, port)

    return _resolve


def _load_rebuild_module() -> Any:
    script_path = ROOT / "scripts" / "rebuild_v2_index.py"
    spec = importlib.util.spec_from_file_location("rebuild_v2_index_w17_01", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_settings_mineru_allow_fake_ip_proxy_default_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MINERU_ALLOW_FAKE_IP_PROXY", raising=False)
    default_settings = Settings(_env_file=None)
    assert default_settings.mineru_allow_fake_ip_proxy is False

    monkeypatch.setenv("MINERU_ALLOW_FAKE_IP_PROXY", "true")
    enabled_settings = Settings(_env_file=None)
    assert enabled_settings.mineru_allow_fake_ip_proxy is True


def test_compose_and_env_example_default_fake_ip_false() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8"))
    gw_env = compose["services"]["gateway"]["environment"]
    assert gw_env["MINERU_ALLOW_FAKE_IP_PROXY"] == "${MINERU_ALLOW_FAKE_IP_PROXY:-false}"

    env_lines = [
        line.strip()
        for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    ]
    assert "MINERU_ALLOW_FAKE_IP_PROXY=false" in env_lines


@pytest.mark.parametrize("bad_value", ["false", "0", "true", 1, 0, None])
def test_mineru_allow_fake_ip_proxy_requires_strict_bool(
    tmp_path: Path,
    bad_value: Any,
) -> None:
    with pytest.raises(MinerUConfigError, match="boolean"):
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            allow_fake_ip_proxy=bad_value,
        )


def test_mineru_fake_ip_rejected_by_default(tmp_path: Path) -> None:
    url = "https://cdn-mineru.openxlab.org.cn/result.zip"
    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            dns_resolver=_fake_dns("198.18.0.123"),
        ) as client,
        pytest.raises(MinerUExtractionError, match="disallowed IP"),
    ):
        client._validate_download_url(url)


@pytest.mark.parametrize("fake_ip", ["198.18.0.1", "198.18.0.123", "198.19.255.254"])
def test_mineru_fake_ip_allowed_only_with_opt_in_https_allowlisted_hostname(
    tmp_path: Path,
    fake_ip: str,
) -> None:
    url = "https://cdn-mineru.openxlab.org.cn/result.zip"
    with MinerUClient(
        tmp_path,
        api_key="test-key",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        dns_resolver=_fake_dns(fake_ip),
        allow_fake_ip_proxy=True,
    ) as client:
        assert client._validate_download_url(url) == url


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://198.18.0.123/a.zip",
        "https://[::ffff:198.18.0.123]/a.zip",
        "https://0xc612007b/a.zip",
        "https://3323068539/a.zip",
        "https://0306.022.0.123/a.zip",
        "https://198.18.123/a.zip",
    ],
)
def test_mineru_fake_ip_opt_in_still_blocks_literal_and_obfuscated_ips(
    tmp_path: Path,
    bad_url: str,
) -> None:
    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            dns_resolver=_fake_dns("198.18.0.123"),
            allow_fake_ip_proxy=True,
        ) as client,
        pytest.raises(MinerUExtractionError, match="disallowed IP"),
    ):
        client._validate_download_url(bad_url)


def test_mineru_fake_ip_opt_in_still_blocks_non_allowlisted_host(tmp_path: Path) -> None:
    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            dns_resolver=_fake_dns("198.18.0.123"),
            allow_fake_ip_proxy=True,
        ) as client,
        pytest.raises(MinerUExtractionError, match="host is not allowed"),
    ):
        client._validate_download_url("https://evil.example.com/a.zip")


@pytest.mark.parametrize("allow_insecure", [False, True])
def test_mineru_fake_ip_opt_in_never_allows_plaintext_http(
    tmp_path: Path,
    allow_insecure: bool,
) -> None:
    url = "http://cdn-mineru.openxlab.org.cn/a.zip"
    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            dns_resolver=_fake_dns("198.18.0.123"),
            allow_insecure_download_urls=allow_insecure,
            allow_fake_ip_proxy=True,
        ) as client,
        pytest.raises(MinerUExtractionError),
    ):
        client._validate_download_url(url)


@pytest.mark.parametrize(
    "bad_ip",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "::1",
        "fc00::1",
        "fe80::1",
        "::ffff:198.18.0.123",
    ],
)
def test_mineru_fake_ip_opt_in_still_blocks_disallowed_ips_and_mapped_ipv6(
    tmp_path: Path,
    bad_ip: str,
) -> None:
    url = "https://cdn-mineru.openxlab.org.cn/a.zip"
    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            dns_resolver=_fake_dns(bad_ip),
            allow_fake_ip_proxy=True,
        ) as client,
        pytest.raises(MinerUExtractionError, match="disallowed IP"),
    ):
        client._validate_download_url(url)


@pytest.mark.parametrize(
    "ips",
    [
        ("198.18.0.123", "169.254.169.254"),
        ("169.254.169.254", "198.18.0.123"),
        ("198.18.0.123", "100.64.0.1"),
        ("198.18.0.123", "127.0.0.1"),
    ],
)
def test_mineru_fake_ip_opt_in_rejects_mixed_fake_and_disallowed_dns(
    tmp_path: Path,
    ips: tuple[str, ...],
) -> None:
    url = "https://cdn-mineru.openxlab.org.cn/a.zip"
    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            dns_resolver=_fake_dns(*ips),
            allow_fake_ip_proxy=True,
        ) as client,
        pytest.raises(MinerUExtractionError, match="disallowed IP"),
    ):
        client._validate_download_url(url)


@pytest.mark.parametrize(
    ("target_url", "dns_map"),
    [
        (
            "https://198.18.0.123/a.zip",
            {"cdn-mineru.openxlab.org.cn": ("198.18.0.123",)},
        ),
        (
            "http://cdn-mineru.openxlab.org.cn/a.zip",
            {"cdn-mineru.openxlab.org.cn": ("198.18.0.123",)},
        ),
        (
            "https://evil.example.com/a.zip",
            {
                "cdn-mineru.openxlab.org.cn": ("198.18.0.123",),
                "evil.example.com": ("198.18.0.5",),
            },
        ),
        (
            "https://oss-target.aliyuncs.com/a.zip",
            {
                "cdn-mineru.openxlab.org.cn": ("198.18.0.123",),
                "oss-target.aliyuncs.com": ("169.254.169.254",),
            },
        ),
        (
            "https://oss-target.aliyuncs.com/a.zip",
            {
                "cdn-mineru.openxlab.org.cn": ("198.18.0.123",),
                "oss-target.aliyuncs.com": ("::ffff:198.18.0.123",),
            },
        ),
    ],
)
def test_mineru_download_zip_redirect_blocks_ssrf_variants(
    tmp_path: Path,
    target_url: str,
    dns_map: dict[str, tuple[str, ...]],
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn-mineru.openxlab.org.cn":
            return httpx.Response(302, headers={"Location": target_url})
        return httpx.Response(200, content=b"PK\x03\x04fake")

    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(_handler),
            dns_resolver=_host_map_dns(dns_map),
            allow_fake_ip_proxy=True,
        ) as client,
        pytest.raises(MinerUExtractionError),
    ):
        client._download_zip("https://cdn-mineru.openxlab.org.cn/start.zip")


def test_mineru_download_zip_redirect_allows_fake_ip_https_allowlist(
    tmp_path: Path,
) -> None:
    zip_bytes = b"PK\x03\x04fakezip"
    dns_map = {
        "cdn-mineru.openxlab.org.cn": ("198.18.0.123",),
        "oss-target.aliyuncs.com": ("198.18.0.5",),
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn-mineru.openxlab.org.cn":
            return httpx.Response(
                302,
                headers={"Location": "https://oss-target.aliyuncs.com/result.zip"},
            )
        assert request.url.host == "oss-target.aliyuncs.com"
        assert "authorization" not in request.headers
        return httpx.Response(200, content=zip_bytes)

    with MinerUClient(
        tmp_path,
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        dns_resolver=_host_map_dns(dns_map),
        allow_fake_ip_proxy=True,
    ) as client:
        assert client._download_zip("https://cdn-mineru.openxlab.org.cn/start.zip") == zip_bytes


def test_mineru_upload_pdf_fake_ip_allow_and_ssrf_blocks(tmp_path: Path) -> None:
    seen_headers: dict[str, str] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.clear()
        seen_headers.update(dict(request.headers))
        return httpx.Response(200)

    # Allowed allowlisted HTTPS hostname resolving to Fake-IP
    with MinerUClient(
        tmp_path,
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        dns_resolver=_fake_dns("198.18.0.55"),
        allow_fake_ip_proxy=True,
    ) as client:
        client._upload_pdf("https://oss.aliyuncs.com/upload.pdf", b"%PDF-1.4\n")
        assert "content-type" not in seen_headers
        assert "authorization" not in seen_headers

    # Blocked private DNS resolution
    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(_handler),
            dns_resolver=_fake_dns("10.0.0.1"),
            allow_fake_ip_proxy=True,
        ) as client,
        pytest.raises(MinerUExtractionError, match="disallowed IP"),
    ):
        client._upload_pdf("https://oss.aliyuncs.com/upload.pdf", b"%PDF-1.4\n")

    # Blocked literal Fake-IP URL
    with (
        MinerUClient(
            tmp_path,
            api_key="test-key",
            transport=httpx.MockTransport(_handler),
            dns_resolver=_fake_dns("198.18.0.55"),
            allow_fake_ip_proxy=True,
        ) as client,
        pytest.raises(MinerUExtractionError, match="disallowed IP"),
    ):
        client._upload_pdf("https://198.18.0.123/upload.pdf", b"%PDF-1.4\n")


@pytest.mark.parametrize("flag", [False, True])
def test_pipeline_forwards_mineru_allow_fake_ip_proxy(
    tmp_path: Path,
    flag: bool,
) -> None:
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%fake\n")
    captured: dict[str, Any] = {}

    class _DummyMinerU:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        def parse_pdf(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                payload=[],
                pdf_sha256="0" * 64,
                parser_fingerprint="vlm:00000000",
            )

        def close(self) -> None:
            return None

    class _DummyDashScope:
        def close(self) -> None:
            return None

    fake_settings = SimpleNamespace(
        parsed_cache_dir=tmp_path / "parsed",
        llm_cache_dir=tmp_path / "llm",
        mineru_api_key="test-mineru-key",
        mineru_api_base_url="https://mineru.net/api/v4",
        mineru_allow_fake_ip_proxy=flag,
        dashscope_api_key="test-ds-key",
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
    )
    sentinel_result = SimpleNamespace(doc_id="doc_test")
    with (
        patch("polymer_kb.ingestion.pipeline.get_settings", return_value=fake_settings),
        patch("polymer_kb.ingestion.pipeline.MinerUClient", _DummyMinerU),
        patch("polymer_kb.ingestion.pipeline.ingest_mineru_payload", return_value=sentinel_result),
    ):
        result = ingest_pdf_file(
            conn=SimpleNamespace(),  # type: ignore[arg-type]
            pdf_path=pdf_path,
            dashscope_client=_DummyDashScope(),  # type: ignore[arg-type]
        )

    assert result is sentinel_result
    assert captured["allow_fake_ip_proxy"] is flag


@pytest.mark.parametrize("flag", [False, True])
def test_document_upload_forwards_mineru_allow_fake_ip_proxy(
    tmp_path: Path,
    flag: bool,
) -> None:
    cache_root = tmp_path / "parsed_cache"
    upload_dir = cache_root / "_uploads" / "job_w17"
    upload_dir.mkdir(parents=True)
    upload_path = upload_dir / "tds.pdf"
    upload_path.write_bytes(b"%PDF-1.4\n%fake\n")
    captured: dict[str, Any] = {}

    class _DummyMinerU:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def parse_pdf(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                payload=[{"type": "text", "page_idx": 0, "text": "hello"}],
                parser_fingerprint="vlm:12345678",
            )

    fake_settings = SimpleNamespace(
        parsed_cache_dir=cache_root,
        llm_cache_dir=tmp_path / "llm",
        mineru_api_key="test-mineru-key",
        mineru_api_base_url="https://mineru.net/api/v4",
        mineru_allow_fake_ip_proxy=flag,
        dashscope_api_key="",
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
        gateway_reject_pypdf_fallback=False,
    )
    fake_ingest_res = SimpleNamespace(
        doc_id="doc_w17",
        blocks_total=1,
        properties_inserted=0,
        outbox_parsed_chunk_count=1,
        outbox_property_card_count=0,
    )
    mgr = DocumentUploadJobManager(max_workers=1)
    mgr.create_job(
        job_id="job_w17",
        file_name="tds.pdf",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="public",
    )
    try:
        with (
            patch("polymer_kb.api.document_upload.get_settings", return_value=fake_settings),
            patch("polymer_kb.api.document_upload.MinerUClient", _DummyMinerU),
            patch("polymer_kb.api.document_upload._precheck_cross_tenant_conflict"),
            patch("polymer_kb.api.document_upload._service_connection") as mock_svc_conn,
            patch(
                "polymer_kb.api.document_upload.ingest_mineru_payload",
                return_value=fake_ingest_res,
            ),
        ):
            mock_svc_conn.return_value.__enter__.return_value = SimpleNamespace(
                autocommit=True,
                commit=lambda: None,
                rollback=lambda: None,
            )
            mock_svc_conn.return_value.__exit__.return_value = False
            _run_upload_pipeline(
                manager=mgr,
                service=SimpleNamespace(database_url=""),
                job_id="job_w17",
                upload_dir=upload_dir,
                upload_path=upload_path,
                cache_root=cache_root,
                file_name="tds.pdf",
                doc_type="TDS",
                polymer_family="PA66",
                scope_tag="public",
                title=None,
                manufacturer=None,
                sync=False,
            )
    finally:
        mgr.shutdown()

    assert captured["allow_fake_ip_proxy"] is flag


def test_eval_call_sites_forward_mineru_allow_fake_ip_proxy() -> None:
    stress_src = (ROOT / "eval" / "stress100.py").read_text(encoding="utf-8")
    freeze_src = (ROOT / "eval" / "corpus_freeze.py").read_text(encoding="utf-8")
    needle = 'getattr(settings, "mineru_allow_fake_ip_proxy", False) is True'
    assert stress_src.count(needle) == 2
    assert freeze_src.count(needle) == 1


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def fetchall(self) -> list[Any]:
        return self._rows


class _FakeConn:
    def __init__(
        self,
        probe_rows: list[Any],
        prop_rows: list[dict[str, Any]],
    ) -> None:
        self.probe_rows = probe_rows
        self.prop_rows = prop_rows
        self.queries: list[str] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, _params: Any = None) -> _FakeResult:
        self.queries.append(sql)
        if "SET default_transaction_read_only = on" in sql:
            return _FakeResult([])
        if "FROM raw_documents" in sql:
            return _FakeResult(
                [
                    {
                        "doc_id": "doc_tds_01",
                        "doc_type": "TDS",
                        "polymer_family": "PA66",
                        "manufacturer": "Acme",
                        "scope_tag": "public",
                        "file_name": "tds.pdf",
                        "parse_status": "ready_for_index",
                        "is_latest_revision": True,
                    }
                ]
            )
        if "FROM parsed_blocks" in sql:
            return _FakeResult([])
        if "pg_catalog.pg_attribute" in sql:
            return _FakeResult(self.probe_rows)
        if "FROM material_properties mp" in sql:
            return _FakeResult(self.prop_rows)
        raise AssertionError(f"Unexpected SQL: {sql}")


@pytest.mark.parametrize(
    ("row_factory_mode", "present_cols", "expected_present", "expected_null"),
    [
        (
            "dict",
            ["condition_load_kg", "condition_direction"],
            ["mp.condition_extra_json", "mp.condition_load_kg", "mp.condition_direction"],
            [],
        ),
        (
            "tuple",
            ["condition_load_kg", "condition_direction"],
            ["mp.condition_extra_json", "mp.condition_load_kg", "mp.condition_direction"],
            [],
        ),
        (
            "dict",
            ["condition_load_kg"],
            ["mp.condition_extra_json", "mp.condition_load_kg"],
            ["NULL AS condition_direction"],
        ),
        (
            "dict",
            [],
            ["mp.condition_extra_json"],
            ["NULL AS condition_load_kg", "NULL AS condition_direction"],
        ),
    ],
)
def test_rebuild_v2_index_probes_pg_attribute_and_projects_009_columns(
    row_factory_mode: str,
    present_cols: list[str],
    expected_present: list[str],
    expected_null: list[str],
) -> None:
    mod = _load_rebuild_module()
    raw_probe: list[Any]
    if row_factory_mode == "dict":
        raw_probe = [{"attname": c} for c in present_cols] + [
            {"attname": "condition_load_kg; DROP TABLE material_properties"},
            {"attname": "evil_col"},
            {"attname": 123},
        ]
    else:
        raw_probe = [(c,) for c in present_cols] + [
            ("condition_load_kg; DROP TABLE material_properties",),
            ("evil_col",),
            (123,),
        ]

    sample_rows = [
        {
            "prop_id": "p_mfr",
            "doc_id": "doc_tds_01",
            "block_id": "b1",
            "grade_id": "g_pa66_01",
            "property_category": "processing",
            "property_name_std": "melt_flow_rate",
            "value_role": "typical",
            "raw_value_str": "12",
            "raw_unit": "g/10min",
            "value_relation": "eq",
            "si_lower": 12.0,
            "si_upper": 12.0,
            "si_unit": "g/10min",
            "enum_value_std": None,
            "test_standard_raw": "ISO 1133",
            "test_standard_family": "ISO",
            "specimen_code": None,
            "condition_state": "dry",
            "condition_temp_c": 275.0,
            "condition_humidity_pct": None,
            "condition_load_mpa": None,
            "condition_thickness_mm": None,
            "condition_frequency_hz": None,
            "condition_load_kg": 2.16 if "condition_load_kg" in present_cols else None,
            "condition_direction": "MD" if "condition_direction" in present_cols else None,
            # Deliberately None so test proves 009 columns themselves drive card rendering.
            "condition_extra_json": None,
            "evidence_page": 1,
            "trust_level": "table_verified",
            "review_status": "auto_approved",
            "conflict_group_id": None,
            "is_latest_revision": True,
            "canonical_grade": "AcmePA 66-100",
            "grade_polymer_family": "PA66",
            "grade_manufacturer": "Acme",
        }
    ]
    fake_conn = _FakeConn(raw_probe, sample_rows)
    with (
        patch.object(mod.psycopg, "connect", return_value=fake_conn),
        patch.object(mod, "load_approved_alias_registry", return_value={}),
    ):
        docs_by_id, _blocks, grouped_props, aliases = mod._load_stress100_snapshot(
            "postgresql://fake/test"
        )

    assert any("SET default_transaction_read_only = on" in q for q in fake_conn.queries)
    probe_sql = next(q for q in fake_conn.queries if "pg_catalog.pg_attribute" in q)
    assert "to_regclass('material_properties')" in probe_sql
    assert "current_schema()" not in probe_sql
    assert "information_schema.columns" not in probe_sql

    prop_sql = next(q for q in fake_conn.queries if "FROM material_properties mp" in q)
    assert "DROP TABLE" not in prop_sql
    assert "evil_col" not in prop_sql
    for token in expected_present:
        assert token in prop_sql
    for token in expected_null:
        assert token in prop_sql

    rows = grouped_props[("g_pa66_01", "doc_tds_01")]
    cards = build_v2_property_card_chunks(
        rows,
        grade_id="g_pa66_01",
        canonical_grade="AcmePA 66-100",
        doc_id="doc_tds_01",
        polymer_family=docs_by_id["doc_tds_01"]["polymer_family"],
        doc_type="TDS",
        manufacturer="Acme",
        scope_tag="public",
        alias_registry=aliases,
    )
    assert cards
    combined = "\n".join(c.body_text for c in cards)
    if "condition_load_kg" in present_cols:
        assert "load=2.16 kg" in combined
    else:
        assert "load=2.16 kg" not in combined
    if "condition_direction" in present_cols:
        assert "dir=MD" in combined
    else:
        assert "dir=MD" not in combined
