"""Offline tests for W12-03 Slice 1: hashed API keys, OIDC/JWT, and weak-password guard."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import polymer_kb.cli as cli_mod
from polymer_kb.api import auth as auth_mod
from polymer_kb.api.auth import (
    ANONYMOUS_PRINCIPAL,
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    OIDCConfig,
    hash_api_key,
    validate_public_bind_policy,
    verify_api_key_hash,
    verify_jwt_token,
)
from polymer_kb.config import Settings, get_settings


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_to_b64url(value: int) -> str:
    length = (value.bit_length() + 7) // 8
    return _b64url(value.to_bytes(length, "big"))


def _make_hs256_jwt(
    payload: dict[str, Any],
    secret: str,
    *,
    header: dict[str, Any] | None = None,
) -> str:
    hdr = header if header is not None else {"alg": "HS256", "typ": "JWT"}
    h_b64 = _b64url(json.dumps(hdr, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def _rsa_private_key(bits: int = 2048, exponent: int = 65537) -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=exponent, key_size=bits)


def _rsa_public_jwk(key: rsa.RSAPrivateKey, *, kid: str = "k1") -> dict[str, Any]:
    nums = key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": kid,
        "n": _int_to_b64url(nums.n),
        "e": _int_to_b64url(nums.e),
    }


def _make_rs256_jwt(
    payload: dict[str, Any],
    private_key: rsa.RSAPrivateKey,
    *,
    kid: str | None = "k1",
    header: dict[str, Any] | None = None,
) -> str:
    if header is None:
        hdr: dict[str, Any] = {"alg": "RS256", "typ": "JWT"}
        if kid is not None:
            hdr["kid"] = kid
    else:
        hdr = header
    h_b64 = _b64url(json.dumps(hdr, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def _settings(**overrides: Any) -> SimpleNamespace:
    defaults: dict[str, Any] = {
        "gateway_auth_mode": "api_key",
        "gateway_api_keys_json": "",
        "gateway_api_keys_file": None,
        "gateway_oidc_issuer": "",
        "gateway_oidc_audience": "",
        "gateway_oidc_hs256_secret": "",
        "gateway_oidc_jwks_json": "",
        "gateway_oidc_jwks_file": None,
        "gateway_oidc_jwks_url": "",
        "gateway_oidc_role_claim": "role",
        "gateway_oidc_scopes_claim": "scopes",
        "gateway_oidc_default_role": "reader",
        "gateway_oidc_leeway_s": 60,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _integer_cbrt_ceil(value: int) -> int:
    lo = 0
    hi = 1 << ((value.bit_length() + 2) // 3)
    while lo < hi:
        mid = (lo + hi) // 2
        if mid * mid * mid < value:
            lo = mid + 1
        else:
            hi = mid
    return lo


class TestApiKeyHashingAndLifecycle:
    def test_auth_module_has_zero_cryptography_dependency(self) -> None:
        source = Path(auth_mod.__file__).read_text(encoding="utf-8")
        assert "import cryptography" not in source
        assert "from cryptography" not in source

    def test_pbkdf2_and_sha256_hashing_and_verification(self) -> None:
        h1 = hash_api_key("pk-enterprise-secret")
        h2 = hash_api_key("pk-enterprise-secret")
        assert h1.startswith("pbkdf2_sha256$200000$")
        assert len(h1.split("$")) == 4
        assert h1 != h2  # random 16-byte salt
        assert verify_api_key_hash("pk-enterprise-secret", h1) is True
        assert verify_api_key_hash("pk-enterprise-secret", h2) is True
        assert verify_api_key_hash("pk-wrong-secret", h1) is False

        det = hash_api_key(
            "pk-fixed",
            algorithm="pbkdf2_sha256",
            iterations=100_000,
            salt=b"0123456789abcdef",
        )
        assert verify_api_key_hash("pk-fixed", det) is True

        sha = hash_api_key("pk-sha-secret", algorithm="sha256")
        assert sha.startswith("sha256$")
        assert len(sha.split("$")[1]) == 64
        assert verify_api_key_hash("pk-sha-secret", sha) is True
        assert verify_api_key_hash("pk-sha-wrong", sha) is False
        assert verify_api_key_hash("pk-sha-secret", sha.upper().replace("SHA256$", "sha256$"))

    def test_hash_api_key_rejects_invalid_inputs(self) -> None:
        for bad in ("", "   ", "bad\x00key"):
            with pytest.raises(ValueError):
                hash_api_key(bad)
        with pytest.raises(ValueError):
            hash_api_key("pk-1", iterations=99_999)
        with pytest.raises(ValueError):
            hash_api_key("pk-1", iterations=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            hash_api_key("pk-1", salt=b"")
        with pytest.raises(ValueError):
            hash_api_key("pk-1", salt=b"short-salt-15b!")
        with pytest.raises(ValueError):
            hash_api_key("pk-1", iterations=2_000_001)
        with pytest.raises(ValueError):
            hash_api_key("pk-1", algorithm="md5")  # type: ignore[arg-type]

    def test_verify_api_key_hash_never_raises_on_malformed_inputs(self) -> None:
        cases = [
            ("pk-1", ""),
            ("", hash_api_key("pk-1", algorithm="sha256")),
            ("pk-1", "md5$abc"),
            ("pk-1", "pbkdf2_sha256$notanint$aa$bb"),
            ("pk-1", "pbkdf2_sha256$1000$aa$bb"),
            ("pk-1", "pbkdf2_sha256$100000$!!!$bb"),
            ("pk-1", "pbkdf2_sha256$100000$YQ$YQ"),  # wrong digest length
            ("pk-1", "sha256$not-hex"),
            ("pk-1", "sha256$abcd"),
            (None, "sha256$" + "0" * 64),
            ("pk-1", None),
            ("pk\x001", hash_api_key("pk-1", algorithm="sha256")),
        ]
        for plaintext, encoded in cases:
            assert verify_api_key_hash(plaintext, encoded) is False  # type: ignore[arg-type]

    def test_auth_principal_backwards_compat_and_defaults(self) -> None:
        p = AuthPrincipal("legacy_user", "reviewer", frozenset({"public"}), True)
        assert p.caller_id == "legacy_user"
        assert p.key_id is None
        assert p.auth_method == "api_key"
        assert ANONYMOUS_PRINCIPAL.auth_method == "none"

    def test_hashed_keys_rotation_expiry_revocation_and_pass_the_hash_blocked(self) -> None:
        now_dt = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        now_ts = now_dt.timestamp()
        old_hash = hash_api_key("pk-rot-old", iterations=100_000)
        new_hash = hash_api_key("pk-rot-new", algorithm="sha256")
        expired_hash = hash_api_key("pk-expired", algorithm="sha256")
        revoked_hash = hash_api_key("pk-revoked", algorithm="sha256")

        policy = AuthPolicy.from_settings(
            _settings(
                gateway_api_keys_json=json.dumps(
                    [
                        {
                            "key_hash": old_hash,
                            "key_id": "rot-v1",
                            "caller_id": "lab_svc",
                            "role": "reviewer",
                            "allowed_scopes": ["project:alpha"],
                            "expires_at": (now_dt + timedelta(hours=1)).isoformat(),
                        },
                        {
                            "api_key_hash": new_hash,
                            "key_id": "rot-v2",
                            "caller_id": "lab_svc",
                            "role": "reviewer",
                            "allowed_scopes": ["project:alpha"],
                            "revoked": False,
                        },
                        {
                            "key_hash": expired_hash,
                            "key_id": "exp-v1",
                            "caller_id": "exp_svc",
                            "expires_at": "2026-06-01T12:00:00",  # naive -> UTC, == now -> expired
                        },
                        {
                            "key_hash": revoked_hash,
                            "key_id": "rev-v1",
                            "caller_id": "rev_svc",
                            "revoked": True,
                        },
                    ]
                )
            )
        )

        # Hashed keys must never be stored in plaintext principals_by_key mapping.
        assert dict(policy.principals_by_key) == {}

        # Smooth rotation: both active keys for same caller_id succeed.
        p_old = policy.authenticate_headers({"X-API-Key": "pk-rot-old"}, now=now_ts)
        p_new = policy.authenticate_headers({"Authorization": "Bearer pk-rot-new"}, now=now_ts)
        assert p_old.caller_id == p_new.caller_id == "lab_svc"
        assert p_old.key_id == "rot-v1"
        assert p_new.key_id == "rot-v2"
        assert p_old.auth_method == p_new.auth_method == "api_key"

        # Expired, revoked, unknown, and Pass-the-Hash all fail identically with generic 401.
        messages: set[str] = set()
        for bad_tok in ("pk-expired", "pk-revoked", "pk-unknown", new_hash):
            with pytest.raises(GatewayAuthError) as exc_info:
                policy.authenticate_headers({"Authorization": f"Bearer {bad_tok}"}, now=now_ts)
            assert exc_info.value.status_code == 401
            assert exc_info.value.code == "UNAUTHORIZED"
            messages.add(exc_info.value.message)
        assert len(messages) == 1

    def test_parse_key_entry_rejects_ambiguous_or_malformed_lifecycle_fields(self) -> None:
        valid_hash = hash_api_key("pk-ok", algorithm="sha256")
        sha_upper = hash_api_key("pk-sha-dup", algorithm="sha256")
        sha_upper_case = f"sha256${sha_upper.split('$', 1)[1].upper()}"
        bad_payloads = [
            [{"key": "pk-1", "key_hash": valid_hash, "caller_id": "a"}],
            [{"key_hash": "bad$hash", "caller_id": "a"}],
            [{"key_hash": valid_hash, "caller_id": "a"}, {"key_hash": valid_hash, "caller_id": "b"}],
            [{"key_hash": sha_upper, "caller_id": "a"}, {"key_hash": sha_upper_case, "caller_id": "b"}],
            [{"key_hash": valid_hash, "caller_id": "a", "revoked": "yes"}],
            [{"key_hash": valid_hash, "caller_id": "a", "expires_at": "not-a-date"}],
            [{"key_hash": valid_hash, "caller_id": "a", "key_id": "  "}],
        ]
        for payload in bad_payloads:
            with pytest.raises(ValueError):
                AuthPolicy.from_settings(_settings(gateway_api_keys_json=json.dumps(payload)))

    def test_revocation_wins_and_oidc_skips_pbkdf2_scan(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        now = 1_750_000_000.0
        secret = "strong-oidc-hs256-secret-value-0123456789"
        # Same plaintext key registered twice: one revoked (hash), one active (plaintext).
        revoked_hash = hash_api_key("pk-dual-key", iterations=100_000)
        policy = AuthPolicy.from_settings(
            _settings(
                gateway_api_keys_json=json.dumps(
                    [
                        {
                            "key_hash": revoked_hash,
                            "key_id": "old-revoked",
                            "caller_id": "svc",
                            "revoked": True,
                        },
                        {
                            "key": "pk-dual-key",
                            "key_id": "new-plain",
                            "caller_id": "svc",
                            "revoked": False,
                        },
                    ]
                ),
                gateway_oidc_issuer="https://idp.example.net",
                gateway_oidc_audience="api",
                gateway_oidc_hs256_secret=secret,
            )
        )
        # Revocation on ANY matching record must win fail-closed.
        with pytest.raises(GatewayAuthError) as exc_info:
            policy.authenticate_headers({"X-API-Key": "pk-dual-key"}, now=now)
        assert exc_info.value.status_code == 401

        # Oversized API key rejected immediately before scanning.
        pbkdf2_calls = 0
        orig_verify = auth_mod.verify_api_key_hash

        def spy_verify(plaintext: str, encoded: str) -> bool:
            nonlocal pbkdf2_calls
            pbkdf2_calls += 1
            return orig_verify(plaintext, encoded)

        monkeypatch.setattr(auth_mod, "verify_api_key_hash", spy_verify)
        with pytest.raises(GatewayAuthError):
            policy.authenticate_headers({"X-API-Key": "A" * 17_000}, now=now)
        assert pbkdf2_calls == 0

        # Valid JWT Bearer token skips PBKDF2 scan completely.
        tok = _make_hs256_jwt(
            {
                "iss": "https://idp.example.net",
                "aud": "api",
                "sub": "oidc-fast",
                "exp": int(now) + 120,
                "scopes": ["public"],
            },
            secret,
        )
        p = policy.authenticate_headers({"Authorization": f"Bearer {tok}"}, now=now)
        assert p.auth_method == "oidc"
        assert pbkdf2_calls == 0

        # Short-salt PBKDF2 hash rejected at verification time.
        short_salt_b64 = _b64url(b"short123")
        dk_b64 = _b64url(b"\x00" * 32)
        assert verify_api_key_hash("pk-1", f"pbkdf2_sha256$100000${short_salt_b64}${dk_b64}") is False

    def test_named_dict_supports_key_hash(self) -> None:
        h = hash_api_key("pk-named", algorithm="sha256")
        policy = AuthPolicy.from_settings(
            _settings(
                gateway_api_keys_json=json.dumps(
                    {"alice": {"key_hash": h, "key_id": "alice-1", "allowed_scopes": ["public"]}}
                )
            )
        )
        principal = policy.authenticate_headers({"X-API-Key": "pk-named"})
        assert principal.caller_id == "alice"
        assert principal.key_id == "alice-1"


class TestOIDCAndJWTVerification:
    def test_hs256_valid_and_security_rejections(self) -> None:
        now = 1_750_000_000.0
        secret = "super-strong-hs256-test-secret-value-012345"
        cfg = OIDCConfig(
            issuer="https://idp.example.com",
            audience="polymer-kb",
            hs256_secret=secret,
            role_claim="realm_access.roles",
            scopes_claim="scope",
            leeway_s=30,
        )
        token = _make_hs256_jwt(
            {
                "iss": "https://idp.example.com",
                "aud": ["other", "polymer-kb"],
                "sub": "user-42",
                "exp": int(now) + 300,
                "nbf": int(now) - 10,
                "realm_access": {"roles": ["offline_access", "reader", "reviewer"]},
                "scope": "public project:alpha",
            },
            secret,
            header={"alg": "HS256", "typ": "JWT", "kid": "hs-1"},
        )
        principal = verify_jwt_token(token, cfg, now=now)
        assert principal.caller_id == "user-42"
        assert principal.role == "reviewer"
        assert principal.allowed_scopes == frozenset({"public", "project:alpha"})
        assert principal.authenticated is True
        assert principal.auth_method == "oidc"
        assert principal.key_id == "hs-1"

        # Wrong secret
        with pytest.raises(GatewayAuthError) as exc:
            verify_jwt_token(
                _make_hs256_jwt(
                    {
                        "iss": cfg.issuer,
                        "aud": cfg.audience,
                        "sub": "u",
                        "exp": int(now) + 60,
                        "scope": "public",
                    },
                    "wrong-secret",
                ),
                cfg,
                now=now,
            )
        assert exc.value.status_code == 401

        # alg=none / unsupported algorithms
        for bad_alg in ("none", "NONE", "HS384", "HS512", "ES256"):
            h_b64 = _b64url(json.dumps({"alg": bad_alg, "typ": "JWT"}).encode("utf-8"))
            p_b64 = _b64url(
                json.dumps(
                    {
                        "iss": cfg.issuer,
                        "aud": cfg.audience,
                        "sub": "attacker",
                        "exp": int(now) + 3600,
                        "scope": "*",
                    }
                ).encode("utf-8")
            )
            forged = f"{h_b64}.{p_b64}." if bad_alg.lower() == "none" else f"{h_b64}.{p_b64}.AAAA"
            with pytest.raises(GatewayAuthError):
                verify_jwt_token(forged, cfg, now=now)

        # Oversized token (> 16 KiB)
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(token + ("A" * 17_000), cfg, now=now)

        # Missing/bad claims
        bad_payloads = [
            {"iss": cfg.issuer, "aud": "polymer-kb", "sub": "u", "scope": "public"},  # missing exp
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "u",
                "exp": int(now) - 31,
                "scope": "public",
            },  # expired past leeway
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "u",
                "exp": True,
                "scope": "public",
            },  # bool exp
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "u",
                "exp": int(now) + 60,
                "nbf": int(now) + 31,
                "scope": "public",
            },  # nbf in future beyond leeway
            {
                "iss": "https://evil.example.com",
                "aud": "polymer-kb",
                "sub": "u",
                "exp": int(now) + 60,
                "scope": "public",
            },  # wrong iss
            {
                "iss": cfg.issuer,
                "aud": "wrong-aud",
                "sub": "u",
                "exp": int(now) + 60,
                "scope": "public",
            },  # wrong aud
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "   ",
                "exp": int(now) + 60,
                "scope": "public",
            },  # empty sub
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "u",
                "exp": int(now) + 60,
                "realm_access": {"roles": "superadmin"},
                "scope": "public",
            },  # unknown scalar role
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "u",
                "exp": int(now) + 60,
                "realm_access": {"roles": ["unknown_only"]},
                "scope": "public",
            },  # all-unknown role list
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "u",
                "exp": int(now) + 60,
                "scope": "",
            },  # empty scope
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "u",
                "exp": int(now) + 60,
                "scope": "public\x00evil",
            },  # NUL byte in scope
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "u",
                "exp": int(now) + 60,
            },  # missing scope
        ]
        for bp in bad_payloads:
            with pytest.raises(GatewayAuthError):
                verify_jwt_token(_make_hs256_jwt(bp, secret), cfg, now=now)

        # Missing role claim falls back to default_role; comma-separated scopes work.
        minimal_tok = _make_hs256_jwt(
            {
                "iss": cfg.issuer,
                "aud": "polymer-kb",
                "sub": "default-user",
                "exp": int(now) + 60,
                "scope": "public,project:beta",
            },
            secret,
        )
        p_min = verify_jwt_token(minimal_tok, cfg, now=now)
        assert p_min.role == "reader"
        assert p_min.allowed_scopes == frozenset({"public", "project:beta"})

    def test_rs256_real_2048bit_verify_tamper_and_weak_key_rejection(self, tmp_path: Path) -> None:
        now = 1_750_000_000.0
        priv = _rsa_private_key(bits=2048)
        jwks = {"keys": [_rsa_public_jwk(priv, kid="rsa-1")]}
        jwks_file = tmp_path / "jwks.json"
        jwks_file.write_text(json.dumps(jwks), encoding="utf-8")

        base_payload = {
            "iss": "https://auth.polymer.example",
            "aud": "polymer-gateway",
            "sub": "chemist-7",
            "exp": int(now) + 600,
            "role": "admin",
            "scopes": ["public", "project:pa66"],
        }
        token = _make_rs256_jwt(base_payload, priv, kid="rsa-1")

        # Verify via jwks_json and jwks_file
        for cfg in (
            OIDCConfig(
                issuer="https://auth.polymer.example",
                audience="polymer-gateway",
                jwks_json=json.dumps(jwks),
            ),
            OIDCConfig(
                issuer="https://auth.polymer.example",
                audience="polymer-gateway",
                jwks_file=jwks_file,
            ),
        ):
            principal = verify_jwt_token(token, cfg, now=now)
            assert principal.caller_id == "chemist-7"
            assert principal.role == "admin"
            assert principal.key_id == "rsa-1"
            assert principal.auth_method == "oidc"

        cfg_json = OIDCConfig(
            issuer="https://auth.polymer.example",
            audience="polymer-gateway",
            jwks_json=json.dumps(jwks),
        )

        # Tampered payload rejected
        parts = token.split(".")
        tampered_payload = dict(base_payload, role="reader", sub="attacker")
        tampered_tok = (
            f"{parts[0]}.{_b64url(json.dumps(tampered_payload).encode('utf-8'))}.{parts[2]}"
        )
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(tampered_tok, cfg_json, now=now)

        # Tampered signature rejected
        sig_bytes = bytearray(base64.urlsafe_b64decode(parts[2] + "=" * ((4 - len(parts[2]) % 4) % 4)))
        sig_bytes[-1] ^= 0x01
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(f"{parts[0]}.{parts[1]}.{_b64url(bytes(sig_bytes))}", cfg_json, now=now)

        # Algorithm confusion (HS256 against RS256-only config) rejected
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(_make_hs256_jwt(base_payload, json.dumps(jwks)), cfg_json, now=now)

        # Weak 1024-bit RSA key rejected
        weak_priv = _rsa_private_key(bits=1024)
        weak_cfg = OIDCConfig(
            issuer="https://auth.polymer.example",
            audience="polymer-gateway",
            jwks_json=json.dumps({"keys": [_rsa_public_jwk(weak_priv, kid="weak-1")]}),
        )
        weak_tok = _make_rs256_jwt(base_payload, weak_priv, kid="weak-1")
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(weak_tok, weak_cfg, now=now)

    def test_rs256_bleichenbacher_malformed_padding_rejected(self) -> None:
        now = 1_750_000_000.0
        # Use e=3 2048-bit key to construct a classic Bleichenbacher trailing-garbage forgery.
        priv = _rsa_private_key(bits=2048, exponent=3)
        jwk = _rsa_public_jwk(priv, kid="e3-key")
        n = priv.public_key().public_numbers().n
        k = (n.bit_length() + 7) // 8

        payload = {
            "iss": "https://auth.polymer.example",
            "aud": "polymer-gateway",
            "sub": "forger",
            "exp": int(now) + 600,
            "scopes": ["*"],
        }
        hdr = {"alg": "RS256", "typ": "JWT", "kid": "e3-key"}
        h_b64 = _b64url(json.dumps(hdr, separators=(",", ":")).encode("utf-8"))
        p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")

        digest = hashlib.sha256(signing_input).digest()
        digest_info = auth_mod._SHA256_DIGEST_INFO_PREFIX + digest
        # Short 0xFF padding + valid DigestInfo + trailing garbage bytes
        prefix = b"\x00\x01" + (b"\xff" * 8) + b"\x00" + digest_info
        target = int.from_bytes(prefix + (b"\x00" * (k - len(prefix))), "big")
        forged_sig_int = _integer_cbrt_ceil(target)
        forged_em = pow(forged_sig_int, 3, n).to_bytes(k, "big")
        # Sanity: crafted signature genuinely starts with Bleichenbacher-style prefix!
        assert forged_em.startswith(prefix)
        assert forged_em != (
            b"\x00\x01" + (b"\xff" * (k - len(digest_info) - 3)) + b"\x00" + digest_info
        )

        forged_tok = f"{h_b64}.{p_b64}.{_b64url(forged_sig_int.to_bytes(k, 'big'))}"
        cfg = OIDCConfig(
            issuer="https://auth.polymer.example",
            audience="polymer-gateway",
            jwks_json=json.dumps({"keys": [jwk]}),
        )
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(forged_tok, cfg, now=now)

    def test_jwks_url_cache_cooldown_and_scheme_guard(self) -> None:
        now = 1_750_000_000.0
        priv1 = _rsa_private_key(bits=2048)
        priv2 = _rsa_private_key(bits=2048)
        state = {"calls": 0, "keys": [_rsa_public_jwk(priv1, kid="k1")]}

        def fetcher(_url: str) -> dict[str, Any]:
            state["calls"] += 1
            return {"keys": list(state["keys"])}

        cfg = OIDCConfig(
            issuer="https://idp.example.org",
            audience="gw",
            jwks_url="https://idp.example.org/.well-known/jwks.json",
            jwks_cache_ttl_s=300.0,
        )
        p1_payload = {
            "iss": cfg.issuer,
            "aud": "gw",
            "sub": "u1",
            "exp": int(now) + 300,
            "scopes": ["public"],
        }
        tok1 = _make_rs256_jwt(p1_payload, priv1, kid="k1")
        tok2 = _make_rs256_jwt(p1_payload, priv2, kid="k2")

        assert verify_jwt_token(tok1, cfg, now=now, jwks_fetcher=fetcher).key_id == "k1"
        assert state["calls"] == 1
        # Cached hit within TTL
        assert verify_jwt_token(tok1, cfg, now=now + 5, jwks_fetcher=fetcher).key_id == "k1"
        assert state["calls"] == 1

        # Rotate key on IdP; within 10s cooldown refresh is suppressed
        state["keys"].append(_rsa_public_jwk(priv2, kid="k2"))
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(tok2, cfg, now=now + 5, jwks_fetcher=fetcher)
        assert state["calls"] == 1

        # After 10s cooldown, kid miss refreshes JWKS and succeeds
        assert verify_jwt_token(tok2, cfg, now=now + 11, jwks_fetcher=fetcher).key_id == "k2"
        assert state["calls"] == 2

        # Non-loopback http:// JWKS URL rejected by default
        http_cfg = OIDCConfig(
            issuer="https://idp.example.org",
            audience="gw",
            jwks_url="http://idp.example.org/jwks.json",
        )
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(tok1, http_cfg, now=now, jwks_fetcher=fetcher)

        # Loopback http:// allowed
        loopback_cfg = OIDCConfig(
            issuer="https://idp.example.org",
            audience="gw",
            jwks_url="http://127.0.0.1:9000/jwks.json",
        )
        assert verify_jwt_token(tok1, loopback_cfg, now=now, jwks_fetcher=fetcher).key_id == "k1"

    def test_auth_policy_oidc_only_and_bearer_source_rule(self) -> None:
        now = 1_750_000_000.0
        secret = "oidc-only-secret-xyz-1234567890-abcdef"
        policy = AuthPolicy.from_settings(
            _settings(
                gateway_oidc_issuer="https://idp.example.net",
                gateway_oidc_audience="api",
                gateway_oidc_hs256_secret=secret,
            )
        )
        tok = _make_hs256_jwt(
            {
                "iss": "https://idp.example.net",
                "aud": "api",
                "sub": "oidc-bot",
                "exp": int(now) + 120,
                "role": "reader",
                "scopes": ["public"],
            },
            secret,
        )
        # Valid Authorization: Bearer <jwt> succeeds with zero static API keys configured.
        principal = policy.authenticate_headers({"Authorization": f"Bearer {tok}"}, now=now)
        assert principal.caller_id == "oidc-bot"
        assert principal.auth_method == "oidc"

        # JWT passed solely via X-API-Key must NOT be accepted as OIDC Bearer token.
        with pytest.raises(GatewayAuthError):
            policy.authenticate_headers({"X-API-Key": tok}, now=now)

    def test_review_hardening_crit_aud_secret_keyops_dupjson_and_wildcards(self) -> None:
        now = 1_750_000_000.0
        secret = "review-hardening-hs256-secret-0123456789"

        # [M3] audience mandatory by default; blank/short hs256_secret rejected.
        with pytest.raises(ValueError, match="audience"):
            OIDCConfig(issuer="https://idp.example.com", hs256_secret=secret)
        with pytest.raises(ValueError, match="hs256_secret"):
            OIDCConfig(issuer="https://idp.example.com", audience="gw", hs256_secret="   ")
        with pytest.raises(ValueError, match="hs256_secret"):
            OIDCConfig(issuer="https://idp.example.com", audience="gw", hs256_secret="too-short")

        cfg = OIDCConfig(
            issuer="https://idp.example.com",
            audience="gw",
            hs256_secret=secret,
        )
        # [M2] crit header unconditionally rejected.
        crit_tok = _make_hs256_jwt(
            {
                "iss": cfg.issuer,
                "aud": "gw",
                "sub": "u",
                "exp": int(now) + 60,
                "scopes": ["public"],
            },
            secret,
            header={"alg": "HS256", "typ": "JWT", "crit": ["exp"]},
        )
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(crit_tok, cfg, now=now)

        # [m1] Overflowing integer exp (10**400) returns 401 cleanly, never 500.
        huge_exp_tok = _make_hs256_jwt(
            {
                "iss": cfg.issuer,
                "aud": "gw",
                "sub": "u",
                "exp": 10**400,
                "scopes": ["public"],
            },
            secret,
        )
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(huge_exp_tok, cfg, now=now)

        # [m3] Wildcard scopes rejected unless allow_wildcard_scopes=True.
        for wc_scope in ("*", "project:*"):
            wc_tok = _make_hs256_jwt(
                {
                    "iss": cfg.issuer,
                    "aud": "gw",
                    "sub": "u",
                    "exp": int(now) + 60,
                    "scopes": [wc_scope],
                },
                secret,
            )
            with pytest.raises(GatewayAuthError):
                verify_jwt_token(wc_tok, cfg, now=now)
            wc_cfg = OIDCConfig(
                issuer="https://idp.example.com",
                audience="gw",
                hs256_secret=secret,
                allow_wildcard_scopes=True,
            )
            assert verify_jwt_token(wc_tok, wc_cfg, now=now).allowed_scopes == frozenset({wc_scope})

        # [m4] Duplicate JSON keys in JWT payload rejected.
        h_b64 = _b64url(b'{"alg":"HS256","typ":"JWT"}')
        dup_payload = (
            f'{{"iss":"{cfg.issuer}","aud":"gw","sub":"alice","sub":"admin",'
            f'"exp":{int(now) + 60},"scopes":["public"]}}'
        ).encode()
        p_b64 = _b64url(dup_payload)
        sig = hmac.new(secret.encode("utf-8"), f"{h_b64}.{p_b64}".encode("ascii"), hashlib.sha256).digest()
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(f"{h_b64}.{p_b64}.{_b64url(sig)}", cfg, now=now)

        # [M1] JWK key_ops validation (RFC 7517 §4.3).
        priv = _rsa_private_key(bits=2048)
        base_jwk = _rsa_public_jwk(priv, kid="ops-1")
        tok_rs = _make_rs256_jwt(
            {
                "iss": cfg.issuer,
                "aud": "gw",
                "sub": "ops-user",
                "exp": int(now) + 60,
                "scopes": ["public"],
            },
            priv,
            kid="ops-1",
        )
        ok_ops_cfg = OIDCConfig(
            issuer=cfg.issuer,
            audience="gw",
            jwks_json=json.dumps({"keys": [{**base_jwk, "key_ops": ["verify"]}]}),
        )
        assert verify_jwt_token(tok_rs, ok_ops_cfg, now=now).caller_id == "ops-user"
        for bad_ops in ([], "verify", ["encrypt"], ["verify", "decrypt"], ["sign"]):
            bad_cfg = OIDCConfig(
                issuer=cfg.issuer,
                audience="gw",
                jwks_json=json.dumps({"keys": [{**base_jwk, "key_ops": bad_ops}]}),
            )
            with pytest.raises(GatewayAuthError):
                verify_jwt_token(tok_rs, bad_cfg, now=now)

        # [m4] Explicit empty static jwks_json must NOT fall back to jwks_url.
        url_called = 0

        def never_call(_url: str) -> dict[str, Any]:
            nonlocal url_called
            url_called += 1
            return {"keys": [base_jwk]}

        empty_static_cfg = OIDCConfig(
            issuer=cfg.issuer,
            audience="gw",
            jwks_json='{"keys": []}',
            jwks_url="https://idp.example.com/.well-known/jwks.json",
        )
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(tok_rs, empty_static_cfg, now=now, jwks_fetcher=never_call)
        assert url_called == 0

    def test_jwks_fetcher_strict_200_size_cap_and_failure_backoff(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import httpx

        class _FakeStreamResp:
            def __init__(self, status_code: int, body: bytes, headers: dict[str, str] | None = None) -> None:
                self.status_code = status_code
                self._body = body
                self.headers = headers or {}

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

            def iter_bytes(self):
                yield self._body

        # 302 redirect rejected strictly.
        monkeypatch.setattr(
            httpx,
            "stream",
            lambda *_a, **_kw: _FakeStreamResp(302, b"{}", {"location": "https://evil"}),
        )
        with pytest.raises(ValueError, match="302"):
            auth_mod._default_jwks_fetcher("https://idp.example.com/jwks.json")

        # > 1 MiB response body rejected.
        oversized = b'{"keys":[]}' + (b" " * (1024 * 1024 + 10))
        monkeypatch.setattr(
            httpx,
            "stream",
            lambda *_a, **_kw: _FakeStreamResp(200, oversized),
        )
        with pytest.raises(ValueError, match="maximum allowed size"):
            auth_mod._default_jwks_fetcher("https://idp.example.com/jwks.json")

        # Failure backoff prevents hammering broken IdP within 10s cooldown.
        fail_calls = 0

        def failing_fetcher(_url: str) -> dict[str, Any]:
            nonlocal fail_calls
            fail_calls += 1
            raise RuntimeError("idp down")

        cfg = OIDCConfig(
            issuer="https://idp.example.com",
            audience="gw",
            jwks_url="https://idp.example.com/down-jwks.json",
        )
        priv = _rsa_private_key(bits=2048)
        tok = _make_rs256_jwt(
            {
                "iss": cfg.issuer,
                "aud": "gw",
                "sub": "u",
                "exp": 1_750_000_600,
                "scopes": ["public"],
            },
            priv,
            kid="k-down",
        )
        now = 1_750_000_000.0
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(tok, cfg, now=now, jwks_fetcher=failing_fetcher)
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(tok, cfg, now=now + 5, jwks_fetcher=failing_fetcher)
        assert fail_calls == 1
        with pytest.raises(GatewayAuthError):
            verify_jwt_token(tok, cfg, now=now + 11, jwks_fetcher=failing_fetcher)
        assert fail_calls == 2


class TestWeakPasswordGuardAndCli:
    @pytest.mark.parametrize(
        "weak_pw",
        [
            "",
            "polymer_local_dev",
            "postgres",
            "password",
            "admin",
            "minioadmin",
            "123456",
            "changeme",
        ],
    )
    def test_non_loopback_bind_rejects_weak_db_passwords(self, weak_pw: str) -> None:
        with pytest.raises(ValueError, match="weak database password") as exc_pg:
            validate_public_bind_policy(
                host="0.0.0.0",
                auth_mode="api_key",
                pg_password=weak_pw,
            )
        if weak_pw and weak_pw != "password":
            assert weak_pw not in str(exc_pg.value)

        url = f"postgresql://polymer:{weak_pw}@db.internal:5432/polymer_kb"
        with pytest.raises(ValueError, match="weak database password"):
            validate_public_bind_policy(
                host="0.0.0.0",
                auth_mode="api_key",
                database_url=url,
            )

        conninfo = f"host=db.internal port=5432 user=polymer password='{weak_pw}'"
        with pytest.raises(ValueError, match="weak database password"):
            validate_public_bind_policy(
                host="0.0.0.0",
                auth_mode="api_key",
                database_url=conninfo,
            )

    def test_strong_password_loopback_and_override_allowed(self) -> None:
        validate_public_bind_policy(
            host="0.0.0.0",
            auth_mode="api_key",
            pg_password="S7rong!Random_Prod_Password_2026",
            database_url="postgresql://polymer:S7rong%21Random_Prod_Password_2026@db:5432/kb",
        )
        validate_public_bind_policy(
            host="127.0.0.1",
            auth_mode="none",
            pg_password="polymer_local_dev",
        )
        validate_public_bind_policy(
            host="0.0.0.0",
            auth_mode="api_key",
            allow_insecure_public_bind=True,
            pg_password="polymer_local_dev",
        )

        # [M6] Malformed database_url and conninfo missing password= must fail closed.
        with pytest.raises(ValueError, match="Invalid database URL") as bad_url_exc:
            validate_public_bind_policy(
                host="0.0.0.0",
                auth_mode="api_key",
                database_url="postgresql://polymer:SuperSecretValue@db.internal:notaport/kb",
            )
        assert "SuperSecretValue" not in str(bad_url_exc.value)

        with pytest.raises(ValueError, match="weak database password"):
            validate_public_bind_policy(
                host="0.0.0.0",
                auth_mode="api_key",
                database_url="host=db.internal port=5432 user=polymer",
            )

    def test_cli_serve_and_mcp_enforce_weak_password_guard(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: Any,
    ) -> None:
        monkeypatch.setenv("GATEWAY_AUTH_MODE", "api_key")
        monkeypatch.setenv("GATEWAY_ALLOW_INSECURE_PUBLIC_BIND", "false")
        monkeypatch.setenv("PG_PASSWORD", "polymer_local_dev")
        get_settings.cache_clear()
        try:
            assert cli_mod.main(["serve", "--host", "0.0.0.0", "--auth-mode", "api_key"]) == 2
            assert "weak database password" in capsys.readouterr().err

            assert (
                cli_mod.main(
                    ["mcp", "--transport", "http", "--host", "0.0.0.0", "--auth-mode", "api_key"]
                )
                == 2
            )
            assert "weak database password" in capsys.readouterr().err

            from polymer_kb.mcp import server as mcp_server_mod

            assert (
                mcp_server_mod.main(
                    ["--transport", "http", "--host", "0.0.0.0", "--auth-mode", "api_key"]
                )
                == 2
            )
            assert "weak database password" in capsys.readouterr().err
        finally:
            get_settings.cache_clear()

    def test_cli_auth_hash_key_flag_and_stdin(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: Any,
    ) -> None:
        assert cli_mod.main(["auth", "hash-key", "--key", "pk-cli-test"]) == 0
        out_pbkdf2 = capsys.readouterr().out.strip()
        assert out_pbkdf2.startswith("pbkdf2_sha256$")
        assert verify_api_key_hash("pk-cli-test", out_pbkdf2) is True

        monkeypatch.setattr(sys, "stdin", StringIO("pk-stdin-secret\n"))
        assert cli_mod.main(["auth", "hash-key", "--algorithm", "sha256"]) == 0
        out_sha = capsys.readouterr().out.strip()
        assert out_sha.startswith("sha256$")
        assert verify_api_key_hash("pk-stdin-secret", out_sha) is True

        assert cli_mod.main(["auth", "hash-key", "--key", "   "]) == 2
        capsys.readouterr()

    def test_settings_oidc_defaults_and_blank_jwks_file(self) -> None:
        s = Settings(
            gateway_oidc_jwks_file="   ",
            gateway_oidc_default_role="",
            gateway_oidc_leeway_s="",
        )
        assert s.gateway_oidc_issuer == ""
        assert s.gateway_oidc_audience == ""
        assert s.gateway_oidc_jwks_file is None
        assert s.gateway_oidc_role_claim == "role"
        assert s.gateway_oidc_scopes_claim == "scopes"
        assert s.gateway_oidc_default_role == "reader"
        assert s.gateway_oidc_leeway_s == 60
