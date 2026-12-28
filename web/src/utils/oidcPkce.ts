/**
 * Pure browser OIDC Authorization Code + PKCE (RFC 7636 S256) client utilities.
 *
 * Security invariants:
 * - Zero client secrets, zero third-party CDN dependencies.
 * - Ephemeral PKCE transaction state lives exclusively in sessionStorage with a 10-minute TTL
 *   and is deleted immediately upon consumption (single-use anti-replay).
 * - Authorization & token endpoints must be https:// or explicit loopback http://
 *   (localhost / 127.0.0.1 / [::1]) without embedded credentials or fragments.
 * - Redirect URIs must stay same-origin relative paths starting with "/" (never "//").
 * - Sensitive OAuth callback query parameters (code / state / error) are stripped from
 *   the browser URL immediately via history.replaceState.
 */

import type { OidcBrowserConfigResponse } from "../api/types";

export const OIDC_PKCE_STORAGE_KEY = "polymer_kb_oidc_pkce_tx";
export const OIDC_PKCE_TTL_MS = 10 * 60 * 1000;

const OAUTH_CALLBACK_PARAM_KEYS = [
  "code",
  "state",
  "error",
  "error_description",
  "error_uri",
  "session_state",
  "iss",
] as const;

export interface OidcPkceTransaction {
  state: string;
  code_verifier: string;
  nonce: string;
  token_endpoint: string;
  client_id: string;
  redirect_uri: string;
  created_at: number;
}

export interface OidcCallbackParams {
  code: string | null;
  state: string | null;
  error: string | null;
  errorDescription: string | null;
}

export interface OidcTokenExchangeResult {
  token: string;
  tokenType: "bearer";
  expiresIn: number | null;
}

function hasControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 32 || code === 127) return true;
  }
  return false;
}

function isLoopbackHostname(hostname: string): boolean {
  const lower = hostname.trim().toLowerCase();
  return lower === "localhost" || lower === "127.0.0.1" || lower === "[::1]" || lower === "::1";
}

export function isSafeOidcEndpoint(raw: string | null | undefined): boolean {
  if (typeof raw !== "string") return false;
  const cleaned = raw.trim();
  if (!cleaned || hasControlChars(cleaned)) return false;
  let parsed: URL;
  try {
    parsed = new URL(cleaned);
  } catch {
    return false;
  }
  if (!parsed.hostname || parsed.username || parsed.password || parsed.hash) {
    return false;
  }
  const protocol = parsed.protocol.toLowerCase();
  if (protocol === "https:") return true;
  if (protocol === "http:" && isLoopbackHostname(parsed.hostname)) return true;
  return false;
}

export function isSafeRedirectPath(raw: string | null | undefined): boolean {
  if (typeof raw !== "string") return false;
  const cleaned = raw.trim();
  if (!cleaned || !cleaned.startsWith("/") || cleaned.startsWith("//")) return false;
  if (cleaned.includes("\\") || hasControlChars(cleaned)) return false;
  try {
    const base = "https://same-origin.invalid";
    const resolved = new URL(cleaned, base);
    return resolved.origin === base;
  } catch {
    return false;
  }
}

export function resolveOidcRedirectUri(redirectPath = "/"): string {
  const safePath = isSafeRedirectPath(redirectPath) ? redirectPath.trim() : "/";
  const origin = window.location.origin;
  return `${origin}${safePath}`;
}

export function base64UrlEncode(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function generateHighEntropyToken(byteLength = 64): string {
  const len = Math.max(32, Math.min(96, Math.floor(byteLength)));
  const buf = new Uint8Array(len);
  const cryptoObj = globalThis.crypto;
  if (!cryptoObj || typeof cryptoObj.getRandomValues !== "function") {
    throw new Error("当前浏览器环境不支持安全的 Web Crypto 随机数生成器。");
  }
  cryptoObj.getRandomValues(buf);
  return base64UrlEncode(buf);
}

export async function computePkceCodeChallenge(codeVerifier: string): Promise<string> {
  const cryptoObj = globalThis.crypto;
  if (!cryptoObj?.subtle || typeof cryptoObj.subtle.digest !== "function") {
    throw new Error("当前浏览器环境不支持 Web Crypto SHA-256（请在 HTTPS 或 localhost 下使用）。");
  }
  const encoded = new TextEncoder().encode(codeVerifier);
  const digest = await cryptoObj.subtle.digest("SHA-256", encoded);
  return base64UrlEncode(new Uint8Array(digest));
}

const B64URL_RE = /^[A-Za-z0-9_-]+$/;

function base64UrlDecodeToUtf8(segment: string): string | null {
  if (!segment || !B64URL_RE.test(segment) || segment.length % 4 === 1) {
    return null;
  }
  const padded = segment + "=".repeat((4 - (segment.length % 4)) % 4);
  const base64 = padded.replace(/-/g, "+").replace(/_/g, "/");
  try {
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
}

export function parseJwtPayload(token: string): Record<string, unknown> | null {
  if (typeof token !== "string") return null;
  const parts = token.split(".");
  if (parts.length !== 3 || parts.some((p) => !p)) return null;
  const jsonText = base64UrlDecodeToUtf8(parts[1]);
  if (!jsonText) return null;
  try {
    const parsed: unknown = JSON.parse(jsonText);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return null;
    }
    return parsed as Record<string, unknown>;
  } catch {
    return null;
  }
}

export function constantTimeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

function timingSafeEqualStrings(a: string, b: string): boolean {
  return constantTimeEqual(a, b);
}

export function saveOidcTransaction(tx: OidcPkceTransaction): void {
  try {
    window.sessionStorage.setItem(OIDC_PKCE_STORAGE_KEY, JSON.stringify(tx));
  } catch {
    throw new Error("无法写入 sessionStorage 保存 OIDC 登录事务态，请检查浏览器隐私设置。");
  }
}

export function clearOidcTransaction(): void {
  try {
    window.sessionStorage.removeItem(OIDC_PKCE_STORAGE_KEY);
  } catch {
    // Ignore storage removal errors
  }
}

/**
 * Loads and unconditionally removes the stored PKCE transaction (single-use).
 * Returns null on missing, expired, malformed, or state-mismatched transactions.
 */
export function loadAndConsumeOidcTransaction(
  expectedState: string,
  nowMs: number = Date.now(),
): OidcPkceTransaction | null {
  let raw: string | null = null;
  try {
    raw = window.sessionStorage.getItem(OIDC_PKCE_STORAGE_KEY);
    window.sessionStorage.removeItem(OIDC_PKCE_STORAGE_KEY);
  } catch {
    return null;
  }
  if (!raw || !expectedState) return null;

  let parsed: Partial<OidcPkceTransaction> | null = null;
  try {
    parsed = JSON.parse(raw) as Partial<OidcPkceTransaction>;
  } catch {
    return null;
  }
  if (
    !parsed ||
    typeof parsed.state !== "string" ||
    typeof parsed.code_verifier !== "string" ||
    typeof parsed.nonce !== "string" ||
    typeof parsed.token_endpoint !== "string" ||
    typeof parsed.client_id !== "string" ||
    typeof parsed.redirect_uri !== "string" ||
    typeof parsed.created_at !== "number"
  ) {
    return null;
  }
  if (!Number.isFinite(parsed.created_at) || nowMs - parsed.created_at > OIDC_PKCE_TTL_MS || nowMs < parsed.created_at - 60_000) {
    return null;
  }
  if (!isSafeOidcEndpoint(parsed.token_endpoint)) {
    return null;
  }
  if (!timingSafeEqualStrings(parsed.state, expectedState)) {
    return null;
  }
  return parsed as OidcPkceTransaction;
}

export function buildOidcAuthorizeUrl(
  config: OidcBrowserConfigResponse,
  redirectUri: string,
  params?: { state: string; nonce: string; codeChallenge: string },
): string {
  if (!config.enabled || !isSafeOidcEndpoint(config.authorization_endpoint)) {
    throw new Error("OIDC 授权端点未配置或不安全（仅允许 https:// 或本地回环地址）。");
  }
  if (!isSafeOidcEndpoint(config.token_endpoint)) {
    throw new Error("OIDC 令牌端点未配置或不安全（仅允许 https:// 或本地回环地址）。");
  }
  const clientId = config.client_id?.trim() ?? "";
  if (!clientId || hasControlChars(clientId)) {
    throw new Error("OIDC client_id 未配置或包含非法字符。");
  }

  let parsedRedirect: URL;
  try {
    parsedRedirect = new URL(redirectUri);
  } catch {
    throw new Error("OIDC redirect_uri 非法。");
  }
  if (parsedRedirect.origin !== window.location.origin) {
    throw new Error("OIDC redirect_uri 必须与当前门户同源，已拦截潜在开放重定向。");
  }
  if (parsedRedirect.protocol !== "https:" && !isLoopbackHostname(parsedRedirect.hostname)) {
    throw new Error("OIDC redirect_uri 仅允许 https:// 或本地回环地址。");
  }

  const url = new URL(config.authorization_endpoint!.trim());
  const scopes =
    Array.isArray(config.scopes) && config.scopes.length > 0
      ? config.scopes.map((s) => s.trim()).filter(Boolean).join(" ")
      : "openid profile email";

  url.searchParams.set("response_type", "code");
  url.searchParams.set("client_id", clientId);
  url.searchParams.set("redirect_uri", parsedRedirect.toString());
  url.searchParams.set("scope", scopes);
  if (params) {
    url.searchParams.set("state", params.state);
    url.searchParams.set("nonce", params.nonce);
    url.searchParams.set("code_challenge", params.codeChallenge);
    url.searchParams.set("code_challenge_method", "S256");
  }
  return url.toString();
}

export async function createOidcAuthorizationRequest(
  config: OidcBrowserConfigResponse,
  opts?: { redirectUri?: string; nowMs?: number },
): Promise<{ authorizeUrl: string; transaction: OidcPkceTransaction }> {
  const redirectUri = opts?.redirectUri ?? resolveOidcRedirectUri(config.redirect_path);
  const codeVerifier = generateHighEntropyToken(64);
  const state = generateHighEntropyToken(64);
  const nonce = generateHighEntropyToken(64);
  const codeChallenge = await computePkceCodeChallenge(codeVerifier);

  const authorizeUrl = buildOidcAuthorizeUrl(config, redirectUri, {
    state,
    nonce,
    codeChallenge,
  });

  const transaction: OidcPkceTransaction = {
    state,
    code_verifier: codeVerifier,
    nonce,
    token_endpoint: config.token_endpoint!.trim(),
    client_id: config.client_id!.trim(),
    redirect_uri: redirectUri,
    created_at: opts?.nowMs ?? Date.now(),
  };
  saveOidcTransaction(transaction);
  return { authorizeUrl, transaction };
}

/**
 * Inspects current URL query parameters for OIDC callback fields (code/state/error).
 * When present, immediately strips sensitive callback parameters from window.location
 * via history.replaceState before returning them to the caller.
 */
export function consumeOidcCallbackParams(search?: string): OidcCallbackParams | null {
  const rawSearch = search ?? window.location.search;
  if (!rawSearch || rawSearch === "?") return null;

  const params = new URLSearchParams(rawSearch.startsWith("?") ? rawSearch.slice(1) : rawSearch);
  const code = params.get("code");
  const state = params.get("state");
  const error = params.get("error");
  const errorDescription = params.get("error_description");

  if (code === null && error === null) {
    return null;
  }

  for (const key of OAUTH_CALLBACK_PARAM_KEYS) {
    params.delete(key);
  }
  try {
    const remaining = params.toString();
    const cleanedUrl = `${window.location.pathname}${remaining ? `?${remaining}` : ""}${window.location.hash || ""}`;
    window.history.replaceState(window.history.state, "", cleanedUrl);
  } catch {
    // Ignore history restriction errors in sandboxed iframes
  }

  return {
    code: code?.trim() || null,
    state: state?.trim() || null,
    error: error?.trim() || null,
    errorDescription: errorDescription?.trim() || null,
  };
}

function sanitizeOidcErrorText(raw: string): string {
  return raw
    .replace(/Bearer\s+\S+/gi, "Bearer [REDACTED]")
    .replace(/eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*/g, "[REDACTED_JWT]")
    .slice(0, 180);
}

export async function exchangeOidcAuthorizationCode(params: {
  code: string;
  transaction: OidcPkceTransaction;
  fetchImpl?: typeof fetch;
}): Promise<OidcTokenExchangeResult> {
  const { code, transaction } = params;
  if (!isSafeOidcEndpoint(transaction.token_endpoint)) {
    throw new Error("OIDC 令牌端点不安全或非法，已拒绝交换授权码。");
  }
  const body = new URLSearchParams({
    grant_type: "authorization_code",
    code,
    redirect_uri: transaction.redirect_uri,
    client_id: transaction.client_id,
    code_verifier: transaction.code_verifier,
  });

  const doFetch = params.fetchImpl ?? globalThis.fetch;
  let response: Response;
  try {
    response = await doFetch(transaction.token_endpoint, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        Accept: "application/json",
      },
      body: body.toString(),
    });
  } catch {
    throw new Error("无法连接企业 OIDC 令牌端点，请检查网络或跨域 CORS 配置。");
  }

  let payload: Record<string, unknown> | null = null;
  try {
    payload = (await response.json()) as Record<string, unknown>;
  } catch {
    payload = null;
  }

  if (!response.ok) {
    const errCode = typeof payload?.error === "string" ? sanitizeOidcErrorText(payload.error) : `HTTP_${response.status}`;
    const errDesc =
      typeof payload?.error_description === "string"
        ? `（${sanitizeOidcErrorText(payload.error_description)}）`
        : "";
    throw new Error(`企业 SSO 令牌交换失败：${errCode}${errDesc}`);
  }

  const accessToken = typeof payload?.access_token === "string" ? payload.access_token.trim() : "";
  const hasIdTokenField =
    payload !== null &&
    Object.prototype.hasOwnProperty.call(payload, "id_token") &&
    payload.id_token !== undefined &&
    payload.id_token !== null;
  const idToken = typeof payload?.id_token === "string" ? payload.id_token.trim() : "";

  if (hasIdTokenField) {
    if (!idToken) {
      throw new Error("企业 SSO 令牌响应中的 id_token 格式非法，已拒绝登录。");
    }
    const claims = parseJwtPayload(idToken);
    if (!claims) {
      throw new Error("企业 SSO 令牌响应中的 id_token 格式非法，已拒绝登录。");
    }
    const tokenNonce = typeof claims.nonce === "string" ? claims.nonce : "";
    if (!tokenNonce || !constantTimeEqual(tokenNonce, transaction.nonce)) {
      throw new Error("企业 SSO id_token 的 nonce 校验失败（缺失或不匹配），已拒绝登录。");
    }
  }

  const resolvedToken = accessToken || idToken;
  if (!resolvedToken) {
    throw new Error("企业 SSO 令牌响应缺少 access_token 或 id_token。");
  }
  const expiresIn =
    typeof payload?.expires_in === "number" && Number.isFinite(payload.expires_in)
      ? payload.expires_in
      : null;
  return {
    token: resolvedToken,
    tokenType: "bearer",
    expiresIn,
  };
}
