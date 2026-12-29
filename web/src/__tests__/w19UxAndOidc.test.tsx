import { StrictMode } from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiClient } from "../api/client";
import { CredentialModal } from "../components/CredentialModal";
import {
  COMMON_REASON_CODES,
  HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS,
  ReviewQueueTab,
  formatBatchFailureMessage,
  getBlockedHighRiskReason,
} from "../components/workbench/ReviewQueueTab";
import { PortalProvider, usePortal } from "../state/PortalContext";
import {
  OIDC_PKCE_STORAGE_KEY,
  base64UrlEncode,
  buildOidcAuthorizeUrl,
  computePkceCodeChallenge,
  consumeOidcCallbackParams,
  createOidcAuthorizationRequest,
  exchangeOidcAuthorizationCode,
  loadAndConsumeOidcTransaction,
  saveOidcTransaction,
} from "../utils/oidcPkce";

function makeFakeJwt(claims: Record<string, unknown>): string {
  const enc = (obj: Record<string, unknown>) =>
    base64UrlEncode(new TextEncoder().encode(JSON.stringify(obj)));
  return `${enc({ alg: "RS256", typ: "JWT" })}.${enc(claims)}.sig`;
}

const READY_PAYLOAD = {
  status: "ready",
  postgres_ok: true,
  index_ok: true,
  retrieval_backend: "milvus",
  documents_ready: 1,
  active_blocks: 10,
  searchable_properties: 5,
  outbox_pending: 0,
  detail: null,
};

const OVERVIEW_PAYLOAD = {
  scope_tag: "public",
  profile: "stress100",
  db_name: "polymer_kb_v2",
  collection_name: "polymer_knowledge_chunks",
  capabilities: {
    mcp_http_enabled: true,
    mcp_endpoint: "/mcp",
    openai_compat_enabled: false,
    auth_mode: "api_key",
  },
  counts: {
    documents_ready: 1,
    documents_total: 1,
    grades_total: 1,
    active_blocks: 10,
    searchable_properties: 5,
    open_reviews: 2,
    outbox_pending: 0,
  },
  family_distribution: [],
  doc_type_distribution: [],
  polymer_families: ["PA66"],
  property_vocabulary: [],
};

const ENABLED_OIDC_CONFIG = {
  enabled: true,
  authorization_endpoint: "https://idp.example.com/oauth2/authorize",
  token_endpoint: "https://idp.example.com/oauth2/token",
  client_id: "polymer-kb-spa",
  scopes: ["openid", "profile", "email"],
  redirect_path: "/",
  pkce_method: "S256" as const,
};

function jsonRes(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function OpenCredButton() {
  const { openCredentialModal, authMe, authError, oidcBusy } = usePortal();
  return (
    <div>
      <button type="button" onClick={openCredentialModal}>
        打开凭证弹窗
      </button>
      <span data-testid="oidc-busy">{String(oidcBusy)}</span>
      {authMe ? <span data-testid="auth-me-id">{authMe.caller_id}</span> : null}
      {authError ? <span data-testid="auth-err">{authError}</span> : null}
    </div>
  );
}

describe("Wave 19 Slice 3: browser OIDC PKCE & ReviewQueue high-risk guardrails", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    window.history.replaceState(null, "", "/");
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });

  it("generates RFC 7636 PKCE S256 challenge, authorize URL, and blocks unsafe endpoints/redirects", async () => {
    const redirectUri = `${window.location.origin}/`;
    const { authorizeUrl, transaction } = await createOidcAuthorizationRequest(ENABLED_OIDC_CONFIG, {
      redirectUri,
      nowMs: 1_000_000,
    });

    expect(transaction.code_verifier.length).toBeGreaterThanOrEqual(43);
    expect(transaction.code_verifier.length).toBeLessThanOrEqual(128);
    expect(transaction.state.length).toBeGreaterThanOrEqual(43);
    expect(transaction.nonce.length).toBeGreaterThanOrEqual(43);

    const parsed = new URL(authorizeUrl);
    const expectedChallenge = await computePkceCodeChallenge(transaction.code_verifier);
    expect(parsed.searchParams.get("response_type")).toBe("code");
    expect(parsed.searchParams.get("client_id")).toBe("polymer-kb-spa");
    expect(parsed.searchParams.get("redirect_uri")).toBe(redirectUri);
    expect(parsed.searchParams.get("scope")).toBe("openid profile email");
    expect(parsed.searchParams.get("state")).toBe(transaction.state);
    expect(parsed.searchParams.get("nonce")).toBe(transaction.nonce);
    expect(parsed.searchParams.get("code_challenge_method")).toBe("S256");
    expect(parsed.searchParams.get("code_challenge")).toBe(expectedChallenge);

    // Unsafe endpoint / cross-origin redirect rejected
    expect(() =>
      buildOidcAuthorizeUrl(
        { ...ENABLED_OIDC_CONFIG, authorization_endpoint: "javascript:alert(1)" },
        redirectUri,
      ),
    ).toThrow();
    expect(() =>
      buildOidcAuthorizeUrl(
        { ...ENABLED_OIDC_CONFIG, authorization_endpoint: "http://idp.example.com/auth" },
        redirectUri,
      ),
    ).toThrow();
    expect(() =>
      buildOidcAuthorizeUrl(ENABLED_OIDC_CONFIG, "https://evil.example.com/callback"),
    ).toThrow();

    // State mismatch deletes stored transaction (single-use anti-CSRF / anti-replay)
    expect(loadAndConsumeOidcTransaction("wrong-state", 1_001_000)).toBeNull();
    expect(window.sessionStorage.getItem(OIDC_PKCE_STORAGE_KEY)).toBeNull();
  });

  it("strips sensitive OAuth callback query params via history.replaceState", () => {
    window.history.replaceState(
      null,
      "",
      "/workbench?tab=review&code=secret-code&state=abc123&error_description=denied#top",
    );
    const cb = consumeOidcCallbackParams();
    expect(cb).toEqual({
      code: "secret-code",
      state: "abc123",
      error: null,
      errorDescription: "denied",
    });
    expect(window.location.search).toBe("?tab=review");
    expect(window.location.hash).toBe("#top");
  });

  it("blocks CSRF state mismatch during callback without calling token endpoint", async () => {
    saveOidcTransaction({
      state: "expected-state",
      code_verifier: "verifier-value-that-is-long-enough-12345678901234567890",
      nonce: "nonce-123",
      token_endpoint: "https://idp.example.com/oauth2/token",
      client_id: "polymer-kb-spa",
      redirect_uri: `${window.location.origin}/`,
      created_at: Date.now(),
    });
    window.history.replaceState(null, "", "/?code=auth-code-1&state=tampered-state");

    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/oidc-config")) return jsonRes(ENABLED_OIDC_CONFIG);
      if (url.includes("/api/v1/auth/me")) return jsonRes({}, 401);
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <OpenCredButton />
          <CredentialModal />
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId("auth-err")).toHaveTextContent(/state 不匹配/);
    expect(window.location.search).toBe("");
    expect(window.sessionStorage.getItem(OIDC_PKCE_STORAGE_KEY)).toBeNull();
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes("/oauth2/token"))).toBe(false);
  });

  it("completes valid PKCE callback: exchanges code, stores Bearer token, strips URL, calls /auth/me", async () => {
    const verifier = "verifier-value-that-is-long-enough-12345678901234567890";
    saveOidcTransaction({
      state: "valid-state-xyz",
      code_verifier: verifier,
      nonce: "nonce-xyz",
      token_endpoint: "https://idp.example.com/oauth2/token",
      client_id: "polymer-kb-spa",
      redirect_uri: `${window.location.origin}/`,
      created_at: Date.now(),
    });
    window.history.replaceState(null, "", "/?code=good-code&state=valid-state-xyz");

    let tokenBody = "";
    const meAuthHeaders: string[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === "https://idp.example.com/oauth2/token") {
        tokenBody = String(init?.body ?? "");
        return jsonRes({ access_token: "eyJ.mock.jwt", expires_in: 3600 });
      }
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/oidc-config")) return jsonRes(ENABLED_OIDC_CONFIG);
      if (url.includes("/api/v1/auth/me")) {
        const headers = new Headers(init?.headers);
        meAuthHeaders.push(headers.get("Authorization") ?? "");
        if (headers.get("Authorization") === "Bearer eyJ.mock.jwt") {
          return jsonRes({
            authenticated: true,
            auth_mode: "api_key",
            caller_id: "sso-alice@example.com",
            role: "reviewer",
            allowed_scopes: ["public"],
            auth_method: "oidc",
            can_write: true,
            can_admin: false,
          });
        }
        return jsonRes({}, 401);
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <OpenCredButton />
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId("auth-me-id")).toHaveTextContent("sso-alice@example.com");
    expect(window.location.search).toBe("");
    expect(tokenBody).toContain("grant_type=authorization_code");
    expect(tokenBody).toContain("code=good-code");
    expect(tokenBody).toContain(`code_verifier=${verifier}`);
    expect(window.sessionStorage.getItem("polymer_kb_api_key")).toBe("eyJ.mock.jwt");
    expect(window.sessionStorage.getItem("polymer_kb_auth_token_type")).toBe("bearer");
    expect(meAuthHeaders).toContain("Bearer eyJ.mock.jwt");
  });

  it("[M1] completes OIDC callback cleanly under React 18 StrictMode double-mount and clears oidcBusy", async () => {
    const verifier = "strict-mode-verifier-long-enough-1234567890123456789012345";
    const expectedNonce = "strict-nonce-xyz";
    const validIdToken = makeFakeJwt({ sub: "strict-alice", nonce: expectedNonce });

    saveOidcTransaction({
      state: "strict-state-xyz",
      code_verifier: verifier,
      nonce: expectedNonce,
      token_endpoint: "https://idp.example.com/oauth2/token",
      client_id: "polymer-kb-spa",
      redirect_uri: `${window.location.origin}/`,
      created_at: Date.now(),
    });
    window.history.replaceState(null, "", "/?code=strict-code&state=strict-state-xyz");

    let tokenExchangeCount = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === "https://idp.example.com/oauth2/token") {
        tokenExchangeCount += 1;
        await new Promise((resolve) => setTimeout(resolve, 15));
        return jsonRes({ id_token: validIdToken, expires_in: 3600 });
      }
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/oidc-config")) return jsonRes(ENABLED_OIDC_CONFIG);
      if (url.includes("/api/v1/auth/me")) {
        const auth = new Headers(init?.headers).get("Authorization");
        if (auth === `Bearer ${validIdToken}`) {
          return jsonRes({
            authenticated: true,
            auth_mode: "api_key",
            caller_id: "strict-alice@example.com",
            role: "reviewer",
            allowed_scopes: ["public"],
            auth_method: "oidc",
            can_write: true,
            can_admin: false,
          });
        }
        return jsonRes({}, 401);
      }
      return jsonRes({});
    });

    render(
      <StrictMode>
        <MemoryRouter>
          <PortalProvider>
            <OpenCredButton />
          </PortalProvider>
        </MemoryRouter>
      </StrictMode>,
    );

    expect(await screen.findByTestId("auth-me-id")).toHaveTextContent("strict-alice@example.com");
    await waitFor(() => {
      expect(screen.getByTestId("oidc-busy")).toHaveTextContent("false");
    });
    expect(tokenExchangeCount).toBe(1);
    expect(window.location.search).toBe("");
    expect(window.sessionStorage.getItem("polymer_kb_api_key")).toBe(validIdToken);
    expect(window.sessionStorage.getItem("polymer_kb_auth_token_type")).toBe("bearer");
  });

  it("[M2] enforces constant-time id_token nonce verification and rejects missing/mismatched/malformed id_token", async () => {
    const tx = {
      state: "st-1",
      code_verifier: "verifier-value-that-is-long-enough-12345678901234567890",
      nonce: "expected-nonce-abc",
      token_endpoint: "https://idp.example.com/oauth2/token",
      client_id: "polymer-kb-spa",
      redirect_uri: `${window.location.origin}/`,
      created_at: Date.now(),
    };

    // Valid nonce passes
    const goodJwt = makeFakeJwt({ sub: "u1", nonce: "expected-nonce-abc" });
    const okRes = await exchangeOidcAuthorizationCode({
      code: "c1",
      transaction: tx,
      fetchImpl: async () => jsonRes({ id_token: goodJwt }),
    });
    expect(okRes.token).toBe(goodJwt);

    // Mismatched nonce rejected
    const badNonceJwt = makeFakeJwt({ sub: "u1", nonce: "tampered-nonce" });
    await expect(
      exchangeOidcAuthorizationCode({
        code: "c1",
        transaction: tx,
        fetchImpl: async () => jsonRes({ id_token: badNonceJwt }),
      }),
    ).rejects.toThrow(/nonce/);

    // Missing nonce rejected even when access_token is present
    const missingNonceJwt = makeFakeJwt({ sub: "u1" });
    await expect(
      exchangeOidcAuthorizationCode({
        code: "c1",
        transaction: tx,
        fetchImpl: async () => jsonRes({ access_token: "at-1", id_token: missingNonceJwt }),
      }),
    ).rejects.toThrow(/nonce/);

    // Malformed id_token rejected
    await expect(
      exchangeOidcAuthorizationCode({
        code: "c1",
        transaction: tx,
        fetchImpl: async () => jsonRes({ id_token: "not.a.valid-json-jwt" }),
      }),
    ).rejects.toThrow(/id_token/);

    // Ensure none leaked into sessionStorage
    expect(window.sessionStorage.getItem("polymer_kb_api_key")).toBeNull();
  });

  it("[m4] getOidcBrowserConfig sanitizes unsafe redirect_path back to '/'", async () => {
    for (const badPath of ["//evil.com", "/foo\\bar", "/foo\nbar", "https://evil.com/cb"]) {
      vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
        jsonRes({ ...ENABLED_OIDC_CONFIG, redirect_path: badPath }),
      );
      const cfg = await apiClient.getOidcBrowserConfig();
      expect(cfg.enabled).toBe(true);
      expect(cfg.redirect_path).toBe("/");
    }

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      jsonRes({ ...ENABLED_OIDC_CONFIG, redirect_path: "/workbench" }),
    );
    const validCfg = await apiClient.getOidcBrowserConfig();
    expect(validCfg.redirect_path).toBe("/workbench");
  });

  it("CredentialModal renders SSO button when enabled and env hint when disabled", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/oidc-config")) return jsonRes(ENABLED_OIDC_CONFIG);
      if (url.includes("/api/v1/auth/me")) {
        return jsonRes({
          authenticated: false,
          auth_mode: "none",
          caller_id: "anonymous",
          role: "admin",
          allowed_scopes: ["*"],
          auth_method: "none",
          can_write: true,
          can_admin: true,
        });
      }
      return jsonRes({});
    });

    const { unmount } = render(
      <MemoryRouter>
        <PortalProvider>
          <OpenCredButton />
          <CredentialModal />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "打开凭证弹窗" }));
    const dialog = screen.getByRole("dialog");
    fireEvent.click(within(dialog).getByRole("tab", { name: "OIDC / JWT Bearer Token" }));
    expect(
      await within(dialog).findByRole("button", { name: "通过企业 SSO（OIDC PKCE）登录" }),
    ).toBeInTheDocument();
    expect(within(dialog).getByLabelText(/OIDC \/ JWT Bearer Token/)).toBeInTheDocument();

    unmount();

    // Disabled state shows GATEWAY_OIDC_BROWSER_* hint and preserves manual paste input
    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/oidc-config")) return jsonRes({ enabled: false });
      if (url.includes("/api/v1/auth/me")) {
        return jsonRes({
          authenticated: false,
          auth_mode: "none",
          caller_id: "anonymous",
          role: "admin",
          allowed_scopes: ["*"],
          auth_method: "none",
          can_write: true,
          can_admin: true,
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <OpenCredButton />
          <CredentialModal />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "打开凭证弹窗" }));
    const dialog2 = screen.getByRole("dialog");
    fireEvent.click(within(dialog2).getByRole("tab", { name: "OIDC / JWT Bearer Token" }));
    expect(within(dialog2).getByText(/GATEWAY_OIDC_BROWSER_\*/)).toBeInTheDocument();
    expect(
      within(dialog2).queryByRole("button", { name: "通过企业 SSO（OIDC PKCE）登录" }),
    ).not.toBeInTheDocument();
    expect(within(dialog2).getByLabelText(/OIDC \/ JWT Bearer Token/)).toBeInTheDocument();
  });

  it("ReviewQueueTab syncs W18/W19/W20 reason codes, badges high-risk rows, blocks batch and single approve, and translates failure code", async () => {
    expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.size).toBe(27);
    expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.has("unit_inconsistent")).toBe(false);
    expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.has("unit_mismatch_with_source")).toBe(true);
    expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.has("condition_state_header_mismatch")).toBe(true);
    expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.has("notched_impact_mismatch")).toBe(true);
    expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.has("reverse_notched_impact_mismatch")).toBe(true);
    expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.has("no_break_qualitative")).toBe(true);
    expect(COMMON_REASON_CODES).toContain("grade_header_mismatch");
    expect(COMMON_REASON_CODES).toContain("headerless_table_unmerged");
    expect(COMMON_REASON_CODES).toContain("unit_mismatch_with_source");
    expect(COMMON_REASON_CODES).toContain("notched_impact_mismatch");
    expect(COMMON_REASON_CODES).toContain("reverse_notched_impact_mismatch");
    expect(COMMON_REASON_CODES).toContain("no_break_qualitative");
    expect(getBlockedHighRiskReason("low_confidence, unit_mismatch_with_source")).toBe(
      "unit_mismatch_with_source",
    );
    expect(getBlockedHighRiskReason("condition_state_header_mismatch")).toBe(
      "condition_state_header_mismatch",
    );
    expect(formatBatchFailureMessage("high_risk_requires_manual_edit", "raw")).toBe(
      "高风险数据禁止批量直批，请点开手工修订审批",
    );

    let batchPayload: { review_ids: number[]; action: string } | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/oidc-config")) return jsonRes({ enabled: false });
      if (url.includes("/api/v1/auth/me")) {
        return jsonRes({
          authenticated: true,
          auth_mode: "api_key",
          caller_id: "rev@example.com",
          role: "reviewer",
          allowed_scopes: ["public"],
          auth_method: "api_key",
          can_write: true,
          can_admin: false,
        });
      }
      if (url.includes("/api/v1/review/queue")) {
        return jsonRes({
          scope_tag: "public",
          status: "open",
          total: 3,
          limit: 20,
          offset: 0,
          items: [
            {
              review_id: 101,
              prop_id: "p-safe",
              block_id: "blk-1",
              doc_id: "doc-1",
              file_name: "tds1.pdf",
              scope_tag: "public",
              reason_code: "low_confidence",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-01T00:00:00Z",
              resolved_at: null,
              grade_id: "g1",
              canonical_grade: "PA66-A",
              property_name_std: "tensile_strength",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "180",
              raw_unit: "MPa",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: 180,
              si_upper: 180,
            },
            {
              review_id: 102,
              prop_id: "p-risk-unit",
              block_id: "blk-2",
              doc_id: "doc-1",
              file_name: "tds1.pdf",
              scope_tag: "public",
              reason_code: "unit_mismatch_with_source",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-01T00:00:00Z",
              resolved_at: null,
              grade_id: "g2",
              canonical_grade: "PA66-B",
              property_name_std: "melting_temp",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "260",
              raw_unit: "degC",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: 260,
              si_upper: 260,
            },
            {
              review_id: 103,
              prop_id: "p-risk-cond",
              block_id: "blk-3",
              doc_id: "doc-1",
              file_name: "tds1.pdf",
              scope_tag: "public",
              reason_code: "condition_state_header_mismatch",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-01T00:00:00Z",
              resolved_at: null,
              grade_id: "g3",
              canonical_grade: "PA66-C",
              property_name_std: "tensile_modulus",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "9500",
              raw_unit: "MPa",
              value_role: "typical",
              condition_state: "conditioned",
              conflict_group_id: null,
              si_lower: 9500,
              si_upper: 9500,
            },
          ],
        });
      }
      if (url.includes("/api/v1/review-queue/batch-decide")) {
        batchPayload = JSON.parse(String(init?.body ?? "{}"));
        return jsonRes({
          action: "approve",
          requested_count: 1,
          succeeded_ids: [],
          skipped_ids: [],
          failed: [
            {
              review_id: 101,
              code: "high_risk_requires_manual_edit",
              detail: "backend rejected",
            },
          ],
          synced_docs: 0,
          warnings: [],
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <ReviewQueueTab />
        </PortalProvider>
      </MemoryRouter>,
    );

    const badges = await screen.findAllByText("高风险 · 需手工修订审批");
    expect(badges).toHaveLength(2);

    // Single-item guard: high-risk items default to edit_approve with approve option disabled
    const riskSelect102 = screen.getByLabelText("裁决动作", {
      selector: "#rv-action-102",
    }) as HTMLSelectElement;
    expect(riskSelect102.value).toBe("edit_approve");
    expect(riskSelect102.querySelector('option[value="approve"]')).toBeDisabled();

    const safeSelect101 = screen.getByLabelText("裁决动作", {
      selector: "#rv-action-101",
    }) as HTMLSelectElement;
    expect(safeSelect101.value).toBe("approve");
    expect(safeSelect101.querySelector('option[value="approve"]')).not.toBeDisabled();

    // Selecting only high-risk items (#102 unit_mismatch_with_source & #103 condition_state_header_mismatch)
    // disables batch approve completely
    fireEvent.click(screen.getByLabelText("选择审核条目 #102"));
    fireEvent.click(screen.getByLabelText("选择审核条目 #103"));
    const blockedBtn = screen.getByRole("button", { name: "批量批准 (0)" });
    expect(blockedBtn).toBeDisabled();
    expect(
      screen.getByText("高风险项禁止一键批审，请逐条手工修订（edit_approve）"),
    ).toBeInTheDocument();

    // Selecting safe item too: button only approves the 1 safe item and skips #102 & #103
    fireEvent.click(screen.getByLabelText("选择审核条目 #101"));
    const mixedBtn = screen.getByRole("button", { name: "批量批准 (1)" });
    expect(mixedBtn).toBeEnabled();
    fireEvent.click(mixedBtn);

    await waitFor(() => {
      expect(batchPayload?.review_ids).toEqual([101]);
    });
    expect(
      await screen.findByText(/高风险数据禁止批量直批，请点开手工修订审批/),
    ).toBeInTheDocument();
  });
});
