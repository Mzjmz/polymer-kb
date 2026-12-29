# Wave 7E 优化设计方案：零精度损失极速响应与全模式真 Token 级流式体验包

> [!NOTE]
> **M1 Headless 归档声明**：本文为 Wave 7E 历史设计文档。其中 Track 7E-3 涉及的仓内 `web/`、`web/dist` 与 `src/polymer_kb/api/ui.py` 已迁至独立上层工作台仓库 **`polymer-studio`**（`apps/portal`），并于 M1 从 `polymer-kb` 彻底移除，不再作为本仓交付物；后端流式与检索加速设计及历史验收口径保持不变。

> **状态**：待开工设计方案（已在 `.awr/intake/work-ledger.yaml` 登记为 `W7E-01` / `W7E-02` / `W7E-03`，状态 `ready`）
> **基线**：`main @ 2387566`（`GW-06` 已完成并接入 React V3 阶段进度流，`1008+` Python 单测、`web` 单测与构建全绿、冻结 `v1` 对账 `total_diff=0`）
> **治理铁律**：严格执行 **AWR 全流程闭环 + `Neon (XHigh)` 做大脑 + `Helium (High)` 并发开发 + `Helium (XHigh)` 挑刺复审**，严守 `src/` 与 `eval/` 零 `import awr`。

---

## 一、实测痛点诊断与架构红线

### 1.1 27.02 秒冷查询逐阶段实测剖析（2026-12-23 本机实测）

对截图中的 Mode C 混合双轨问句：
> `筛选干态拉伸强度不低于 190 MPa 的 PA66 牌号，并解释玻纤增强对拉伸与冲击性能的机理影响`

在无缓存条件下逐阶段计时定位出四层叠加瓶颈：

| 阶段 | 当前耗时 | 问题根因 | 代码定位 |
| --- | ---: | --- | --- |
| 1. Mode A 硬门控查表 | `~15 ms` | 本身极快，但结果被整包扣押 | `src/polymer_kb/query/pg_gate.py` |
| 2. 检索阶段（Mode C） | `3.7 ~ 4.7 s` | 串行发起 **3 次 Embedding + 3 次 Rerank**：① `_run_gate()` 默认跑了 Mode C 根本不用的 `_supplementary()`；② Tier-1 / Tier-2 机理子问句串行向量化与检索 | `src/polymer_kb/query/retriever.py:730-771` |
| 3. Stage 1 + Stage 2 生成与核验 | `11 ~ 22 s` | `DashScopeClient` 无 `stream=True`，非流式憋完 600–700 字（`~10.5 s`）后再串行跑 Stage 2（`pass ~0.6–1.5 s`，触发 `patch` 可达 `6–10 s`） | `src/polymer_kb/clients/dashscope.py:667-723`、`answerer.py` |
| 4. 前端交互等待 | 白屏 `15 ~ 27 s` | `GW-06` 虽已接入 `stage` 阶段进度条，但仍必须等 `done` 整包回来才渲染 Mode A 表格与正文，用户长时间看不到任何有效信息 | `web/src/api/client.ts:411-555`、`PortalContext.tsx:444` |

此外，其余三种模式存在同类可无损消除的损耗：
- **Mode A**：PostgreSQL 只要 `15 ms`，但默认 `fetch_mode_a_supplementary_context=True` 每次都顺带发云端 Embedding + Milvus + Rerank（白耗 `0.5 ~ 2.5 s`）；
- **Mode B**：单次检索仅 `~1.44 s`，大头全是双阶段非流式等待（`12 ~ 25 s`）；
- **Mode D**：快照（`~20 ms`）+ DoE（`~10 ms`）被迫等外部文献检索与 4 章节非流式长方案（`15 ~ 30 s`）。

### 1.2 对抗评审确立的「零舍本逐末」硬红线

经本机实测与独立 `Helium (XHigh)` 对抗架构评审，**明确否决**四类“看似很美实则伤精度或破环境”的方案（并永久记档避坑）：
- ❌ **不做稠密向量语义缓存**：本机实测 DashScope `text-embedding-v3` 对反向因果问句 `增大转速、减小加料量如何提高 SME？` vs `增大转速、增大加料量如何提高 SME？` 相似度高达 **`0.9710`（> 0.96）**，极性坍缩会制造确定性谎言。
- ❌ **不做离线 LLM 因果超图替代机理问答**：本质是“用 LLM 审 LLM”，会把抽取错误永久固化进数据库且无法无损表达倒 U 型非单调规律。
- ❌ **不做本地 NLI 模型替代 Stage 2**：无 GPU + `OMP_NUM_THREADS=1` + 网关 `1 GB` 内存限制下比云端更慢且 OOM，且对“括号虚构举例”“程度升级”存在结构性 `Neutral` 漏检盲区。
- ❌ **不做本地 ColBERT / BGE-M3 MaxSim**：当前 `Milvus v2.5.4` 无原生 `MAX_SIM` 多向量索引，100 篇 1024 维词元向量会吃 `4–16 GB` 直接击穿 `4 GB` 容器上限。

**Wave 7E 绝对不可突破的 6 条底线**：
1. **默认生产模型坚守 `qwen-plus` + `temperature=0.0` + 完整 Stage 2 二阶段事实核验**，绝不靠降级小模型或暗中跳过核验换速度。
2. **零新增重型 ML 依赖**（保持 `pyproject.toml` 轻量化，网关内存稳守 `< 1 GB`）。
3. **零数据库 Schema 变更**（严禁修改 `sql/001`–`004` 与冻结 `data/eval/*`、默认 `polymer_kb` 库）。
4. **严守契约兼容**：OpenAPI 严格保持 **15 路径**（所有流式端点 `include_in_schema=False`）、FastMCP 严格 **4 工具**、`GET /healthz` 保持 **零 IO**、`/api/v1/answer/stream` 100% 向下兼容既有 `stage` / `done` / `error` 帧。
5. **科学防误导交互**：流式展示 Stage 1 机理正文时，前端必须显式展示「草稿待核验」徽章，绝不把未核验正文伪装为已核验定论。
6. **物理隔离**：`src/polymer_kb/` 与 `eval/` 严禁出现任何 `import awr`。

---

## 二、目标架构与端到端时序

```mermaid
sequenceDiagram
    participant UI as React V3 / Legacy UI
    participant API as FastAPI SSE (/api/v1/answer/stream)
    participant Cache as Exact Cache + Embed LRU
    participant PG as PostgreSQL (Mode A Gate)
    participant Ret as Milvus + Reranker (Mode B)
    participant LLM as DashScope stream_chat (qwen-plus)
    participant Lint as Symbolic Linter (<1ms) + Stage 2

    UI->>API: POST /api/v1/answer/stream
    API-->>UI: event: stage (routing, <10ms)
    API->>Cache: 规范化精确键查询 (scope + corpus_gen_id)
    alt 精确缓存命中
        Cache-->>API: 已核验完整 AnswerResponse
        API-->>UI: event: done (<50ms)
    else 缓存未命中 (冷查询)
        par Mode C 并行双轨
            API->>PG: 硬门控 SQL 查表 (~15ms)
            PG-->>API: GatedQueryResult
            API-->>UI: event: structured (<100ms 先渲染物性表!)
        and
            API->>Ret: Tier-1/2 单次 Batch Embed + 检索精排 (~0.6-0.9s)
            Ret-->>API: Top-5 parsed_blocks + 零LLM句窗直摘
            API-->>UI: event: evidence (<10ms 推送原文直摘对照卡)
        end
        API-->>UI: event: stage (synthesizing)
        API->>LLM: stream_chat (stream=True, temperature=0)
        loop Token 逐字流出 (TTFT ~1.2s)
            LLM-->>API: delta token
            API-->>UI: event: token (顶部挂黄色「待二阶段核验」徽章)
        end
        API->>Lint: <1ms 确定性符号预检 (新数值/化学式/程度升级词)
        API-->>UI: event: stage (verifying)
        Lint->>LLM: Stage 2 diff 核验 (携带紧凑 lint_hints)
        LLM-->>API: pass / patch
        API->>Cache: 写入精确缓存与磁盘缓存
        API-->>UI: event: done (终稿 + verification_status + patch_count)
    end
```

---

## 三、三轨详细实施方案（零重叠文件域，支持并发开发）

### Track 7E-1 (`W7E-01`)：检索瘦身并行 + 严格精确缓存 + 连接预热

**目标**：Mode A 冷查询 `< 50 ms`、Mode C 检索由 `3.7~4.7 s → < 0.8 s`、重复提问 `< 50 ms`，零精度回退。

**文件所有权**：
- `src/polymer_kb/query/retriever.py`
- `src/polymer_kb/api/schemas.py`
- `src/polymer_kb/api/service.py`（仅检索配置、精确缓存与连接预热段；与 Track 2 清晰分界或串行合入）
- `src/polymer_kb/clients/dashscope.py`（仅 Embedding 内存 LRU 与 HTTP Keep-Alive；或将 `dashscope.py` 全部归 Track 2，由大脑统筹顺序）
- `tests/test_wave7e_retrieval_speed.py`（新增）

**核心设计细节**：
1. **Mode C 彻底禁止多余 `_supplementary()`**：
   - 在 `HybridRetriever.query()` 中（`retriever.py:730`），当 `decision.mode == "C"` 时，传入 `_run_gate()` 的配置强制 `replace(cfg, fetch_mode_a_supplementary_context=False)`。
   - 效果：直接砍掉第 1 次无效的云端 Embedding + Milvus + Rerank（冷连接省 `1.5 ~ 2.4 s`，热连接省 `~0.4 s`），且因为 Mode C 合成阶段本来就不使用 `supplementary_context`，**结果 100% 字节级等价**。
2. **Mode C 硬门控与文献机理真并行 + Tier-1/2 单次 Batch Embedding**：
   - 将 `_extract_mechanism_subquery_parts(query_text)` 提取出的 `[mech_with_family, raw_mech_clause]` 提前合并为**一次** `embed_fn(unique_queries)` 批量调用（`DashScopeClient.embed_texts` 原生支持批量数组一次 HTTP 往返！），消除第 2 次独立 Embedding RTT。
   - 使用轻量化 `ThreadPoolExecutor(max_workers=2)` 让 PostgreSQL `_run_gate()` 与提前向量化/文献检索并发启动：
     - 若 `_run_gate()` 迅速完成且 `not gated.abstained`，立刻可通过可选回调 `on_structured(gated, decision)` 提前发出 Mode A 表格（无需等待文献精排与 LLM）；
     - 若 `_run_gate()` 拒答（`gated.abstained`），直接丢弃文献分支并返回门控拒答结果，**100% 严守 PRD「硬门控失败必须拒答」铁律**。
   - 文献分支按 Tier-1 → Tier-2 → Tier-3 顺序复用预计算好的向量（命中 Tier-1 则零额外请求；回退 Tier-2 直接命中内存已算好的第 2 个向量，零额外 Embedding RTT）。
3. **Mode A 默认懒加载补充上下文（兼顾既有消融测试）**：
   - `RetrievalConfig` 类本身保持默认兼容（确保历史 `E0–E4b` 单元测试零破坏），在 API 传输层 `RoutedQueryRequest` / `AnswerRequest`（`api/schemas.py:130`）将 `fetch_mode_a_supplementary_context: bool = False` 设为默认关闭（显式传 `true` 时仍完整拉取，前端可按需提供“加载补充上下文”开关）。
   - 效果：默认 Mode A 提问彻底跳过云端向量化与 Milvus，回到 **`15 ~ 50 ms` 毫秒级秒出**。
4. **内存 Embedding LRU + 严格规范化精确回答缓存（替代风险极高的语义缓存）**：
   - **Embedding LRU**（`DashScopeClient` 内加线程安全有界 `OrderedDict`，上限 2,048 条，键为 `(model_id, dimensions, text)`）：消除高频子问句的磁盘读取与重复 HTTP。
   - **严格精确回答缓存**（`PolymerKBService` 内有界 `OrderedDict`，上限 512 条，支持显式禁用）：
     - **严禁做向量近似匹配！** 缓存键严格绑定全部隔离与时效维度：
       `(scope_tag, corpus_gen_id, nfkc_casefold_collapsed_query, polymer_family, doc_type, grade, allow_cross_doc_join, min_trust_level, verify_answer, top_k, experiment_id, fetch_supp, prompt_versions)`；
     - `corpus_gen_id` 轻量取自 PG `SELECT COALESCE(MAX(updated_at), 'epoch'), COUNT(*) FROM raw_documents WHERE scope_tag = %(scope)s`（`< 1 ms` 索引查询，或写入路径触发版本号自增），确保**只要该作用域入库/更新/审核了任何 1 篇文档，旧缓存 `O(1)` 自动失效**，绝不跨租户泄漏，绝不返回过时证据，绝无反向极性误撞！
   - 注意：多轮对话（`conversation_history` 非空）以解析后的 `effective_query` 参与构键，并在返回时正确保留 `display_query` 与 `resolved_query`。
5. **HTTP 长连接预热**：
   - `DashScopeClient` 默认启用 `httpx.Limits(max_keepalive_connections=16, max_connections=32, keepalive_expiry=60.0)`，避免冷查询首次连接反复握手。

---

### Track 7E-2 (`W7E-02`)：DashScope 真 Token 流式 + `<1 ms` 符号预检 + 全模式增量 SSE

**目标**：打通真 `stream=True` Token 级流式（`TTFT ~1.0–1.8 s`），接入 `< 1 ms` 确定性符号预检增强 Stage 2，同步打通 OpenAI `/v1` 与 Mode D 流式。

**文件所有权**：
- `src/polymer_kb/clients/dashscope.py`
- `src/polymer_kb/query/answerer.py`
- `src/polymer_kb/api/streaming.py`
- `src/polymer_kb/api/openai_compat.py`
- `src/polymer_kb/experiments/advisor.py` & `src/polymer_kb/api/wave6d.py`（Mode D 流式）
- `tests/test_wave7e_token_streaming.py`（新增）

**核心设计细节**：
1. **`DashScopeClient.stream_chat(...)`（真流式 + 缓存完全一致）**：
   - 严格沿用 `_require_zero_temperature(temperature)` 与 `compute_extraction_cache_key(...)`：
     - **缓存命中**：零 HTTP，将已缓存的 `content` 按轻粒度切片平滑 yield 给回调，保持流式协议一致；
     - **离线模式未命中**：抛出 `CacheMissInOfflineModeError`（与 `extract_structured` 一致）；
     - **在线未命中**：以 `body["stream"] = True` 调用 `httpx.Client.stream("POST", ...)`，逐行解析 SSE `data: {...}` 帧，提取 `choices[0].delta.content` 实时回调 `on_token(delta)` 并检查 `cancel_event`（客户端断开立即终止上游连接，省 Token + 立刻释放并发信号量！）；
     - **完整结束后原子落盘**：仅当流正常到达 `[DONE]` / `finish_reason` 才写入磁盘缓存（中断/取消的半截文本**绝不落盘**），保证与非流式 `extract_structured` 缓存完全互通。
2. **`< 1 ms` 确定性符号预检 Linter（`answerer.py`）**：
   - 在 Stage 1 完成、`verify_fn` 调用前执行纯 Python 确定性扫描（零外部依赖，耗时 `< 1 ms`），产出最多 5 条紧凑 `lint_hints` 传给 Stage 2（绝不替代 Stage 2，而是帮 `qwen-plus` 精准“指路扫雷”）：
     1. **原文未出现的新数值/括号举例检测**：抓取草稿中带单位数值或括号举例（如 `（如 300–400 rad/min）`、`>= 300`），核对对应数字串是否出现在被引用段落原文中；缺失即标出 `S{k}: novel number '400' not in cited passage`；
     2. **未出现化学式/官能团检测**：检测形如 `C=O`、`Si-O-Si`、`COOH` 等化学式若原文未出现则标警；
     3. **绝对化程度升级词检测**：检测 `最优 / 最佳 / 完全 / 杜绝 / 无收缩 / 显著提升 / significantly / completely / primarily` 等高危升级词，若被引用段落原文中未出现对应程度词即标警。
   - Stage 2 提示词保持通用简洁，把 `lint_hints` 作为可选 `Pre-check Alerts` 附在 user prompt 末尾，同时保持默认 `qwen-plus` 与 `answer-verify-v6`（若动 system prompt 则干净升至 `answer-verify-v7` 并同步 3 处单测版本字面量）。
3. **零 LLM「原文句窗直摘」提取器（`answerer.py`）**：
   - 仅在已召回的 `Top-5` `mechanism_context` 段落上运行 `< 10 ms` 纯规则提取（零 LLM、零 Milvus 新增索引）：
     - 按问句核心词元（中英文去停用词）为每段句子打分，选出最相关核心句；
     - **强制防断章取义**：若下一句以转折/限定词开头（`但是 / 然而 / 不过 / 当...过大 / 超过 / however / although / whereas / above / excess`），自动将相邻转折句一并收入同一摘录窗！
     - 每条摘录严格绑定 `(doc_id, block_id, page_no, file_name, verbatim_window)`，供前端在 LLM 生成期间实时对照溯源。
4. **升级 `POST /api/v1/answer/stream` 增量 SSE 协议（100% 向下兼容）**：
   - 新增 3 类可选增量事件帧（旧客户端若只听 `stage` / `done` / `error` 会自动忽略新事件，完全不破坏兼容）：
     - `event: structured`：`{"route": ..., "gated_structured_facts": ..., "structured_answer_text": ..., "citations": [...], "elapsed_ms": ...}`（Mode A/C 在 `< 100 ms` 立刻发出）；
     - `event: evidence`：`{"highlights": [{"doc_id", "block_id", "page_no", "file_name", "excerpt"}], "elapsed_ms": ...}`（检索完立刻发出，`< 1 s`）；
     - `event: token`：`{"delta": "...", "stage": "synthesizing", "elapsed_ms": ...}`（Stage 1 逐字实时推送，首字 `TTFT ~1.0–1.8 s`）；
     - `event: done`：完整 `AnswerResponse`（另含扩展只读元数据字段 `verification_status: "verified_pass" | "verified_patched" | "skipped" | "fallback"` 与 `verification_patch_count: int`，不影响既有字段解析）。
5. **OpenAI `/v1/chat/completions` 与 Mode D 流式打通**：
   - `api/openai_compat.py`：`stream=true` 时直接消费 `stream_chat` 的真实 `delta` 流（不再整包算完再按 240 字符假切片），Mode C 同样先流式吐出已验证物性段，再逐字吐出机理段；
   - `api/wave6d.py` + `experiments/advisor.py`：新增 `POST /api/v1/projects/{project_code}/advise/stream`（`include_in_schema=False`，遵守 `api/middleware.py` LLM 并发信号量与课题作用域鉴权）：
     - `< 50 ms` 先发 `event: snapshot`（课题分析快照 + 确定性 DoE 建议）；
     - 外部文献检索完成后发 `event: literature`；
     - 4 章节方案通过 `stream_chat` 逐字发 `event: token`；
     - 完成后运行全部 4 道确定性护栏并发送最终 `event: done`（含 `guardrail_warnings`）。

---

### Track 7E-3 (`W7E-03`)：React V3 门户（`web/`）与旧版控制台（`ui.py`）渐进流式接入

**目标**：无缝承接 `GW-06` 已落地的 `postAnswerStream`，让 Mode C `< 0.1 s` 秒出物性表、`< 1 s` 出原文直摘、`< 1.5 s` 逐字流式渲染机理，并用清晰双态徽章守住“未核验绝不当定论”的科研底线。

**文件所有权**：
- `web/src/api/types.ts`
- `web/src/api/client.ts`
- `web/src/state/PortalContext.tsx`
- `web/src/pages/QaStudioPage.tsx`（及对应 CSS / `web/src/__tests__/pages.test.tsx`）
- `src/polymer_kb/api/ui.py` *(已于 M1 迁入 `polymer-studio` 并移除)*
- `tests/test_wave7e_ui_streaming.py`（新增）
- 重建 `web/dist` *(历史步骤，已随 M1 移除)*

**核心设计细节**：
1. **扩展 `web/src/api/client.ts:postAnswerStream`**：
   - 在已有 `onStage` 基础上，新增可选回调 `onStructured`、`onEvidence`、`onToken`；
   - 继续保持 `404/405` 或非 `text/event-stream` 自动降级回 `postAnswer`，以及 `AbortController` 取消三态完整安全。
2. **渐进式三层渲染状态（`PortalContext.tsx` + `QaStudioPage.tsx`）**：
   - **第一层（`< 0.1 s`）**：收到 `structured` 帧立刻渲染 Mode A 硬门控 `PropertyFactTable`（沿用 `GW-06` 折叠原始机器回显与溯源抽屉），用户立刻可读数值；
   - **第二层（`~0.8 s`）**：收到 `evidence` 帧在侧边或折叠条展示「原文直摘速览」（点击直接打开 `EvidenceDrawer` 定位原文）；
   - **第三层（`~1.2 s` 起）**：收到 `token` 帧逐字追加机理草稿（使用既有纯组件安全渲染 `safeMarkdown.tsx`，**零 `dangerouslySetInnerHTML`**），顶部醒目挂出状态徽章：
     - 生成中（当勾选二阶段核验）：琥珀色 **`机理草稿生成中 · 待二阶段事实核验`**；
     - 核验中：琥珀色 **`正在执行二阶段逐句事实核验…`**；
     - `done` 且 `verified_pass`：绿色 **`已通过二阶段事实核验`**；
     - `done` 且 `verified_patched`：青/琥珀双色 **`已完成二阶段核验 · 已自动纠偏 N 处`**（平滑替换为终稿，避免误读）；
     - `done` 且 `skipped`（用户主动关闭核验）：灰色 **`快速模式 · 未执行二阶段核验`**。
3. **旧版纯 DOM 控制台 `src/polymer_kb/api/ui.py` 同步升级**：
   - 同步消费 `structured` / `token` 帧并更新纯 DOM 徽章（严守 `0 innerHTML` / `0 CDN` / `0 localStorage` / `node --check` 退出码 `0`）；Mode D 页签同步接入 `/advise/stream` 实现看板+DoE 先出、方案逐字流式。

---

## 四、量化验收标准与实测门禁

| 验收项 | 优化前基线 | Wave 7E 验收目标 | 验证方式 |
| --- | --- | --- | --- |
| **Mode A 冷查询延迟** | `0.5 ~ 2.5 s` | **`< 0.08 s`**（典型 `15 ~ 50 ms`） | `stress100` 活库实测 + 单测断言 0 Embed 调用 |
| **Mode C 检索耗时** | `3.7 ~ 4.7 s` | **`< 1.0 s`**（典型 `0.6 ~ 0.9 s`） | `stress100` 活库逐阶段计时 + 单测断言 `0` 次 `_supplementary` |
| **Mode C 物性表首屏可见** | `15 ~ 27 s` | **`< 0.15 s`** | `/api/v1/answer/stream` SSE `structured` 帧时间戳实测 |
| **Mode B / C 机理首字 TTFT** | `12 ~ 27 s` | **`< 2.0 s`**（典型 `1.0 ~ 1.8 s`） | `/api/v1/answer/stream` 首个 `token` 帧时间戳实测 |
| **精确缓存命中响应** | `0.5 ~ 27 s` | **`< 0.05 s`**（反向极性 0 误撞） | 单测验证反向问句/跨作用域/文档更新自动失效 |
| **科学精度防回退** | Mode C 4/4 机理 & 27/27 引用；TDS 21/21 | **100% 持平或更优，0 精度回退** | `stress100` 活库 Mode C 4 用例 + `005` 核验复测 |
| **全仓红线与测试** | `1008+ passed`、`v1 diff=0` | `ruff 0`、`pytest` 全绿、`web` build/test 全绿、`v1 diff=0`、`Helium XHigh APPROVE` | 全量自动化检查 + 本地真实浏览器逐页点检 |

---

## 五、执行节奏与并行边界（待您下令“开工”后启动）

1. **阶段 1（认领 + 并发开发）**：通过 AWR 认领 `W7E-01`、`W7E-02`、`W7E-03`；先并发启动 `W7E-01`（检索/缓存）与 `W7E-02`（流式引擎/符号预检，两者仅 `service.py` 衔接处由 `Neon XHigh` 大脑统一集成），随即启动 `W7E-03`（`web/` + `ui.py`）。
2. **阶段 2（对抗复审与修复）**：移交独立 **`Helium (XHigh)` 挑刺甲方** 对全部流式断连、并发信号量泄漏、取消半截缓存污染、作用域缓存隔离、Mode C 门控拒答泄漏、XSS/DOM 红线做地毯式攻防审计，清零全部 P0/P1 直到终审 `APPROVE`。
3. **阶段 3（活库实测 + AWR 归档）**：在 `polymer_kb_stress100` 上重测截图同一问句（输出逐帧毫秒对比表）+ 全量 `pytest` + `web` 测试构建 + 冻结 `v1 reconcile --check (total_diff=0)` + AWR 证据关单 + `OPTIMIZATION_CHANGELOG.md` 同步 + 推送 GitHub。

---

## 六、中长期可选演进（不放入 Wave 7E，按需另行立项）

- **Mode D 门控代理优化外挂**：在现有纯 `numpy` [doe.py](file:///d:/codeSpace/BigModel/polymer-kb/src/polymer_kb/experiments/doe.py) 中，为 `n < 12` 增补 D-optimal / Maximin 空间填充补点；仅当单课题有效批次数 **`n >= max(12, 2k + 1)`** 时启用纯 `numpy` 约束代理排序（`UL94` 保持独立序数约束、严禁输出 `± MPa` 伪置信区间、零重依赖）。
