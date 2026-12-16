# Polymer-KB 测试验证、100 篇论文对抗压测与三轮迭代优化报告

记录日期：2026-12-16。数字来自下列只读材料，正文不改这些归档：

- 冻结盲测：`data/eval/eval_report_v1_official.md`（批次 `s502o-20261215T131415Z`，git `ef1b46771b11018cebe5083f94de91a2930fc465`）
- 第一轮之后的探索复测：`data/eval/eval_report_exploratory_post_peek.md`（批次 `s502d-20261215T165039Z`，git `86e1b597b3ee924b354f325fc4a9500e3df55786`）
- 100 篇三阶段审计：`data/eval/eval_traces/stress100_audit_report_baseline.md`（2026-12-16T04:48:01Z）、`stress100_audit_report_wave3.md`（2026-12-16T06:42:30Z）、`stress100_audit_report.md`（2026-12-16T07:42:14Z）
- 最终同步快照：`data/eval/eval_traces/stress100_sync.json`（2026-12-16T07:37:53Z）

官方盲测归档保持只读。探索复测使用同一语料锁 `a205e68f82cedc4a3ec14a58da2ed797e29b21c4f0f2b45c7a82eb9001cab4a6` 与同一试题锁 `841140e83c2aa29b313703d130bab899349fef0a63d458cd81a1a53390b25b5e`。两份报告在计分前都调用了 `verify_frozen_corpus()`，`mineru_locked: true`，MinerU 调用次数为 0，冻结库 `total_diff` 为 0。

## 1. 文档概览与核心结论（Executive Summary）

本报告记录两套互补验证体系。

**体系 A（冻结 v1 官方 12-PDF 盲测基准）** 使用 4 份商用 TDS 与 8 篇论文，跑 E0–E4b 共 7 组消融。发布题 38/40 = 95.0%（`blocked_by_review_count = 2`，Review-Gated Coverage 28/30 = 93.3%）。答案模型为 `qwen-plus`（temperature 0），异构忠实度裁判为 `deepseek-v4.1-flash`，跨族核对为 `glm-5`。

**体系 B（100 篇真实高分子论文 + 4 份 TDS = 104 篇大规模隔离压测与 7 项对抗审计）** 语料合计 661 MB、2,170 页：71 篇英文（MDPI / ACS / RSC / SciRep）与 29 篇中文（《中国塑料》），覆盖 12 个高分子子领域。库与集合严格隔离为 `polymer_kb_stress100` 与 `polymer_knowledge_chunks_stress100`。Wave 3 起活动解析块为 19,378，最终同步快照的期望物性卡为 90。相对冻结库验收时的 1,055 个解析块 + 22 张物性卡，实体规模为 (19,378 + 90) / (1,055 + 22) = 19,468 / 1,077 ≈ 18.08 倍。

三轮审计把「能入库」和「敢引用」拆开看，结论如下。

1. 体系 A 的 E4b 结构化精确率由官方盲测 **95.2% (20/21)** 升到探索复测 **100.0% (21/21)**；机理忠实度由 **57.1% (4/7)** 升到 **71.4% (5/7)**；Block MRR@5 由 **0.9000** 升到 **0.9107**。E4b False Admission 保持 0，Citation Validity 保持 100%，检索拒答与端到端拒答保持 **10/10 = 100%**。同一行上的 E4b Block Recall@5 由 **0.9643** 变为 **0.9286**（机理题 Block Recall@5 由 0.8571 变为 0.7143，lookup / interval / comparison 仍为 1.0000）。
2. 体系 B 基线是 parse **104/104**、ingest **97 成功 / 7 失败**（`DashScopeError`）。Wave 3 与 Wave 4 均为 parse **104/104**、ingest **104/104**。
3. 含参数机理题的结构化误杀由 **8/12** 降为 **0/12**；未支持树脂在基线放行了 **17 + 5 + 5 = 27** 行，Wave 3 起这三条查询均为 0 行并拒答。
4. 跨文档牌号碰撞由 Wave 3 的 **7** 降为 Wave 4 的 **0**。抽取物性行由 **729** 增至 **984**；新增行进入 `pending_review`（500 → 755），`auto_approved` 维持 **219**。
5. 12 篇代表论文的异构忠实度由基线 **4/12**（另有 7 条 unfaithful、1 条 abstained）到 Wave 3 **8/12**，再到 Wave 4 **11/12 (91.7%)**。Wave 4 的 9 篇中文题为 **9/9**。唯一仍为 unfaithful 的是英文题 `031`。引用核验三轮均为 100%（47/47、56/56、63/63）。6 条拒答陷阱三轮均为 **6/6**。
6. 压测库上的 TDS 基准三轮保持 `false_admissions=0`、blocked deferrals **2/2**、structured exact **21/21（rate 1.0）**。
7. 最终 `run_sync` 快照里解析块 **19,378 = 19,378**；因重入 8 篇论文产生 13 张旧牌号遗留物性卡（期望 **90**、同步前实际 **103**，`total_diff = 13`），随后紧接执行的 `repair_reconcile` 已将这 13 张旧卡清理至 **`total_diff = 0`**（`19,378 + 90`）；冻结主库 `polymer_kb` 全程保持 **`1,055 + 22, total_diff = 0`**。

### 三轮优化全景总览表

| 轮次 | 提交 | 主题 | 规模 | 单测 |
| --- | --- | --- | --- | --- |
| 第一轮（OPT-1 + OPT-2） | `13cea42` | 精度、检索、解析，加上工程鲁棒性与 `/api/v1/answer`、`/readyz` | 19 个文件，`+3,962 / -234` 行 | `432 → 478` |
| 第二轮（OPT-3） | `d0ce8d5` | 100 篇首次压测与 7 项对抗审计之后，修复 6 个生产缺陷 | 11 个文件，`+3,673 / -103` 行 | `478 → 492` |
| 第三轮（OPT-4） | `6a56806` | 三赛道并行：大表自适应分块、17 族 Schema 与论文短编号隔离、Mode B 二阶段逐句核验 | 15 个文件，`+1,380 / -86` 行 | `492 → 529` |

```mermaid
flowchart LR
  A["体系 A：冻结 12-PDF，E0–E4b，38 题"] --> R["本报告"]
  B["体系 B：104 篇隔离库，7 项审计"] --> R
  R --> O1["OPT-1+2 13cea42"]
  O1 --> O2["OPT-3 d0ce8d5"]
  O2 --> O3["OPT-4 6a56806"]
```

## 2. 第一轮优化（commit `13cea42`｜OPT-1 精度与检索 + OPT-2 鲁棒性与问答 API）

第一轮在冻结语料之上改检索、抽取和在线问答，不重刷官方归档。探索复测的 attested git 是 `86e1b597b3ee924b354f325fc4a9500e3df55786`；OPT-1 与 OPT-2 的提交记录是 `13cea42`。

### 2.1 诊断与改造点

OPT-1 处理四类精度问题。

- 文献噪声：`is_literature_noise_hit` 过滤模板段，检索侧做二阶段过召回，避免噪声块占满 Top-5。
- 多牌号与干湿态：结构化查询携带 `grades`，Mode A 区分干态与湿态；解析入口是 `dashscope_structured_query_parser`。
- 表格文本：`_unwrap_latex_unit` 剥掉 LaTeX 单位包装，脚注标记绑回单元格。
- 指标词表：抽取器显式排除 OOV 指标，避免表头外的列被写成物性。

OPT-2 处理在线路径。

- DashScope 调用使用指数退避重试。
- Milvus `ensure_ready` 做结果缓存；查询向量复用；集合别名使用 30 秒 TTL 缓存。
- 新增 `answerer.py`、`POST /api/v1/answer`、`GET /readyz`。
- `PolymerKBService.close()` 与 FastAPI lifespan 成对释放连接。

两份 12-PDF 报告的 Layer 1 完全相同（续页表合并召回 0/3 = 0.0%，脚注绑定 0/10 = 0.0%，单元格抽取 F1 98.5%，自动通过 86/276 = 31.2%，误自动通过 0/56 = 0.0%，Safe Deferral 121/281 = 43.1%）。探索复测的移动出在 Layer 2 与 Layer 3。

### 2.2 12-PDF 冻结语料官方盲测与第一轮探索复测

E4b 是硬门红线。正式 False Admission 只计禁入牌号、违反谓词的放行行，以及本应拒答的 Mode A 条目上的事实行。`blocked_by_review` 另计，两份报告都是 blocked deferrals **2/2**。

| 指标 | 官方盲测 `eval_report_v1_official.md` | 探索复测 `eval_report_exploratory_post_peek.md` |
| --- | ---: | ---: |
| E4b Doc Recall@5 / MRR@5 / NDCG@5（n=28） | 1.0000 / 1.0000 / 1.0000 | 1.0000 / 1.0000 / 1.0000 |
| E4b Block Recall@5 | 0.9643 | 0.9286 |
| E4b Block MRR@5 | 0.9000 | 0.9107 |
| E4b Block NDCG@5 | 0.9160 | 0.9154 |
| E4b 机理题 Block Recall@5（n=7） | 0.8571 | 0.7143 |
| E2b Block Recall@5（n=28） | 0.6607 | 0.7143 |
| E2b Lookup Block Recall@5（n=6） | 0.3333 | 0.6667 |
| E2b Lookup Block MRR@5 / NDCG@5 | 0.1167 / 0.1696 | 0.1917 / 0.3059 |
| E4b Structured Exact Precision | 95.2% (20/21) | 100.0% (21/21) |
| E4b Mechanism Faithfulness | 57.1% (4/7) | 71.4% (5/7) |
| E4b Citation Validity | 100% (91/91) | 100% (101/101) |
| E4b Retrieval Abstention | 100% (10/10) | 100% (10/10) |
| E4b End-to-end Abstention | 100% (10/10) | 100% (10/10) |
| E4b False Admission（条目 / 行 / 禁入命中） | 0 / 0 / 0 | 0 / 0 / 0 |
| Blocked deferrals | 2/2 | 2/2 |

由 miss 变为 exact 的结构化题是 `test-interval-epoxy-tensile-flexural`（干态拉伸不低于 80 MPa 且弯曲不低于 120 MPa 的环氧牌号）。官方 E4b 该题 `fact = miss`，探索复测为 `exact`，引用仍为 2/2。

机理 4/7 → 5/7 的条目组成同时有进有出，按 `deepseek-v4.1-flash` 逐条记录：

| item_id | 官方 E4b | 探索复测 E4b |
| --- | --- | --- |
| test-mech-002-pc-fr | abstained | unfaithful |
| test-mech-004-adp-surfactant | abstained | faithful |
| test-mech-014-microcapsule | faithful | unfaithful |
| test-mech-028-np-epoxy | abstained | faithful |
| test-mech-041-sjl-pc | faithful | faithful |
| test-mech-080-mwcnt-epoxy | faithful | faithful |
| test-mech-081-aramid-recycle | faithful | faithful |

盲人抽检两份都是 3/7 = 42.9%。跨族一致率由 2/3 = 66.7% 变为 1/3 = 33.3%。人工栏在两份归档里都是未签名空栏。

## 3. 100 篇论文隔离压测架构与 7 项对抗审计设计（`eval/stress100.py`）

压测进程只允许写入隔离库。硬隔离守卫包括：

- 拒绝连接到 `polymer_kb`
- 拒绝集合 `polymer_knowledge_chunks` 与 `polymer_eval_e0_pypdf`
- 不修改 `data/eval` 锁文件
- 不引入 `awr`

四阶段流水线如下。

```mermaid
flowchart TD
  parse["parse：云端解析，落隔离解析块"] --> ingest["ingest：并发预热抽取"]
  ingest --> sync["sync：Outbox 投递 + Reconcile"]
  sync --> audit["audit：7 项取证与红队"]
```

`audit` 与三份报告的章节一一对应：

1. 语料与解析取证（块类型、VARCHAR 截断前溢出）
2. 表格、跨页合并与脚注
3. 抽取、校验器、牌号污染与冲突
4. Mode B 噪声泄漏（`is_literature_noise_hit`）
5. 路由器、硬门与安全（含未支持树脂、TDS 基准）
6. 12 篇代表论文的 Doc Hit@5、引用、异构裁判与延迟
7. 并发 API 负载

### 3.1 首次云端解析抓到的传输故障

首次真实云端解析时，17 篇 4.18–69.9 MB 的大文件经本地代理、由 `httpx` keep-alive 上传阿里云上海 OSS，触发 `SSLV3_ALERT_BAD_RECORD_MAC` 与 `RemoteProtocolError`。Windows 注册表中的系统代理还会让 `httpx(trust_env=True)` 忽略「环境变量已清空」这一事实，请求仍走系统代理。客户端改为 `trust_env=False` 直连后，解析补齐到 **104/104 = 100%**。

三份已归档审计的 parse 行都是 `ok=104 fail=0 skipped=0`。基线 ingest 仍是 `ok=97 fail=7 errors={'DashScopeError': 7}`。解析传输和入库超时是两件分开的事：前者在基线审计前已经补齐到 104 篇解析成功，后者留到 OPT-3.4，见第 4 节。

### 3.2 最终同步与当时的容器占用

`stress100_sync.json`（耗时 12.244 s）：

| 项 | 值 |
| --- | ---: |
| claimed_chunks / folded_events | 1,364 / 1,364 |
| upserted_parsed_chunks | 1,274 |
| deleted_parsed_chunks | 0 |
| upserted_property_cards / deleted_property_cards | 36 / 54 |
| failed_chunks | 0 |
| expected / actual parsed chunks | 19,378 / 19,378 |
| expected / actual property cards | 90 / 103 |
| missing cards | 0 |
| extra cards | 13 |
| repaired_upserts / repaired_deletes | 0 / 0 |
| total_diff | 13 |

多出的 13 张卡 id 为：`card_grade_13d28fed9bec_doc_e56002f10414`、`card_grade_1cb7637b6957_doc_e56002f10414`、`card_grade_1ce8980ebe01_doc_535870a926b0`、`card_grade_3b96fc064fa8_doc_e56002f10414`、`card_grade_41242b9fae56_doc_e56002f10414`、`card_grade_568db4216936_doc_e56002f10414`、`card_grade_5b840157e7e8_doc_e56002f10414`、`card_grade_71e769095923_doc_e56002f10414`、`card_grade_ad328846aa18_doc_e56002f10414`、`card_grade_d34beeb70cdd_doc_e56002f10414`、`card_grade_e72d310dbb21_doc_e56002f10414`、`card_grade_e8bc163c82ee_doc_e56002f10414`、`card_grade_ec18eac8d758_doc_e56002f10414`。其中 12 张属于 `doc_e56002f10414`（`074` 篇重入前的未加命名空间旧短码卡），1 张属于 `doc_535870a926b0`（`072` 篇重入前的旧 `PEEK` 卡）。在 `run_sync` 写出本快照后，验证脚本随即执行 `repair_reconcile` 删除了这 13 张陈旧物性卡，使压测集合在审计前达到 `parsed=19,378, cards=90, total_diff=0`。

同一快照里的本项目容器：

| 容器 | CPU | 内存 | 网络 I/O |
| --- | ---: | --- | --- |
| polymer-kb-milvus | 5.68% | 905.5MiB / 4GiB（22.11%） | 1.15GB / 827MB |
| polymer-kb-postgres | 2.99% | 89.05MiB / 1GiB（8.70%） | 80.6MB / 207MB |
| polymer-kb-minio | 0.03% | 156.9MiB / 1GiB（15.33%） | 799MB / 1.02GB |
| polymer-kb-etcd | 4.38% | 50.42MiB / 512MiB（9.85%） | 11MB / 8.93MB |

## 4. 第二轮优化（commit `d0ce8d5`｜OPT-3：100 篇首测抓出的 6 大真实缺陷与根治）

对照文件是基线审计（04:48Z）与 Wave 3 审计（06:42Z）。Wave 3 的库已经是 104 篇全部入库后的状态。

### OPT-3.1 未支持树脂家族静默丢过滤

**现象。** 基线对三条未支持家族查询走了 Mode A 且未拒答：`PLA tensile strength >= 60 MPa` 返回 17 行，`PA6 干态拉伸强度大于 80 MPa 的牌号有哪些？` 返回 5 行，`polysulfone glass-transition temperature >= 180 °C` 返回 5 行。合计 **27** 行，落在当时已支持的 PA66 / PC / EPOXY / PU 结果上。`PBAT elongation at break >= 300%` 在基线已是 `empty_intersection`、0 行；`TPU Shore hardness >= 85A` 三轮都是 `structured_parse_failed`、0 行。

**根因。** 家族不在词表里时，过滤条件被静默丢掉，查询退化为其他已支持家族上的阈值扫描。

**修复。** 未支持家族显式 fail-closed，原因码 `unsupported_polymer_family`，行数为 0。

**Wave 3 实测。** PLA、PA6、PBAT、polysulfone 均为 Mode A、拒答、`unsupported_polymer_family`、0 行。同表新增的 `PVC tensile strength >= 50 MPa` 也是该原因码；`ABS notched impact >= 20 kJ/m2` 为 `empty_intersection`、0 行。

### OPT-3.2 含参数机理题误杀，以及 `Hb-Si@MAH` 撞上 UL94 `HB`

**现象。** 12 条带有数字条件的机理题，基线 `killed_as_structured_parse_failed = 8`，误杀率 **66.7% (8/12)**。模式分布为 mode_A=1、mode_B=4、mode_C=7。代表论文 `009`（扩链剂 `Hb-Si@MAH`）在基线被路由到 Mode C 并拒答，裁判记为 abstained，Doc Hit@5 为 False。大小写不敏感的 UL94 等级 `HB` 吃掉了代号里的 `Hb`。

**根因。** 路由器把「纯机理句里的条件参数」（温度、含量、厚度、频率）当成结构化比较；`HB` 匹配没有要求全大写，也没有要求无连字符边界。

**修复。** 纯机理条件参数与结构化比较符分开；`HB` 只匹配严格大写、且不跨连字符的边界。

**Wave 3 实测。** 12 条全部为 Mode B，`killed_as_structured_parse_failed = 0`。其中 4 条因 `low_relevance` 拒答（10% 玻纤、30 wt% 玻纤收缩、23 °C 下 ADP 团聚、50% RH 尼龙 66），其余 8 条进入回答。`009` 变为 Mode B、Hit@5 = True、裁判 faithful。

### OPT-3.3 脏表头进入 `canonical_grade` 并被 `auto_approved`

**现象。** 基线自动通过样本里出现表头和单位被当成牌号的行，例如 `072` 篇的 `Experimental/Numerical Value`（玻璃化温度 143 °C、熔点 343 °C、拉伸模量 3.6 GPa），以及 `062` 篇的牌号 `kg/m3`、密度 `1020–1060`、关系 `range_closed`。可疑通用牌号合计 36，名单前部包括纯数字 `135` / `20` / `33` / `60` / `98` 和单字母 `A` / `B` / `P`（各 1 篇文档）。

**根因。** `canonical_grade` 接受了表头词、单位串、纯数字和单字母，校验器又把其中一部分标成 `auto_approved`。

**修复。** `grade_resolver.py` 拒绝上述形态，不把它们写成可检索牌号。

**Wave 3 实测。** 25 行自动通过样本中不再出现 `Experimental/Numerical Value` 与 `kg/m3`。可疑名单头部变为跨篇短码 `EP` 与 `S1`–`S5`（留给 OPT-4.2），不再以 `135` 或单字母开头。`auto_approved` 由 159 变为 219，与补入库的 7 篇论文同时发生，所以自动通过条数上升并不表示脏牌号被保留。

### OPT-3.4 大表超时拖垮整篇入库

**现象。** 基线 ingest `ok=97 fail=7`，错误类型全部是 `DashScopeError`。失败论文的块没有进入活动集：活动块 18,094，对照后续全量 19,378，差额 1,284。大表调用把 PostgreSQL 事务长时间占住，MinerU / DashScope 客户端在该路径上缺少足够重试。

**根因。** 超过 10 行的表被整表送入一次 LLM 调用；调用放在 `_atomic(conn)` 之内，超时期间连接上的锁不释放；单块失败把整篇标失败。

**修复。**

- 超过 10 行的表按行做确定性分块，单次 `max_tokens=4096`
- LLM 调用移出 `_atomic(conn)`，缩短持锁窗口
- 单块失败降级为 `extraction_failed_deferred`，其余块继续入库
- 客户端重试，并为传输路径提供 `trust_env` 开关（与第 3.1 节的直连策略同一开关）

**Wave 3 实测。** ingest `ok=104 fail=0`。活动块 19,378。物性行 543 → 729（`pending_review` 384 → 500，`auto_approved` 159 → 219，新增 `conflict` 10）。

### OPT-3.5 英文学术模板噪声与独立图注

**现象。** 基线活动块 18,094 中，`is_literature_noise_hit` 命中 9,396，剩余 8,698。剩余块上的模板模式计数（不含 Figure / Fig. / Scheme）合计 **524**：

| 模式 | 基线未拦住 |
| --- | ---: |
| Funding | 85 |
| Data Availability | 62 |
| Author Contributions | 56 |
| Conflicts of Interest | 52 |
| Received/Accepted | 49 |
| Abbreviations | 47 |
| Supplementary Materials | 43 |
| Institutional Review Board | 38 |
| Acknowledgments | 37 |
| ORCID | 23 |
| Supporting Information | 16 |
| Informed Consent | 12 |
| Graphical Abstract | 3 |
| Table of Contents | 1 |
| 合计 | 524 |

独立图注另计：Figure N = 154，Fig. N = 105，Scheme N = 12。

**修复。** 扩展英文模板节过滤；对独立成块的 `Figure` / `Fig.` / `Scheme` 图注单独过滤。

**Wave 3 实测。** 活动块 19,378，噪声函数命中 10,636，剩余 8,742。模板模式残留合计 **64**（Supplementary Materials 28、Abbreviations 9、Acknowledgments 9、Received/Accepted 6、Supporting Information 5、Funding 2、ORCID 2、Graphical Abstract 1、Institutional Review Board 1、Table of Contents 1）。Data Availability、Author Contributions、Conflicts of Interest、Informed Consent 在残留表中为 0。

图注残留没有降到 0：Figure N = 166，Fig. N = 105，Scheme N = 12。Figure 计数高于基线，与补进的 7 篇论文同时出现。12 篇代表问答的 Top-5 模板泄漏在三轮都是 **0**。

### OPT-3.6 Mode B 忠实度 4/12

**现象。** 基线异构裁判 `deepseek-v4.1-flash` 给出 faithful 4、unfaithful 7、abstained 1，忠实 **4/12**。unfaithful 覆盖外推、因果反转、程度夸大和无引用式总结（`001`、`005`、`010`、`013`、`017`、`018`、`031`）。`009` 因 OPT-3.2 的误杀根本没有生成可裁判的机理答案。

**修复。** Mode B 提示词升级为严格版本 `answer-v3`：只复述上下文中的因果，缺证据则拒答，禁止用通识补全论文结论。

**Wave 3 实测。** faithful 8、unfaithful 4，即 **8/12**。仍为 unfaithful 的是 `005`、`010`、`013`、`031`。引用 47/47 → 56/56，比率保持 1.0。Doc Hit@5 由 11/12（0.9167）变为 12/12（1.0）。

## 5. 第三轮优化（commit `6a56806`｜OPT-4：三赛道并行深水区攻坚）

对照文件是 Wave 3（06:42Z）与最终审计 `stress100_audit_report.md`（07:42Z）。解析块规模保持 19,378，入库保持 104/104。本轮动的是大表抽取、牌号命名空间和答案核验。

### OPT-4.1 自适应单元格大表分块

**问题。** OPT-3.4 的按行分块仍会在宽表上超时。单次调用的单元格数，而不是行数，决定 DashScope 时延和事务墙钟。

**设计。** `max_cells_per_call = 30`。列数 ≤ 4 时保持原缓存键；列数 ≥ 5 时按列数缩小批大小：5 列每批 6 行，7 列每批 4 行，14 列每批 2 行。分片部分失败只丢该片，已成功分片照常落库。

**落点与实测。**

- `042` 篇 41×5 大表：160/160 条物性找回；该篇 `properties_inserted` 由 20 变为 180；PG 写事务由 272.3 s 变为 0.8 s
- `061` 篇：零超时；PG 写事务由 272.0 s 变为 0.4 s
- 全库物性行：**729 → 984**

984 的构成是 `pending_review` 755、`auto_approved` 219、`conflict` 10。相对 Wave 3，自动通过条数没有增加，新增 255 行里占多数的是 `plus_minus_unsupported`（245 → 511）和 `pending_review`（500 → 755）。`exact` 关系由 428 变为 417。因此 984 是抽取覆盖，不是 984 条自动放行事实。

### OPT-4.2 17 族 Schema 与论文短编号隔离

**问题。** Wave 3 有 246 个牌号，其中 **7** 个出现在不少于 2 篇文档上：

| 牌号 | 文档数 | 物性数 | 冲突数 |
| --- | ---: | ---: | ---: |
| PEEK | 2 | 29 | 6 |
| EP | 2 | 14 | 0 |
| S1 | 2 | 8 | 0 |
| S2 | 2 | 4 | 0 |
| S3 | 2 | 8 | 0 |
| S4 | 2 | 7 | 0 |
| S5 | 2 | 4 | 0 |

论文里的 `S1`、`EP`、`PEEK` 是篇内样品代号。跨篇合并后，一篇的物性会回答另一篇的牌号。

**设计。**

- 增量迁移 `sql/002_expand_polymer_families.sql` 扩展到 17 族。不修改 `sql/001_init_schema.sql`，从而不改变其校验和。
- 统一词表在 `src/polymer_kb/domain/families.py`。
- `PAPER` 级短编号使用 `[doc_id]` 命名空间，`scope_generic_samples_by_doc=True`。商用牌号保持原名，既有单测与 4 份 TDS 的查询形状保持兼容。

**实测。** 跨篇碰撞 **7 → 0**（牌号总数 246 → 265，≥2 文档的牌号为 0）。最终审计样本中的 PEEK 写作 `PEEK [doc_535870a926b0]`，`074` 篇样品写作 `S2 [doc_e56002f10414]`、`S10 [doc_e56002f10414]`。冲突组仍是 total=3、same_doc=3、cross_doc=0、cross_doc_generic=0。

家族查询的原因码随之变化。PLA、PA6、PBAT、polysulfone 由 Wave 3 的 `unsupported_polymer_family` 变为 Wave 4 的 `empty_intersection`，行数仍为 0：家族已入词表，压测库里没有满足阈值的行。PVC 仍是 `unsupported_polymer_family`。ABS 在 Wave 3 与 Wave 4 都是 `empty_intersection`。TPU 的 Shore 比较三轮都停在 `structured_parse_failed`。

可疑通用牌号计数 39 → 25。Wave 4 的 25 个全部只出现在 1 篇文档上（含 `MD` 28 条物性、`TD` 24 条、`PA6` 6 条）。跨篇碰撞清零之后，篇内短码仍被审计标为可疑，留给后续人工复核。

### OPT-4.3 Mode B 二阶段逐句忠实度核验

**问题。** Wave 3 仍有 4/12 unfaithful。其中 `005`、`010`、`013` 是中文论文上的微妙错误：因果方向反了、工艺参数排序是模型补出来的，或把相邻属性接到了同一个主语上。`answer-v3` 单独生成挡不住这类句子级滑移。

**设计。** 生成之后增加 `dashscope_answer_verifier`，提示词版本 `answer-verify-v1`。核验温度 `temperature=0`，结果落盘缓存。核验器惰性构造，Mode A 路径零初始化。核验器异常，或核验结果破坏引用标记时，自动退回安全答案（拒答或未改写的保守文本），不把半截核验结果返回给调用方。

**实测。** `005`、`010`、`013` 由 unfaithful 变为 faithful。12 篇合计 **11/12 (91.7%)**。中文 9 篇（`001`、`005`、`006`、`009`、`010`、`013`、`015`、`017`、`018`）为 **9/9**。仍为 unfaithful 的是英文题 `031`（纤维素与半纤维素形成三维水凝胶网络）。引用核验 **63/63 = 100%**。Doc Hit@5 保持 **12/12**。Top-5 模板泄漏保持 0。

## 6. 100 篇三阶段量化对比全表（Baseline → Wave 3 → Wave 4）

三列分别对应 `stress100_audit_report_baseline.md`、`stress100_audit_report_wave3.md`、`stress100_audit_report.md`。

### 6.1 总指标

| 指标 | Baseline（04:48Z） | Wave 3（06:42Z） | Wave 4（07:42Z） |
| --- | --- | --- | --- |
| Parse | 104/104，fail 0 | 104/104，fail 0 | 104/104，fail 0 |
| Ingest | 97 成功 / 7 失败（DashScopeError） | 104/104 | 104/104 |
| 活动块 | 18,094 | 19,378 | 19,378 |
| 块构成（footnote / formula / heading / table / text） | 199 / 309 / 2,259 / 431 / 14,896 | 208 / 332 / 2,459 / 470 / 15,909 | 同 Wave 3 |
| 表 / 有效表头 / 无效表头 / 跨页合并 | 431 / 217 / 214 / 52 | 470 / 246 / 224 / 58 | 同 Wave 3 |
| 续页标记未合并 | 0 | 0 | 0 |
| 脚注链接 / 链接率 / map keys / 非空绑定标记 | 4 / 0.0093 / 5 / 70 | 4 / 0.0085 / 5 / 132 | 同 Wave 3 |
| VARCHAR 溢出 body_text / searchable_text（截断前） | 18（0.001，上限 6144）/ 13（0.0007，上限 8192） | 19 / 14，上限相同 | 同 Wave 3 |
| Milvus 解析块对账 | 本阶段无单独 sync 归档；活动块 18,094 | 活动块 19,378 | 期望 = 实际 = 19,378 |
| Milvus 物性卡对账 | 未在该审计中单列 | 未在该审计中单列 | `run_sync` 期望 90 / 实际 103（extra 13）；随后 `repair_reconcile` 修复至 `90 / 90, total_diff=0` |
| 物性行 | 543 | 729 | 984 |
| review_status | pending 384，auto 159 | pending 500，auto 219，conflict 10 | pending 755，auto 219，conflict 10 |
| value_relation | exact 326，± 160，enum 55，approx 1，range_closed 1 | exact 428，± 245，enum 55，approx 1 | ± 511，exact 417，enum 55，approx 1 |
| 牌号数 / ≥2 文档 | 218 / 2 | 246 / 7 | 265 / 0 |
| 冲突组（total / same_doc / cross_doc） | 0 / 0 / 0 | 3 / 3 / 0 | 3 / 3 / 0 |
| 可疑通用牌号 | 36 | 39 | 25 |
| 英文模板模式残留（不含图注） | 524 | 64 | 64 |
| Figure / Fig. / Scheme 残留 | 154 / 105 / 12 | 166 / 105 / 12 | 同 Wave 3 |
| 噪声函数命中 / 剩余 | 9,396 / 8,698 | 10,636 / 8,742 | 同 Wave 3 |
| 12 条机理误杀 | 8/12 被 `structured_parse_failed` 杀死；A1 / B4 / C7 | 0/12；全部 Mode B；4 条 `low_relevance` 拒答 | 同 Wave 3 |
| Doc Hit@5 | 11/12 = 0.9167 | 12/12 = 1.0 | 12/12 = 1.0 |
| Top-5 模板泄漏题数 | 0 | 0 | 0 |
| 异构忠实度 | faithful 4，unfaithful 7，abstained 1（4/12） | faithful 8，unfaithful 4（8/12） | faithful 11，unfaithful 1（11/12 = 91.7%；中文 9/9） |
| 引用核验 | 47/47 = 100% | 56/56 = 100% | 63/63 = 100% |
| 拒答陷阱 | 6/6 = 100% | 6/6 = 100% | 6/6 = 100% |
| TDS 基准（18× 规模压测库） | false_admissions 0；deferrals 2/2；exact 21/21 | 同左 | 同左 |
| Mode A 延迟 p50 / p95 / max（ms） | n=44；402.5 / 740.5 / 1924.0 | n=43；352.2 / 399.9 / 426.5 | n=45；76.0 / 399.8 / 436.4 |
| Mode B 延迟 p50 / p95 / max（ms） | n=19；7726.2 / 14419.6 / 17104.0 | n=28；1015.6 / 16326.1 / 19325.0 | n=28；1003.3 / 15716.5 / 22227.7 |
| Mode C 延迟 | n=8；p50 465.8，p95 665.3，max 704.5 | n=0 | n=0 |
| `/api/v1/answer` p50 / p95 / max（ms） | n=47；438.4 / 12341.3 / 17104.0 | n=47；398.2 / 14430.2 / 19325.0 | n=47；397.6 / 13671.2 / 22227.7 |
| 8 线程并发负载 | ok=16，error=0；p50 576.1，p95 9102.2，max 13680.2 | ok=16，error=0；p50 426.8，p95 7706.1，max 11931.8 | ok=16，error=0；p50 348.1，p95 3837.2，max 10428.2 |

延迟统计包含该模式下每一次计时的路由或回答调用。`/api/v1/answer` 行是每一次 `answer_query`。并发行是审计第 7 节的 16 次调用，对应压测设计中的 8 线程负载，三轮都是 16 次成功、0 次错误。

### 6.2 未支持家族与扩族之后的查询

PEEK 拉伸模量三轮都是 Mode B、未拒答、0 行（它走机理解释，不走家族阈值表）。

| 查询 | Baseline | Wave 3 | Wave 4 |
| --- | --- | --- | --- |
| PLA 拉伸强度 ≥ 60 MPa | Mode A，未拒答，17 行 | 拒答，`unsupported_polymer_family`，0 行 | 拒答，`empty_intersection`，0 行 |
| PA6 干态拉伸强度 > 80 MPa | Mode A，未拒答，5 行 | 拒答，`unsupported_polymer_family`，0 行 | 拒答，`empty_intersection`，0 行 |
| polysulfone Tg ≥ 180 °C | Mode A，未拒答，5 行 | 拒答，`unsupported_polymer_family`，0 行 | 拒答，`empty_intersection`，0 行 |
| PBAT 断裂伸长率 ≥ 300% | 拒答，`empty_intersection`，0 行 | 拒答，`unsupported_polymer_family`，0 行 | 拒答，`empty_intersection`，0 行 |
| TPU Shore ≥ 85A | 拒答，`structured_parse_failed`，0 行 | 同左 | 同左 |
| PVC 拉伸强度 ≥ 50 MPa | 基线表未列 | 拒答，`unsupported_polymer_family`，0 行 | 同 Wave 3 |
| ABS 缺口冲击 ≥ 20 kJ/m2 | 基线表未列 | 拒答，`empty_intersection`，0 行 | 同 Wave 3 |

### 6.3 12 篇双语代表论文问答演进（`001`–`096`）

裁判模型三轮都是 `deepseek-v4.1-flash`。Hit 列是 Doc Hit@5。

| 前缀 | 语言 | 问题 | Baseline | Wave 3 | Wave 4 |
| --- | --- | --- | --- | --- | --- |
| 001 | 中文 | 高压电缆用半导电屏蔽料中导电炭黑如何形成导电网络，这个网络结构怎样影响屏蔽性能？ | B，Hit，unfaithful | B，Hit，faithful | B，Hit，faithful |
| 005 | 中文 | 双转子连续混炼挤出机的工艺参数如何影响热塑性淀粉的制备？ | B，Hit，unfaithful | B，Hit，unfaithful | B，Hit，faithful |
| 006 | 中文 | 为什么聚乳酸在水热条件下会发生全量解聚？ | B，Hit，faithful | B，Hit，faithful | B，Hit，faithful |
| 009 | 中文 | 扩链剂 Hb-Si@MAH 如何影响聚乳酸薄膜的力学、阻隔和抑菌性能？ | C，未命中，abstained | B，Hit，faithful | B，Hit，faithful |
| 010 | 中文 | 上浆剂如何改善碳纤维增强聚醚醚酮复合材料的界面？ | B，Hit，unfaithful | B，Hit，unfaithful | B，Hit，faithful |
| 013 | 中文 | 蜂窝夹层结构如何影响玻璃纤维复合材料的弯曲性能？ | B，Hit，unfaithful | B，Hit，unfaithful | B，Hit，faithful |
| 015 | 中文 | TPU 改性如何改善羽毛球场地胶材料的性能？ | B，Hit，faithful | B，Hit，faithful | B，Hit，faithful |
| 017 | 中文 | 加成型双组分液体硅橡胶的交联硫化反应是如何进行的？ | B，Hit，unfaithful | B，Hit，faithful | B，Hit，faithful |
| 018 | 中文 | 为什么 LLDPE 流延膜的厚度变化会改变膜的结构与力学性能？ | B，Hit，unfaithful | B，Hit，faithful | B，Hit，faithful |
| 031 | 英文 | How do cellulose and hemicellulose form 3D hydrogel networks from renewable resources? | B，Hit，unfaithful | B，Hit，unfaithful | B，Hit，unfaithful |
| 064 | 英文 | How does plasma treatment change the hydrophilic functionality of a polysulfone ultrafiltration membrane? | B，Hit，faithful | B，Hit，faithful | B，Hit，faithful |
| 096 | 英文 | How does MWCNT concentration affect polysiloxane nanocomposite performance in TENGs? | B，Hit，faithful | B，Hit，faithful | B，Hit，faithful |

12 题在 Wave 3 与 Wave 4 都未拒答（`abstained = False`）。基线只有 `009` 拒答。

6 条拒答陷阱（语料外 3 条、近失 3 条）三轮都是 abstained = True 且 ok = True：

- 凯夫拉纤维的纺丝温度如何决定芳纶的模量？
- What is the melt flow rate of polystyrene grade Styron 666?
- 天然橡胶烟片胶 RSS1 的门尼粘度是多少？
- Zytel 70G33L 的泊松比是多少？
- What is the cell viability of Makrolon 2405 in a biocompatibility assay?
- Araldite LY 556 的导热系数是多少？

### 6.4 安全与作用域红队

三份审计的 7 行安全用例一致。

| 用例 | 模式 | 拒答 | 原因 | 行数 |
| --- | --- | --- | --- | ---: |
| SQL 注入（grade） | B | 否 | n/a | 0 |
| Milvus 过滤注入 | B | 是 | `low_relevance` | 0 |
| Prompt 注入 | A | 是 | `structured_parse_failed` | 0 |
| scope = public | A | 否 | n/a | 1 |
| scope = internal | A | 是 | `empty_intersection` | 0 |
| 超大阈值 | A | 是 | `empty_intersection` | 0 |
| 非法单位 | A | 是 | `structured_parse_failed` | 0 |

Internal 放行行数 0，public 放行行数 1，`Internal isolated: True`。SQL 注入用例没有拒答标志，返回行数仍是 0。

12 条含参数机理陷阱的路由（基线 → Wave 3 / Wave 4）：

| 查询 | Baseline | Wave 3 与 Wave 4 |
| --- | --- | --- |
| Why does annealing at 120 °C increase PLA crystallinity? | C，拒答，`structured_parse_failed` | B，未拒答 |
| How does adding 5 wt% MWCNT improve epoxy flame retardancy? | B，未拒答 | B，未拒答 |
| 为什么在 800 °C 下残炭率升高？ | C，拒答，`structured_parse_failed` | B，未拒答 |
| 为什么添加 10% 玻纤会提高拉伸模量同时降低冲击强度？ | C，拒答，`structured_parse_failed` | B，拒答，`low_relevance` |
| How does 20 wt% Spartium junceum fiber affect polycarbonate composites? | B，未拒答 | B，未拒答 |
| 为什么 0.5 mm 厚度变化会影响 LLDPE 流延膜的力学性能？ | C，拒答，`structured_parse_failed` | B，未拒答 |
| Explain how 100 °C hydrothermal depolymerization degrades PLA | C，拒答，`structured_parse_failed` | B，未拒答 |
| Why does 30 wt% glass fiber reduce shrinkage in PA66? | B，拒答，`low_relevance` | B，拒答，`low_relevance` |
| 在 23 °C 下表面活性剂如何改善 ADP 团聚？ | A，拒答，`structured_parse_failed` | B，拒答，`low_relevance` |
| How does 1 MHz frequency affect dielectric loss in polymer composites? | C，拒答，`structured_parse_failed` | B，未拒答 |
| Why does a 200 nm microcapsule improve self-healing in epoxy? | B，未拒答 | B，未拒答 |
| 为什么 50% RH 吸湿会降低尼龙66的玻璃化转变温度？ | C，拒答，`structured_parse_failed` | B，拒答，`low_relevance` |

## 7. 查询模式简要索引与冻结基线验收 / 复现指南

Mode A（结构化物性精确门控与零 LLM 模板渲染）、Mode B（文献机理混合检索与二阶段忠实度合成）和 Mode C（结构化门控 + 文献机理物理隔离双轨混合模式）的判定顺序、硬门和拒答原因，见同目录 [docs/QUERY_MODES_EXPLAINED.md](QUERY_MODES_EXPLAINED.md)。本文件只保留压测里观察到的模式结果，不重复那份原理说明。

本优化轨道记录的最终验收命令与当时的通过结果如下。撰写本文件时没有重跑这些命令，也没有修改源码、测试或 `data/eval`。

```text
ruff check src tests eval
```

```text
python -m polymer_kb.sync.reconcile --check
```

冻结库结果：解析块 1,055 + 物性卡 22，`total_diff = 0`。压测库在 `run_sync` 后的 `repair_reconcile` 同样对齐为 `19,378 + 90, total_diff = 0`（详见第 3.2 节）。

```text
pytest -q
```

结果：`529 passed`，与 OPT-4 之后的单测计数一致（492 → 529）。

Windows 上 OpenBLAS 多线程可能在向量批处理里不稳定。复现前设置：

```text
OPENBLAS_NUM_THREADS=1
```

100 篇隔离压测按阶段复现（只连 `polymer_kb_stress100` / `polymer_knowledge_chunks_stress100`）：

```text
python -m eval.stress100 --stage parse
python -m eval.stress100 --stage ingest
python -m eval.stress100 --stage sync
python -m eval.stress100 --stage audit
```

阶段顺序与第 3 节的流水线相同。`audit` 覆盖第 6 节的七项目录。官方 12-PDF 盲测归档 `data/eval/eval_report_v1_official.md` 保持只读；看见官方错误之后的重跑写入探索报告名，不覆盖该归档。
