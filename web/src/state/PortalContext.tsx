import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  apiClient,
  bumpAuthGeneration,
  getAuthGeneration,
  getStoredApiKey,
  getStoredAuthTokenType,
  getStoredScope,
  makeCancelledWaitError,
  makeDegradedReadinessError,
  makeEmptyQueryError,
  onUnauthorized,
  setStoredApiKey,
  setStoredAuthTokenType,
  setStoredScope,
} from "../api/client";
import type {
  AnswerResponse,
  AnswerStageEvent,
  AnswerStructuredEvent,
  AuthMeResponse,
  AuthTokenType,
  CatalogOverviewResponse,
  ConversationTurnPayload,
  EvidenceHighlightItem,
  EvidenceTarget,
  ExperimentId,
  OidcBrowserConfigResponse,
  PaletteId,
  QaHistoryEntry,
  ReadinessResponse,
  StructuredError,
} from "../api/types";
import { STORAGE_KEYS } from "../utils/constants";
import { EXTENDED_POLYMER_FAMILIES, EXTENDED_PROPERTY_VOCABULARY } from "../utils/format";
import {
  clearOidcTransaction,
  consumeOidcCallbackParams,
  createOidcAuthorizationRequest,
  exchangeOidcAuthorizationCode,
  loadAndConsumeOidcTransaction,
  resolveOidcRedirectUri,
} from "../utils/oidcPkce";

const MAX_HISTORY_ITEMS = 20;
const VALID_PALETTES = new Set<PaletteId>(["titanium-kapton", "carbon-copper", "dichroic-quartz"]);

function loadPalette(): PaletteId {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEYS.PALETTE) as PaletteId | null;
    if (raw && VALID_PALETTES.has(raw)) return raw;
  } catch {
    // Ignore storage access errors
  }
  return "titanium-kapton";
}

function loadHistory(): QaHistoryEntry[] {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEYS.HISTORY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.slice(0, MAX_HISTORY_ITEMS);
  } catch {
    return [];
  }
}

function saveHistory(items: QaHistoryEntry[]): void {
  try {
    if (items.length === 0) {
      window.sessionStorage.removeItem(STORAGE_KEYS.HISTORY);
    } else {
      window.sessionStorage.setItem(STORAGE_KEYS.HISTORY, JSON.stringify(items.slice(0, MAX_HISTORY_ITEMS)));
    }
  } catch {
    // Ignore storage quota errors
  }
}

export interface QaDraft {
  query: string;
  verifyAnswer: boolean;
  experimentId: ExperimentId;
  topK: number;
  allowCrossDocJoin: boolean;
}

export interface QaStreamNotice {
  kind: "revised" | "abstained";
  message: string;
  patchCount?: number;
}

export interface PortalContextValue {
  palette: PaletteId;
  setPalette: (palette: PaletteId) => void;
  scope: string;
  credVersion: number;
  hasApiKey: boolean;
  authTokenType: AuthTokenType;
  authMe: AuthMeResponse | null;
  authMeLoading: boolean;
  authError: string | null;
  oidcConfig: OidcBrowserConfigResponse | null;
  oidcBusy: boolean;
  startOidcLogin: () => Promise<void>;
  canWrite: boolean;
  canAdmin: boolean;
  refreshAuthMe: () => Promise<void>;
  saveCredentials: (apiKey: string, scope: string, tokenType?: AuthTokenType) => void;
  resetCredentials: () => void;

  readiness: ReadinessResponse | null;
  readinessInitialized: boolean;
  readinessLoading: boolean;
  readinessError: StructuredError | null;
  refreshReadiness: () => Promise<void>;

  catalogOverview: CatalogOverviewResponse | null;
  catalogOverviewLoading: boolean;
  catalogOverviewError: StructuredError | null;
  refreshCatalogOverview: () => Promise<void>;
  polymerFamilies: string[];
  propertyVocabulary: typeof EXTENDED_PROPERTY_VOCABULARY;

  evidenceTarget: EvidenceTarget | null;
  openEvidence: (target: EvidenceTarget) => void;
  closeEvidence: () => void;

  credentialModalOpen: boolean;
  openCredentialModal: () => void;
  closeCredentialModal: () => void;

  revisionDocId: string | null;
  openRevisionModal: (docId: string) => void;
  closeRevisionModal: () => void;

  // Shared Q&A state so route changes preserve results & in-flight requests
  qaDraft: QaDraft;
  updateQaDraft: (patch: Partial<QaDraft>) => void;
  qaRunning: boolean;
  qaRunningVerifyAnswer: boolean;
  qaElapsedSec: number;
  qaStage: AnswerStageEvent | null;
  qaStagesSeen: string[];
  qaStreamStructured: AnswerStructuredEvent | null;
  qaStreamHighlights: EvidenceHighlightItem[];
  qaStreamText: string;
  qaStreamNotice: QaStreamNotice | null;
  qaConversationTurns: ConversationTurnPayload[];
  qaHighlights: EvidenceHighlightItem[];
  qaError: StructuredError | null;
  qaResult: AnswerResponse | null;
  qaResultVerifyAnswer: boolean | null;
  qaRequestId: string | null;
  qaElapsedMs: number | null;
  activeHistoryId: string | null;
  qaViewingHistory: boolean;
  qaFocusNonce: number;
  qaHistory: QaHistoryEntry[];
  submitQa: (overrideQuery?: string, overrideTopK?: number) => Promise<void>;
  cancelQa: () => void;
  startNewQa: () => void;
  consumeQaFocus: () => void;
  selectHistoryItem: (id: string) => void;
  clearQaError: () => void;
}

const PortalContext = createContext<PortalContextValue | null>(null);

export const PortalProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [palette, setPaletteState] = useState<PaletteId>(() => loadPalette());
  const [scope, setScopeState] = useState<string>(() => getStoredScope());
  const [credVersion, setCredVersion] = useState<number>(0);
  const [hasApiKey, setHasApiKey] = useState<boolean>(() => Boolean(getStoredApiKey()));
  const [authTokenType, setAuthTokenType] = useState<AuthTokenType>(() => getStoredAuthTokenType());
  const [authMe, setAuthMe] = useState<AuthMeResponse | null>(null);
  const [authMeLoading, setAuthMeLoading] = useState<boolean>(true);
  const [authError, setAuthError] = useState<string | null>(null);
  const [oidcConfig, setOidcConfig] = useState<OidcBrowserConfigResponse | null>(null);
  const [oidcBusy, setOidcBusy] = useState<boolean>(false);

  const [readiness, setReadiness] = useState<ReadinessResponse | null>(null);
  const [readinessInitialized, setReadinessInitialized] = useState<boolean>(false);
  const [readinessLoading, setReadinessLoading] = useState<boolean>(false);
  const [readinessError, setReadinessError] = useState<StructuredError | null>(null);

  const [catalogOverview, setCatalogOverview] = useState<CatalogOverviewResponse | null>(null);
  const [catalogOverviewLoading, setCatalogOverviewLoading] = useState<boolean>(false);
  const [catalogOverviewError, setCatalogOverviewError] = useState<StructuredError | null>(null);

  const [evidenceTarget, setEvidenceTarget] = useState<EvidenceTarget | null>(null);
  const [credentialModalOpen, setCredentialModalOpen] = useState<boolean>(false);
  const [revisionDocId, setRevisionDocId] = useState<string | null>(null);

  const [qaDraft, setQaDraft] = useState<QaDraft>({
    query: "",
    verifyAnswer: true,
    experimentId: "E4b",
    topK: 5,
    allowCrossDocJoin: false,
  });
  const [qaRunning, setQaRunning] = useState<boolean>(false);
  const [qaRunningVerifyAnswer, setQaRunningVerifyAnswer] = useState<boolean>(true);
  const [qaElapsedSec, setQaElapsedSec] = useState<number>(0);
  const [qaStage, setQaStage] = useState<AnswerStageEvent | null>(null);
  const [qaStagesSeen, setQaStagesSeen] = useState<string[]>([]);
  const [qaStreamStructured, setQaStreamStructured] = useState<AnswerStructuredEvent | null>(null);
  const [qaStreamHighlights, setQaStreamHighlights] = useState<EvidenceHighlightItem[]>([]);
  const [qaStreamText, setQaStreamText] = useState<string>("");
  const [qaStreamNotice, setQaStreamNotice] = useState<QaStreamNotice | null>(null);
  const [qaConversationTurns, setQaConversationTurns] = useState<ConversationTurnPayload[]>([]);
  const [qaHighlights, setQaHighlights] = useState<EvidenceHighlightItem[]>([]);
  const [qaError, setQaError] = useState<StructuredError | null>(null);
  const [qaResult, setQaResult] = useState<AnswerResponse | null>(null);
  const [qaResultVerifyAnswer, setQaResultVerifyAnswer] = useState<boolean | null>(null);
  const [qaRequestId, setQaRequestId] = useState<string | null>(null);
  const [qaElapsedMs, setQaElapsedMs] = useState<number | null>(null);
  const [qaHistory, setQaHistory] = useState<QaHistoryEntry[]>(() => loadHistory());
  const [activeHistoryId, setActiveHistoryId] = useState<string | null>(null);
  const [qaViewingHistory, setQaViewingHistory] = useState<boolean>(false);
  const [qaFocusNonce, setQaFocusNonce] = useState<number>(0);

  const qaAbortRef = useRef<AbortController | null>(null);
  const qaTimerRef = useRef<number | null>(null);
  const readinessAbortRef = useRef<AbortController | null>(null);
  const readinessSeqRef = useRef(0);
  const overviewAbortRef = useRef<AbortController | null>(null);
  const overviewSeqRef = useRef(0);
  const authMeAbortRef = useRef<AbortController | null>(null);
  const authMeSeqRef = useRef(0);
  const oidcCallbackHandledRef = useRef(false);
  const oidcErrorActiveRef = useRef(false);
  const mountedRef = useRef(true);
  const scopeRef = useRef(scope);
  const saveCredentialsRef = useRef<(apiKey: string, nextScope: string, tokenType?: AuthTokenType) => void>(() => {});
  const lastFocusRef = useRef<HTMLElement | null>(null);
  const revFocusRef = useRef<HTMLElement | null>(null);
  const credFocusRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    document.documentElement.dataset.palette = palette;
    try {
      window.localStorage.setItem(STORAGE_KEYS.PALETTE, palette);
    } catch {
      // Ignore storage errors
    }
  }, [palette]);

  const setPalette = useCallback((next: PaletteId) => {
    setPaletteState(next);
  }, []);

  const stopStopwatch = useCallback(() => {
    if (qaTimerRef.current !== null) {
      window.clearInterval(qaTimerRef.current);
      qaTimerRef.current = null;
    }
  }, []);

  const refreshReadiness = useCallback(async () => {
    readinessAbortRef.current?.abort();
    const ctrl = new AbortController();
    readinessAbortRef.current = ctrl;
    const seq = ++readinessSeqRef.current;

    setReadinessLoading(true);
    try {
      const res = await apiClient.getReadiness(ctrl.signal);
      if (seq !== readinessSeqRef.current || ctrl.signal.aborted) return;
      setReadiness(res.data);
      if (res.data.status !== "ready") {
        setReadinessError(makeDegradedReadinessError(res.data.detail));
      } else {
        setReadinessError(null);
      }
      setReadinessInitialized(true);
    } catch (err) {
      if (seq !== readinessSeqRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError) {
        setReadinessError(err.structured);
      } else {
        setReadinessError(makeDegradedReadinessError("无法连接网关"));
      }
      setReadiness(null);
      setReadinessInitialized(true);
    } finally {
      if (seq === readinessSeqRef.current && !ctrl.signal.aborted) {
        setReadinessLoading(false);
      }
    }
  }, []);

  const refreshCatalogOverview = useCallback(
    async (targetScope?: string) => {
      const activeScope = targetScope ?? scope;
      overviewAbortRef.current?.abort();
      const ctrl = new AbortController();
      overviewAbortRef.current = ctrl;
      const seq = ++overviewSeqRef.current;

      setCatalogOverviewLoading(true);
      try {
        const res = await apiClient.getCatalogOverview(activeScope, ctrl.signal);
        if (seq !== overviewSeqRef.current || ctrl.signal.aborted) return;
        setCatalogOverview(res.data);
        setCatalogOverviewError(null);
      } catch (err) {
        if (seq !== overviewSeqRef.current || ctrl.signal.aborted) return;
        if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
        setCatalogOverview(null);
        if (err instanceof ApiClientError) {
          setCatalogOverviewError(err.structured);
        } else {
          setCatalogOverviewError({
            kind: "network",
            step: "资产概览加载失败",
            reason: "无法读取知识库目录概览接口",
            impact: `筛选表单已回退至内置 ${EXTENDED_POLYMER_FAMILIES.length} 族与 ${EXTENDED_PROPERTY_VOCABULARY.length} 物性词表，其余页面可继续操作`,
            nextStep: "请检查服务就绪状态或凭证后重试。",
            retryable: true,
          });
        }
      } finally {
        if (seq === overviewSeqRef.current && !ctrl.signal.aborted) {
          setCatalogOverviewLoading(false);
        }
      }
    },
    [scope],
  );

  const refreshAuthMe = useCallback(async () => {
    authMeAbortRef.current?.abort();
    const ctrl = new AbortController();
    authMeAbortRef.current = ctrl;
    const seq = ++authMeSeqRef.current;

    setAuthMeLoading(true);
    try {
      const res = await apiClient.getAuthMe(ctrl.signal);
      if (seq !== authMeSeqRef.current || ctrl.signal.aborted) return;
      const data = res.data;
      if (
        data &&
        typeof data === "object" &&
        typeof data.auth_mode === "string" &&
        typeof data.role === "string"
      ) {
        setAuthMe(data);
        oidcErrorActiveRef.current = false;
        setAuthError(null);
      } else {
        setAuthMe(null);
        if (!oidcErrorActiveRef.current) setAuthError(null);
      }
    } catch (err) {
      if (seq !== authMeSeqRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.status === 401) {
        setAuthMe(null);
        if (!oidcErrorActiveRef.current) {
          setAuthError("当前凭证无效或已过期，请重新配置 API Key 或 OIDC Token");
        }
      } else if (err instanceof ApiClientError && err.structured.status === 404) {
        // Silently degrade when /api/v1/auth/me is absent (404) on legacy backends
        // so existing offline/mock tests remain unaffected.
        setAuthMe(null);
        if (!oidcErrorActiveRef.current) setAuthError(null);
      } else {
        // Fail-closed on 5xx or network errors so write controls stay locked until verified.
        setAuthMe(null);
        if (!oidcErrorActiveRef.current) {
          setAuthError("无法验证当前身份权限（服务端异常或网络中断），已按安全策略锁定写入操作，请重试验证");
        }
      }
    } finally {
      if (seq === authMeSeqRef.current && !ctrl.signal.aborted) {
        setAuthMeLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    return onUnauthorized((_err, reqAuthGen) => {
      if (reqAuthGen !== getAuthGeneration()) {
        return;
      }
      setAuthMe(null);
      if (!oidcErrorActiveRef.current) {
        setAuthError("当前凭证无效或已过期，请重新配置 API Key 或 OIDC Token");
      }
    });
  }, []);

  useEffect(() => {
    void refreshReadiness();
    void refreshCatalogOverview(scope);
    void refreshAuthMe();
    return () => {
      readinessAbortRef.current?.abort();
      overviewAbortRef.current?.abort();
      authMeAbortRef.current?.abort();
    };
  }, [refreshReadiness, refreshCatalogOverview, refreshAuthMe, scope, credVersion]);

  const clearScopeBoundState = useCallback(
    (clearHistory: boolean) => {
      if (qaAbortRef.current) {
        qaAbortRef.current.abort();
        qaAbortRef.current = null;
      }
      stopStopwatch();
      setQaRunning(false);
      setQaElapsedSec(0);
      setQaStage(null);
      setQaStagesSeen([]);
      setQaStreamStructured(null);
      setQaStreamHighlights([]);
      setQaStreamText("");
      setQaStreamNotice(null);
      setQaConversationTurns([]);
      setQaHighlights([]);
      setQaResult(null);
      setQaResultVerifyAnswer(null);
      setQaError(null);
      setQaRequestId(null);
      setQaElapsedMs(null);
      setActiveHistoryId(null);
      setQaViewingHistory(false);
      setQaFocusNonce(0);
      if (clearHistory) {
        setQaHistory([]);
        saveHistory([]);
      }
      setEvidenceTarget(null);
      setRevisionDocId(null);
      setCatalogOverview(null);
      setCatalogOverviewError(null);
      setReadinessError(null);
    },
    [stopStopwatch],
  );

  const saveCredentials = useCallback(
    (apiKey: string, nextScope: string, tokenType?: AuthTokenType) => {
      const cleanKey = apiKey.trim();
      const cleanScope = nextScope.trim() || "public";
      const nextType: AuthTokenType = tokenType ?? getStoredAuthTokenType();
      const prevKey = getStoredApiKey();
      const prevType = getStoredAuthTokenType();
      const keyChanged = cleanKey !== prevKey || nextType !== prevType;
      const scopeChanged = cleanScope !== scope;
      setStoredApiKey(cleanKey);
      setStoredAuthTokenType(nextType);
      setStoredScope(cleanScope);
      setHasApiKey(Boolean(cleanKey));
      setAuthTokenType(nextType);
      bumpAuthGeneration();
      if (!keyChanged && !scopeChanged) {
        void refreshReadiness();
        void refreshCatalogOverview(cleanScope);
        void refreshAuthMe();
        return;
      }
      // Security: always purge cached qaHistory & sessionStorage on any key/type/scope change
      clearScopeBoundState(true);
      setAuthMe(null);
      oidcErrorActiveRef.current = false;
      setAuthError(null);
      setScopeState(cleanScope);
      setCredVersion((v) => v + 1);
    },
    [scope, clearScopeBoundState, refreshReadiness, refreshCatalogOverview, refreshAuthMe],
  );

  const resetCredentials = useCallback(() => {
    const prevKey = getStoredApiKey();
    const prevType = getStoredAuthTokenType();
    const keyChanged = Boolean(prevKey) || prevType !== "api_key";
    const scopeChanged = scope !== "public";
    setStoredApiKey("");
    setStoredAuthTokenType("api_key");
    setStoredScope("public");
    clearOidcTransaction();
    setHasApiKey(false);
    setAuthTokenType("api_key");
    bumpAuthGeneration();
    setAuthMe(null);
    oidcErrorActiveRef.current = false;
    setAuthError(null);
    if (!keyChanged && !scopeChanged) {
      void refreshReadiness();
      void refreshCatalogOverview("public");
      void refreshAuthMe();
      return;
    }
    // Security: always purge cached qaHistory & sessionStorage on any key or scope change
    clearScopeBoundState(true);
    setScopeState("public");
    setCredVersion((v) => v + 1);
  }, [scope, clearScopeBoundState, refreshReadiness, refreshCatalogOverview, refreshAuthMe]);

  const openEvidence = useCallback((target: EvidenceTarget) => {
    if (document.activeElement instanceof HTMLElement) {
      lastFocusRef.current = document.activeElement;
    }
    setEvidenceTarget(target);
  }, []);

  const closeEvidence = useCallback(() => {
    setEvidenceTarget(null);
    const el = lastFocusRef.current;
    lastFocusRef.current = null;
    if (el && el.isConnected) {
      window.setTimeout(() => el.focus(), 0);
    }
  }, []);

  const openCredentialModal = useCallback(() => {
    if (document.activeElement instanceof HTMLElement) {
      credFocusRef.current = document.activeElement;
    }
    setCredentialModalOpen(true);
  }, []);

  const closeCredentialModal = useCallback(() => {
    setCredentialModalOpen(false);
    const el = credFocusRef.current;
    credFocusRef.current = null;
    if (el && el.isConnected) {
      window.setTimeout(() => el.focus(), 0);
    }
  }, []);

  const openRevisionModal = useCallback((docId: string) => {
    if (document.activeElement instanceof HTMLElement) {
      revFocusRef.current = document.activeElement;
    }
    setRevisionDocId(docId);
  }, []);

  const closeRevisionModal = useCallback(() => {
    setRevisionDocId(null);
    const el = revFocusRef.current;
    revFocusRef.current = null;
    if (el && el.isConnected) {
      window.setTimeout(() => el.focus(), 0);
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  scopeRef.current = scope;
  saveCredentialsRef.current = saveCredentials;

  useEffect(() => {
    const ctrl = new AbortController();
    void apiClient.getOidcBrowserConfig(ctrl.signal).then((cfg) => {
      if (!ctrl.signal.aborted) {
        setOidcConfig(cfg);
      }
    });
    return () => {
      ctrl.abort();
    };
  }, []);

  useEffect(() => {
    if (oidcCallbackHandledRef.current) return;
    oidcCallbackHandledRef.current = true;
    const callback = consumeOidcCallbackParams();
    if (!callback) return;

    if (callback.error) {
      clearOidcTransaction();
      const desc = callback.errorDescription || callback.error;
      oidcErrorActiveRef.current = true;
      setAuthError(`企业 SSO 登录未完成：${desc}`);
      return;
    }

    if (!callback.code) return;
    const tx = callback.state ? loadAndConsumeOidcTransaction(callback.state) : null;
    if (!tx) {
      clearOidcTransaction();
      oidcErrorActiveRef.current = true;
      setAuthError("企业 SSO 登录校验失败：state 不匹配或登录事务已过期，请重新发起登录。");
      return;
    }

    // Do NOT abort/discard a single-use authorization code exchange on React 18 StrictMode's
    // simulated unmount #1. Check mountedRef.current when settling so mount #2 receives the
    // token and clears oidcBusy cleanly.
    setOidcBusy(true);
    oidcErrorActiveRef.current = false;
    setAuthError(null);
    void exchangeOidcAuthorizationCode({ code: callback.code, transaction: tx })
      .then((result) => {
        if (!mountedRef.current) return;
        saveCredentialsRef.current(result.token, scopeRef.current, "bearer");
      })
      .catch((err) => {
        if (!mountedRef.current) return;
        oidcErrorActiveRef.current = true;
        setAuthError(err instanceof Error ? err.message : "企业 SSO 登录令牌交换失败，请重试。");
      })
      .finally(() => {
        if (mountedRef.current) {
          setOidcBusy(false);
        }
      });
  }, []);

  const startOidcLogin = useCallback(async () => {
    if (!oidcConfig?.enabled) {
      oidcErrorActiveRef.current = true;
      setAuthError("当前环境未启用浏览器 OIDC SSO 登录，请联系管理员配置 GATEWAY_OIDC_BROWSER_*。");
      return;
    }
    setOidcBusy(true);
    oidcErrorActiveRef.current = false;
    setAuthError(null);
    try {
      const redirectUri = resolveOidcRedirectUri(oidcConfig.redirect_path);
      const { authorizeUrl } = await createOidcAuthorizationRequest(oidcConfig, { redirectUri });
      window.location.assign(authorizeUrl);
    } catch (err) {
      setOidcBusy(false);
      oidcErrorActiveRef.current = true;
      setAuthError(err instanceof Error ? err.message : "无法发起企业 SSO 登录，请检查 OIDC 配置。");
    }
  }, [oidcConfig]);

  useEffect(() => {
    return () => {
      stopStopwatch();
      qaAbortRef.current?.abort();
      readinessAbortRef.current?.abort();
      overviewAbortRef.current?.abort();
      authMeAbortRef.current?.abort();
    };
  }, [stopStopwatch]);

  const updateQaDraft = useCallback((patch: Partial<QaDraft>) => {
    setQaDraft((prev) => ({ ...prev, ...patch }));
  }, []);

  const clearQaError = useCallback(() => setQaError(null), []);

  const cancelQa = useCallback(() => {
    if (!qaAbortRef.current) return;
    const ctrl = qaAbortRef.current;
    qaAbortRef.current = null;
    stopStopwatch();
    setQaRunning(false);
    setQaStage(null);
    setQaStagesSeen([]);
    setQaStreamStructured(null);
    setQaStreamHighlights([]);
    setQaStreamText("");
    setQaStreamNotice(null);
    setQaError(makeCancelledWaitError());
    ctrl.abort();
  }, [stopStopwatch]);

  const submitQa = useCallback(
    async (overrideQuery?: string, overrideTopK?: number) => {
      if (qaRunning) return;
      const queryText = (overrideQuery ?? qaDraft.query).trim();
      if (!queryText) {
        setQaError(makeEmptyQueryError());
        return;
      }
      if (overrideQuery !== undefined) {
        setQaDraft((prev) => ({ ...prev, query: overrideQuery }));
      }
      const rawTopK = overrideTopK !== undefined ? overrideTopK : qaDraft.topK;
      const clampedTopK = Math.max(1, Math.min(50, Math.round(rawTopK || 5)));
      if (clampedTopK !== qaDraft.topK) {
        setQaDraft((prev) => ({ ...prev, topK: clampedTopK }));
      }
      const submittedVerifyAnswer = qaDraft.verifyAnswer;
      const submittedExperimentId = qaDraft.experimentId;
      const submittedAllowCrossDocJoin = qaDraft.allowCrossDocJoin;

      const controller = new AbortController();
      qaAbortRef.current = controller;
      setQaError(null);
      setQaStage(null);
      setQaStagesSeen([]);
      setQaStreamStructured(null);
      setQaStreamHighlights([]);
      setQaStreamText("");
      setQaStreamNotice(null);
      setQaRunningVerifyAnswer(submittedVerifyAnswer);
      setQaRunning(true);
      setQaElapsedSec(0);
      const startedMs = performance.now();
      stopStopwatch();
      qaTimerRef.current = window.setInterval(() => {
        setQaElapsedSec(Math.floor((performance.now() - startedMs) / 1000));
      }, 250);

      let latestHighlights: EvidenceHighlightItem[] = [];
      try {
        const res = await apiClient.postAnswerStream(
          {
            query: queryText,
            caller_scope_filter: scope,
            verify_answer: submittedVerifyAnswer,
            experiment_id: submittedExperimentId,
            top_k: clampedTopK,
            allow_cross_doc_join: submittedAllowCrossDocJoin,
            conversation_history: qaConversationTurns.slice(-6),
          },
          {
            signal: controller.signal,
            scope,
            onStage: (evt) => {
              if (qaAbortRef.current !== controller || controller.signal.aborted) return;
              setQaStage(evt);
              setQaStagesSeen((prev) =>
                prev.includes(evt.stage) ? prev : [...prev, evt.stage],
              );
            },
            onStructured: (evt) => {
              if (qaAbortRef.current !== controller || controller.signal.aborted) return;
              setQaStreamStructured(evt);
            },
            onEvidence: (evt) => {
              if (qaAbortRef.current !== controller || controller.signal.aborted) return;
              latestHighlights = evt.highlights;
              setQaStreamHighlights(evt.highlights);
            },
            onToken: (evt) => {
              if (qaAbortRef.current !== controller || controller.signal.aborted) return;
              if (evt.delta) {
                setQaStreamText((prev) => prev + evt.delta);
              }
            },
            onRevised: (evt) => {
              if (qaAbortRef.current !== controller || controller.signal.aborted) return;
              const nextText = evt.mechanism_answer_text ?? evt.answer_text;
              if (typeof nextText === "string") {
                setQaStreamText(nextText);
              }
              const patchCount = evt.verification_patch_count;
              const msg =
                typeof patchCount === "number" && patchCount > 0
                  ? `二阶段核验已自动纠偏 ${patchCount} 处表述，回答内容已平滑更新。`
                  : "二阶段事实核验已修订流式初稿，回答内容已平滑更新。";
              setQaStreamNotice({ kind: "revised", message: msg, patchCount });
            },
            onAbstained: (evt) => {
              if (qaAbortRef.current !== controller || controller.signal.aborted) return;
              if (typeof evt.answer_text === "string") {
                setQaStreamText(evt.answer_text);
              }
              setQaStreamNotice({
                kind: "abstained",
                message: evt.abstention_reason
                  ? `二阶段核验后触发诚实拒答（原因：${evt.abstention_reason}）。`
                  : "二阶段核验确认证据不足，已自动切换为诚实拒答。",
              });
            },
          },
        );
        if (qaAbortRef.current !== controller || controller.signal.aborted) return;

        setQaResult(res.data);
        setQaViewingHistory(false);
        setQaHighlights(latestHighlights);
        setQaResultVerifyAnswer(submittedVerifyAnswer);
        setQaRequestId(res.requestId);
        setQaElapsedMs(res.elapsedMs);
        setQaStreamStructured(null);
        setQaStreamHighlights([]);
        setQaStreamText("");

        const gatedRows = res.data.query_response?.gated_structured_facts?.rows ?? [];
        const uniqueGrades = Array.from(
          new Set(gatedRows.map((r) => r.canonical_grade).filter(Boolean)),
        ).slice(0, 20);
        const uniqueFamilies = Array.from(
          new Set(gatedRows.map((r) => r.polymer_family).filter(Boolean)),
        ).slice(0, 10);
        const uniqueProps = Array.from(
          new Set(gatedRows.map((r) => r.property_name_std).filter(Boolean)),
        ).slice(0, 20);
        const condStates = Array.from(
          new Set(
            gatedRows
              .map((r) => r.conditions?.condition_state)
              .filter((s): s is "dry" | "conditioned" | "unspecified" => Boolean(s) && s !== "unspecified"),
          ),
        );
        const summarySource =
          res.data.answer_text?.trim() ||
          res.data.mechanism_answer_text?.trim() ||
          res.data.structured_answer_text?.trim() ||
          "";
        const nextTurn: ConversationTurnPayload = {
          query: queryText,
          answer_summary: summarySource.slice(0, 360),
          mode: res.data.route.mode,
          grades: uniqueGrades,
          polymer_families: uniqueFamilies,
          properties: uniqueProps,
          condition_state: condStates.length === 1 ? condStates[0] : null,
        };
        setQaConversationTurns((prev) => [...prev, nextTurn].slice(-10));
        const entry: QaHistoryEntry = {
          id: `hist_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
          timestamp: new Date().toISOString(),
          query: queryText,
          verifyAnswer: submittedVerifyAnswer,
          experimentId: submittedExperimentId,
          topK: clampedTopK,
          allowCrossDocJoin: submittedAllowCrossDocJoin,
          mode: res.data.abstained ? "abstain" : res.data.route.mode,
          abstained: res.data.abstained,
          elapsedMs: res.elapsedMs,
          requestId: res.requestId,
          response: res.data,
          highlights: latestHighlights,
        };
        setActiveHistoryId(entry.id);
        setQaHistory((prev) => {
          const next = [entry, ...prev].slice(0, MAX_HISTORY_ITEMS);
          saveHistory(next);
          return next;
        });
      } catch (err) {
        if (qaAbortRef.current !== controller || controller.signal.aborted) return;
        if (err instanceof ApiClientError) {
          setQaError(err.structured);
        } else {
          setQaError({
            kind: "network",
            step: "查询结果未知",
            reason: "与知识库网关的连接中断或超时，无法确认服务端是否已完成处理",
            impact: "你的页面输入已保留，知识库只读查询不会修改库内数据",
            nextStep: "请先点击顶部就绪状态检查服务连通性，确认正常后重新提交。",
            retryable: true,
          });
        }
      } finally {
        if (qaAbortRef.current === controller) {
          qaAbortRef.current = null;
          stopStopwatch();
          setQaRunning(false);
          setQaStage(null);
          setQaStagesSeen([]);
          setQaStreamStructured(null);
          setQaStreamHighlights([]);
          setQaStreamText("");
        }
      }
    },
    [qaDraft, qaRunning, scope, stopStopwatch, qaConversationTurns],
  );

  const startNewQa = useCallback(() => {
    if (qaRunning) return;
    setQaDraft((prev) => ({ ...prev, query: "" }));
    setQaResult(null);
    setQaResultVerifyAnswer(null);
    setQaHighlights([]);
    setQaStreamNotice(null);
    setQaConversationTurns([]);
    setQaError(null);
    setQaRequestId(null);
    setQaElapsedMs(null);
    setActiveHistoryId(null);
    setQaViewingHistory(false);
    setQaFocusNonce((prev) => prev + 1);
  }, [qaRunning]);

  const consumeQaFocus = useCallback(() => {
    setQaFocusNonce(0);
  }, []);

  const selectHistoryItem = useCallback(
    (id: string) => {
      if (qaRunning) return;
      const target = qaHistory.find((h) => h.id === id);
      if (!target) return;
      setActiveHistoryId(target.id);
      setQaViewingHistory(true);
      setQaFocusNonce(0);
      setQaError(null);
      setQaStage(null);
      setQaStagesSeen([]);
      setQaStreamStructured(null);
      setQaStreamHighlights([]);
      setQaStreamText("");
      setQaStreamNotice(null);
      setQaConversationTurns([]);
      setQaHighlights(target.highlights ?? []);
      setQaDraft({
        query: target.query,
        verifyAnswer: target.verifyAnswer,
        experimentId: target.experimentId,
        topK: target.topK,
        allowCrossDocJoin: target.allowCrossDocJoin,
      });
      setQaResult(target.response);
      setQaResultVerifyAnswer(target.verifyAnswer);
      setQaRequestId(target.requestId);
      setQaElapsedMs(target.elapsedMs);
    },
    [qaHistory, qaRunning],
  );

  const polymerFamilies = useMemo(() => {
    if (catalogOverview?.polymer_families && catalogOverview.polymer_families.length > 0) {
      return catalogOverview.polymer_families;
    }
    return EXTENDED_POLYMER_FAMILIES;
  }, [catalogOverview]);

  const propertyVocabulary = useMemo(() => {
    if (catalogOverview?.property_vocabulary && catalogOverview.property_vocabulary.length > 0) {
      return catalogOverview.property_vocabulary;
    }
    return EXTENDED_PROPERTY_VOCABULARY;
  }, [catalogOverview]);

  const canWrite = useMemo(() => {
    if (authError || authMeLoading) {
      return false;
    }
    if (!authMe || authMe.auth_mode === "none" || !authMe.authenticated) {
      return true;
    }
    return authMe.can_write !== false;
  }, [authMe, authError, authMeLoading]);

  const canAdmin = useMemo(() => {
    if (authError || authMeLoading || !authMe) return false;
    if (authMe.auth_mode === "none") return true;
    return Boolean(authMe.authenticated && authMe.can_admin);
  }, [authMe, authError, authMeLoading]);

  const value = useMemo<PortalContextValue>(
    () => ({
      palette,
      setPalette,
      scope,
      credVersion,
      hasApiKey,
      authTokenType,
      authMe,
      authMeLoading,
      authError,
      oidcConfig,
      oidcBusy,
      startOidcLogin,
      canWrite,
      canAdmin,
      refreshAuthMe,
      saveCredentials,
      resetCredentials,
      readiness,
      readinessInitialized,
      readinessLoading,
      readinessError,
      refreshReadiness,
      catalogOverview,
      catalogOverviewLoading,
      catalogOverviewError,
      refreshCatalogOverview,
      polymerFamilies,
      propertyVocabulary,
      evidenceTarget,
      openEvidence,
      closeEvidence,
      credentialModalOpen,
      openCredentialModal,
      closeCredentialModal,
      revisionDocId,
      openRevisionModal,
      closeRevisionModal,
      qaDraft,
      updateQaDraft,
      qaRunning,
      qaRunningVerifyAnswer,
      qaElapsedSec,
      qaStage,
      qaStagesSeen,
      qaStreamStructured,
      qaStreamHighlights,
      qaStreamText,
      qaStreamNotice,
      qaConversationTurns,
      qaHighlights,
      qaError,
      qaResult,
      qaResultVerifyAnswer,
      qaRequestId,
      qaElapsedMs,
      activeHistoryId,
      qaViewingHistory,
      qaFocusNonce,
      qaHistory,
      submitQa,
      cancelQa,
      startNewQa,
      consumeQaFocus,
      selectHistoryItem,
      clearQaError,
    }),
    [
      palette,
      setPalette,
      scope,
      credVersion,
      hasApiKey,
      authTokenType,
      authMe,
      authMeLoading,
      authError,
      oidcConfig,
      oidcBusy,
      startOidcLogin,
      canWrite,
      canAdmin,
      refreshAuthMe,
      saveCredentials,
      resetCredentials,
      readiness,
      readinessInitialized,
      readinessLoading,
      readinessError,
      refreshReadiness,
      catalogOverview,
      catalogOverviewLoading,
      catalogOverviewError,
      refreshCatalogOverview,
      polymerFamilies,
      propertyVocabulary,
      evidenceTarget,
      openEvidence,
      closeEvidence,
      credentialModalOpen,
      openCredentialModal,
      closeCredentialModal,
      revisionDocId,
      openRevisionModal,
      closeRevisionModal,
      qaDraft,
      updateQaDraft,
      qaRunning,
      qaRunningVerifyAnswer,
      qaElapsedSec,
      qaStage,
      qaStagesSeen,
      qaStreamStructured,
      qaStreamHighlights,
      qaStreamText,
      qaStreamNotice,
      qaConversationTurns,
      qaHighlights,
      qaError,
      qaResult,
      qaResultVerifyAnswer,
      qaRequestId,
      qaElapsedMs,
      activeHistoryId,
      qaViewingHistory,
      qaFocusNonce,
      qaHistory,
      submitQa,
      cancelQa,
      startNewQa,
      consumeQaFocus,
      selectHistoryItem,
      clearQaError,
    ],
  );

  return <PortalContext.Provider value={value}>{children}</PortalContext.Provider>;
};

export function usePortal(): PortalContextValue {
  const ctx = useContext(PortalContext);
  if (!ctx) {
    throw new Error("usePortal must be used inside PortalProvider");
  }
  return ctx;
}
