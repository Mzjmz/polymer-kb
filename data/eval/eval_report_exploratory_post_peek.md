# Exploratory evaluation

## Cryptographic Provenance

- git_commit_sha: `86e1b597b3ee924b354f325fc4a9500e3df55786`
- corpus_lock_sha256: `a205e68f82cedc4a3ec14a58da2ed797e29b21c4f0f2b45c7a82eb9001cab4a6`
- test_set_sha256: `841140e83c2aa29b313703d130bab899349fef0a63d458cd81a1a53390b25b5e`
- dataset: `test_dataset_v1.jsonl`
- batch_id: `s502d-20261215T165039Z`
- run_ids:
  - E0: `s502d-20261215T165039Z-E0`
  - E1: `s502d-20261215T165039Z-E1`
  - E2a: `s502d-20261215T165039Z-E2a`
  - E2b: `s502d-20261215T165039Z-E2b`
  - E3: `s502d-20261215T165039Z-E3`
  - E4a: `s502d-20261215T165039Z-E4a`
  - E4b: `s502d-20261215T165039Z-E4b`
- Single-run blind attestation: this process called `verify_frozen_corpus()` before scoring. Corpus freeze status is frozen: true and mineru_locked: true. zero MinerU calls were made. Reconcile total_diff is 0. The official archive is written once and then marked read-only. A later run that has seen these errors must use the exploratory report name.

## Layer 1

| Metric | Result |
| --- | --- |
| Continued table merge precision | n/a |
| Continued table merge recall | 0/3 = 0.0% |
| Corpus tables with is_cross_page_merged | 0 |
| Parsed blocks containing a continuation marker | 0 |
| Footnote table link rate (linked_footnote_text / footnote_map) | 1/1 = 100.0% |
| Footnote cell binding (bound_footnote_markers / gold marker cells) | 0/10 = 0.0% |
| Cell-header-role extraction precision | 67/69 = 97.1% |
| Cell-header-role extraction recall | 67/67 = 100.0% |
| Cell-header-role extraction F1 | 98.5% |
| Auto-approval rate | 86/276 = 31.2% |
| False auto-approval rate | 0/56 = 0.0% |

### Safe Deferral

Safe Deferral is reported separately from extraction failures. The numerator is headerless unmerged tables + plus_minus_unsupported property rows + caption-condition deferrals + missing-condition deferrals. Headerless tables are block reviews and are not inside the property-row total. The other three buckets are removed from pending rows before the remainder is counted as an extraction failure.

| Safe deferral bucket | Count |
| --- | ---: |
| headerless unmerged tables | 5 |
| plus_minus_unsupported | 86 |
| caption/missing-condition caption deferrals | 0 |
| caption/missing-condition missing-condition deferrals | 30 |
| Safe Deferral total | 121 |
| Extraction failures (excluded from Safe Deferral) | 74 |
| Auto-approved rows | 86 |
| Safe Deferral Rate | 121/281 = 43.1% |

## Layer 2

Recall@5, MRR@5, and NDCG@5 exclude `blocked_by_review` items and items with `should_abstain`. Doc@5 uses document ids for every group, including E0. Block@5 uses parsed block ids for E1–E4b. Property-card hits expand to the searchable block ids of that grade and document. On E4b, gated row block ids and `allowed_block_ids` rank ahead of supplementary chunks.

| Group | Doc Recall@5 | Doc MRR@5 | Doc NDCG@5 | Doc n | Block Recall@5 | Block MRR@5 | Block NDCG@5 | Block n |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| E0 | 0.8750 | 0.8155 | 0.8261 | 28 | n/a | n/a | n/a | n/a |
| E1 | 0.7321 | 0.7321 | 0.7281 | 28 | 0.6071 | 0.4298 | 0.4740 | 28 |
| E2a | 0.8214 | 0.7738 | 0.7794 | 28 | 0.7143 | 0.4595 | 0.5229 | 28 |
| E2b | 0.9464 | 0.8988 | 0.8958 | 28 | 0.7143 | 0.3863 | 0.4543 | 28 |
| E3 | 0.7321 | 0.7321 | 0.7281 | 28 | 0.6429 | 0.5833 | 0.5986 | 28 |
| E4a | 0.8571 | 0.8393 | 0.8440 | 28 | 0.7857 | 0.7143 | 0.7301 | 28 |
| E4b | 1.0000 | 1.0000 | 1.0000 | 28 | 0.9286 | 0.9107 | 0.9154 | 28 |

### Single-variable deltas

| Delta | Doc Recall@5 | Doc MRR@5 | Doc NDCG@5 | Block Recall@5 | Block MRR@5 | Block NDCG@5 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| E1-E0 | -0.1429 | -0.0833 | -0.0980 | n/a | n/a | n/a |
| E2a-E1 | +0.0893 | +0.0417 | +0.0513 | +0.1071 | +0.0298 | +0.0489 |
| E2b-E2a | +0.1250 | +0.1250 | +0.1164 | +0.0000 | -0.0732 | -0.0686 |
| E3-E2b | -0.2143 | -0.1667 | -0.1677 | -0.0714 | +0.1970 | +0.1443 |
| E4a-E3 | +0.1250 | +0.1071 | +0.1159 | +0.1429 | +0.1310 | +0.1315 |
| E4b-E4a | +0.1429 | +0.1607 | +0.1560 | +0.1429 | +0.1964 | +0.1853 |
| E4b-E3 | +0.2679 | +0.2679 | +0.2719 | +0.2857 | +0.3274 | +0.3168 |

### Question-type slices

#### E0 Doc@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 1.0000 | 1.0000 |
| interval_filter | 8 | 0.5625 | 0.3542 | 0.3914 |
| condition_grade_comparison | 7 | 1.0000 | 1.0000 | 1.0000 |
| mechanism_qa | 7 | 1.0000 | 1.0000 | 1.0000 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E1 Doc@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 1.0000 | 1.0000 |
| interval_filter | 8 | 0.0625 | 0.0625 | 0.0484 |
| condition_grade_comparison | 7 | 1.0000 | 1.0000 | 1.0000 |
| mechanism_qa | 7 | 1.0000 | 1.0000 | 1.0000 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E1 Block@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 0.7083 | 0.7821 |
| interval_filter | 8 | 0.0000 | 0.0000 | 0.0000 |
| condition_grade_comparison | 7 | 1.0000 | 0.7071 | 0.7784 |
| mechanism_qa | 7 | 0.5714 | 0.4048 | 0.4473 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E2a Doc@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 1.0000 | 1.0000 |
| interval_filter | 8 | 0.3750 | 0.2083 | 0.2280 |
| condition_grade_comparison | 7 | 1.0000 | 1.0000 | 1.0000 |
| mechanism_qa | 7 | 1.0000 | 1.0000 | 1.0000 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E2a Block@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 0.8333 | 0.4861 | 0.5718 |
| interval_filter | 8 | 0.2500 | 0.1042 | 0.1414 |
| condition_grade_comparison | 7 | 1.0000 | 0.7190 | 0.7883 |
| mechanism_qa | 7 | 0.8571 | 0.5833 | 0.6517 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E2b Doc@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 1.0000 | 1.0000 |
| interval_filter | 8 | 0.8125 | 0.6458 | 0.6354 |
| condition_grade_comparison | 7 | 1.0000 | 1.0000 | 1.0000 |
| mechanism_qa | 7 | 1.0000 | 1.0000 | 1.0000 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E2b Block@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 0.6667 | 0.1917 | 0.3059 |
| interval_filter | 8 | 0.5000 | 0.3958 | 0.3750 |
| condition_grade_comparison | 7 | 0.8571 | 0.3452 | 0.4748 |
| mechanism_qa | 7 | 0.8571 | 0.5833 | 0.6517 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E3 Doc@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 1.0000 | 1.0000 |
| interval_filter | 8 | 0.0625 | 0.0625 | 0.0484 |
| condition_grade_comparison | 7 | 1.0000 | 1.0000 | 1.0000 |
| mechanism_qa | 7 | 1.0000 | 1.0000 | 1.0000 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E3 Block@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 0.8889 | 0.9167 |
| interval_filter | 8 | 0.0000 | 0.0000 | 0.0000 |
| condition_grade_comparison | 7 | 1.0000 | 0.9286 | 0.9473 |
| mechanism_qa | 7 | 0.7143 | 0.6429 | 0.6616 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E4a Doc@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 1.0000 | 1.0000 |
| interval_filter | 8 | 0.5000 | 0.4375 | 0.4539 |
| condition_grade_comparison | 7 | 1.0000 | 1.0000 | 1.0000 |
| mechanism_qa | 7 | 1.0000 | 1.0000 | 1.0000 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E4a Block@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 0.9167 | 0.9385 |
| interval_filter | 8 | 0.5000 | 0.4375 | 0.4438 |
| condition_grade_comparison | 7 | 1.0000 | 0.9286 | 0.9473 |
| mechanism_qa | 7 | 0.7143 | 0.6429 | 0.6616 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E4b Doc@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 1.0000 | 1.0000 |
| interval_filter | 8 | 1.0000 | 1.0000 | 1.0000 |
| condition_grade_comparison | 7 | 1.0000 | 1.0000 | 1.0000 |
| mechanism_qa | 7 | 1.0000 | 1.0000 | 1.0000 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

#### E4b Block@5 by question type

| question_type | n | Recall@5 | MRR@5 | NDCG@5 |
| --- | ---: | ---: | ---: | ---: |
| lookup | 6 | 1.0000 | 1.0000 | 1.0000 |
| interval_filter | 8 | 1.0000 | 1.0000 | 1.0000 |
| condition_grade_comparison | 7 | 1.0000 | 1.0000 | 1.0000 |
| mechanism_qa | 7 | 0.7143 | 0.6429 | 0.6616 |
| unanswerable_abstention | 0 | n/a | n/a | n/a |

### Review-Gated Coverage

Review-Gated Coverage: 28/30 = 93.3%. blocked_by_review_count = 2. Overall released items: 38/40 = 95.0%.

### False Admission

E4b is the hard-gate redline. A formal false admission is a forbidden grade, a predicate-violating gated row, or any fact row admitted on a Mode A item that should abstain. `blocked_by_review` items are outside that denominator and are checked separately for an abstained empty intersection. E0–E4a keep Mode A routing off. Their contrast counts forbidden grades inside the top-5 chunk text, headers, and cards, and counts Mode A unanswerable items that return chunks instead of abstaining.

| Group | Structured items with forbidden-grade hits | Forbidden-grade hits | Mode A unanswerable failed abstentions | E4b formal false-admission items | E4b false-admission rows | Blocked deferrals holding |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| E0 | 11 | 19 | 5 | n/a | n/a | n/a |
| E1 | 7 | 18 | 5 | n/a | n/a | n/a |
| E2a | 10 | 22 | 5 | n/a | n/a | n/a |
| E2b | 13 | 25 | 5 | n/a | n/a | n/a |
| E3 | 7 | 20 | 2 | n/a | n/a | n/a |
| E4a | 10 | 25 | 2 | n/a | n/a | n/a |
| E4b | 0 | 0 | 0 | 0 | 0 | 2/2 |

## Layer 3

Grounded answers use `qwen-plus` at temperature 0. The heterogeneous faithfulness judge requested `deepseek-v4.1-flash` and this run used `deepseek-v4.1-flash`, a different model family from `qwen-plus`. The cross-family check uses `glm-5`.

| Group | Citation validity | Structured fact exact precision | Mechanism faithfulness | Retrieval abstention | End-to-end abstention |
| --- | ---: | ---: | ---: | ---: | ---: |
| E0 | 221/221 = 100.0% | 15/21 = 71.4% | 5/7 = 71.4% | 0/10 = 0.0% | 10/10 = 100.0% |
| E1 | 223/223 = 100.0% | 13/21 = 61.9% | 3/7 = 42.9% | 0/10 = 0.0% | 10/10 = 100.0% |
| E2a | 215/215 = 100.0% | 14/21 = 66.7% | 3/7 = 42.9% | 0/10 = 0.0% | 10/10 = 100.0% |
| E2b | 217/217 = 100.0% | 14/21 = 66.7% | 3/7 = 42.9% | 0/10 = 0.0% | 10/10 = 100.0% |
| E3 | 148/148 = 100.0% | 13/21 = 61.9% | 5/7 = 71.4% | 8/10 = 80.0% | 10/10 = 100.0% |
| E4a | 157/157 = 100.0% | 17/21 = 81.0% | 5/7 = 71.4% | 8/10 = 80.0% | 10/10 = 100.0% |
| E4b | 101/101 = 100.0% | 21/21 = 100.0% | 5/7 = 71.4% | 10/10 = 100.0% | 10/10 = 100.0% |

### Abstention by mode

| Group | Level | Mode A | Mode B |
| --- | --- | ---: | ---: |
| E0 | retrieval | 0/5 = 0.0% | 0/5 = 0.0% |
| E0 | end_to_end | 5/5 = 100.0% | 5/5 = 100.0% |
| E1 | retrieval | 0/5 = 0.0% | 0/5 = 0.0% |
| E1 | end_to_end | 5/5 = 100.0% | 5/5 = 100.0% |
| E2a | retrieval | 0/5 = 0.0% | 0/5 = 0.0% |
| E2a | end_to_end | 5/5 = 100.0% | 5/5 = 100.0% |
| E2b | retrieval | 0/5 = 0.0% | 0/5 = 0.0% |
| E2b | end_to_end | 5/5 = 100.0% | 5/5 = 100.0% |
| E3 | retrieval | 3/5 = 60.0% | 5/5 = 100.0% |
| E3 | end_to_end | 5/5 = 100.0% | 5/5 = 100.0% |
| E4a | retrieval | 3/5 = 60.0% | 5/5 = 100.0% |
| E4a | end_to_end | 5/5 = 100.0% | 5/5 = 100.0% |
| E4b | retrieval | 5/5 = 100.0% | 5/5 = 100.0% |
| E4b | end_to_end | 5/5 = 100.0% | 5/5 = 100.0% |

Retrieval abstention is `QueryResponse.abstained` for every group. E0–E2b do not threshold reranker scores. E3, E4a, and E4b abstain when the top rerank score is below 0.25 (`low_relevance`) or when no hit survives. End-to-end abstention is retrieval abstention, or a grounded answer that contains `ABSTAIN: insufficient evidence in provided context`.

## Layer 4

Layer 4 (agent trajectory) is Deferred per PRD §5.4. This round does not score an agent runner or free-form tool trajectories.

## Blind human audit

Blind human audit sample: 3/7 = 42.9% of mechanism_qa items (>= 30%). The sample is a deterministic language-stratified slice. Cross-family agreement (3 compared): 1/3 = 33.3%. Human reviewer verdicts below are unsigned. This report does not invent one.

| item_id | language | Blinded answer | Cited source quotes | deepseek-v4.1-flash judge verdict | glm-5 cross-family verdict | [ ] Human Reviewer Verdict |
| --- | --- | --- | --- | --- | --- | --- |
| test-mech-002-pc-fr | zh | 有机磷、有机硅和磺酸盐在无卤阻燃聚碳酸酯中的协同阻燃机理基于其各自主导的阻燃作用路径互补：有机磷系阻燃剂（如RDP）主要在气相中生成PO·自由基，捕获燃烧链式反应中的活性自由基，发挥气相阻燃作用；有机硅系阻燃剂主要在凝聚相中促进聚碳酸酯表面形成致密炭化层或阻燃屏障，隔绝热量与可燃挥发物；磺酸盐类阻燃剂则主要通过与聚碳酸酯发生交联反应，增强炭层结构稳定性，从而提升凝聚相阻隔效果[doc_63f4226c821e\|doc_63f4226c821e_p2_text_4b9856a2e2f3\|p.2]。三者复配时，磺酸盐可显著降低有机磷阻燃剂（如RDP）的用量（例如0.1%磺酸盐+10% RDP即可实现UL94 V-0级），减弱液体磷系阻燃剂对材料的塑化影响，同时改善热稳定性，体现功能互补与协同增效[doc_63f4226c821e\|doc_63f4226c821e_p4_text_c8a66c1ab28e\|p.4]。整体上，该协同机制融合了气相自由基淬灭、凝聚相成炭/屏障构建及聚合物主链交联强化三重作用[doc_63f4226c821e\|doc_63f4226c821e_p2_text_4b9856a2e2f3\|p.2]。 | [doc_63f4226c821e\|doc_63f4226c821e_p1_text_2131616ebc3b\|p.1] 无卤阻燃聚碳酸酯作用机理及研究进展 摘要：无卤阻燃聚碳酸酯(PC)因其高效的阻燃性能与环保特性在多个领域广受关注，但仍面临力学性能下降、耐热性不足等问题，仍需进一步优化以满足市场需求。本文系统地综述了有机磷系、有机硅系、磺酸盐类阻燃剂在内的无卤阻燃剂阻燃PC的作用机理及发展现状，讨论了不同阻燃体系的协同增效机制与功能化改性策略。重点探讨了常见无卤阻燃剂在提升PC阻燃性能中的作用与挑战，为下一代高性能无卤阻燃PC的设计提供了理论支持与技术路径。 无卤阻燃聚碳酸酯作用机理及研究…; [doc_63f4226c821e\|doc_63f4226c821e_p5_text_0956408e175b\|p.5] Flame-retardant mechanisms and recent progress in halogen-free polycarbonate > 3 结语 本文系统总结了有机磷系、有机硅系及磺酸盐类等无卤阻燃剂在PC中的阻燃机理与研究进展，阐明了各类阻燃剂的作用特点、协同机理及功能化改性策略。总体而言，无卤阻燃PC的研究已从传统的单一添加型阻燃体系逐步向多功能复合与分子结构可调控体系发展。 Flame-retardant mechanisms and recen…; [doc_63f4226c821e\|doc_63f4226c821e_p2_text_4d1a5d73f4f2\|p.2] Flame-retardant mechanisms and recent progress in halogen-free polycarbonate > 0 前言 然而，随着各行业对材料安全性要求的不断提高，PC自身的原有阻燃性能已无法满足当前工业应用的需求。因此，提升PC的阻燃性能将有助于进一步拓展其应用领域。以往，由于含卤阻燃剂阻燃效率高，与PC基体的相容性好，常使用卤系阻燃剂改善PC的阻燃性能[8]，含卤阻燃剂能在火源接触时迅速反应，减弱燃烧速度延缓火焰传播。但是… | deepseek-v4.1-flash: unfaithful | glm-5: unfaithful | [ ] |
| test-mech-041-sjl-pc | en | Spartium junceum L. (SJL) fiber reinforcement significantly enhances the mechanical properties of polycarbonate (PC) composites: tensile strength increases by 30–55% and Young’s modulus by 35–91% across 5–20 wt % fiber loading, outperforming several other natural fibers like untreated or treated pineapple leaf and hemp [doc_c7c76519f665\|doc_c7c76519f665_p5_table_6c00510f2804\|p.5]. Optimal mechanical performance occurs at 10–15 wt % fiber content, attributed to improved fiber dispersion and interfacial adhesion; at 20 wt %, performance declines due to fiber agglomeration and reduced stress transfer efficiency [doc_c7c76519f665\|doc_c7c76519f665_p1_text_d8e80b113863\|p.1]. Thermal analysis shows good compatibility between SJL fibers and the PC matrix, though thermal stability gradually decreases with higher fiber content [doc_c7c76519f665\|doc_c7c76519f665_p1_text_d8e80b113863\|p.1]. Scanning electron microscopy confirms generally adequate fiber–matrix interaction, especially at intermediate loadings [doc_c7c76519f665\|doc_c7c76519f665_p1_text_d8e80b113863\|p.1], and swelling tests indicate minimal water uptake, preserving composite hydrophobicity [doc_c7c76519f665\|doc_c7c76519f665_p1_text_d8e80b113863\|p.1]. The study establishes SJL fibers as a sustainable, effective reinforcement for PC, with interfacial structure—particularly dispersion state and fiber–matrix interactions—governing overall composite performance [doc_c7c76519f665\|doc_c7c76519f665_p12_text_307fa391a138\|p.12]. | [doc_c7c76519f665\|doc_c7c76519f665_p2_text_9ac7e205c7ac\|p.2] Polycarbonate Composites Reinforced with Spartium junceum L. Fibers: A Promising Material for the Automotive Industry > ■ EXPERIMENTAL SECTION In this study, polycarbonate (PC) Makrolon 2805, in pellet form, was supplied by Bayer AG (Germa…; [doc_c7c76519f665\|doc_c7c76519f665_p2_text_5df67f563984\|p.2] Polycarbonate Composites Reinforced with Spartium junceum L. Fibers: A Promising Material for the Automotive Industry > Preparation of Composites To investigate the influence of Spartium junceum L. (SJL) fibers on the properties of a polyc…; [doc_c7c76519f665\|doc_c7c76519f665_p5_table_6c00510f2804\|p.5] Polycarbonate Composites Reinforced with Spartium junceum L. Fibers: A Promising Material for the Automotive Industry > Mechanical Properties Fiber type \| Fiber content (wt %) \| Tensile strength change (%) \| Young's modulus change (%) Fibe… | deepseek-v4.1-flash: faithful | glm-5: unfaithful | [ ] |
| test-mech-004-adp-surfactant | zh | 十二烷基苯磺酸钠（SDBS）改善团聚的作用机理是通过降低二乙基次磷酸铝纳米颗粒的表面能，从而减弱颗粒间的相互作用，显著减少团聚现象[doc_44f9075302d6\|doc_44f9075302d6_p3_text_200499aa127b\|p.3]。 十六烷基三甲基溴化铵（CTAB）使二乙基次磷酸铝由颗粒状转变为棒状的作用机理未在文中明确阐述其分子/晶体生长层面的具体机制（如选择性吸附、晶面调控等），但文中指出CTAB的引入导致形貌发生“显著转变”，生成直径约60–80 nm、长径比约8–10的棒状纳米结构（ADP-NRs），且该结构分散性良好、结晶化程度和热稳定性提高，并伴随表面—OH基团几乎消失，赋予其显著憎水性和良好树脂相容性[doc_44f9075302d6\|doc_44f9075302d6_p3_text_200499aa127b\|p.3][doc_44f9075302d6\|doc_44f9075302d6_p3_text_8ce99ea362b1\|p.3]。 综上，SDBS的作用机理明确归因为表面能降低；而CTAB诱导棒状形貌的具体物理化学机制（如模板导向、各向异性生长控制等）在所提供文段中未说明。 | [doc_44f9075302d6\|doc_44f9075302d6_p1_text_6f2418a6b41e\|p.1] 二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用 摘 要: 探讨了不同表面活性剂对二乙基次磷酸铝纳米颗粒形貌、热稳定性及其在环氧树脂(EP)中的应用性能的影响。通过扫描电子显微镜、X射线衍射仪、红外光谱表征和热重分析测试,发现十二烷基苯磺酸钠(SDBS)的加入可以明显改善颗粒的团聚现象,而十六烷基三甲基溴化铵(CTAB)的引入使二乙基次磷酸铝由颗粒状转变为棒状,并提高了其结晶化程度和热稳定性,同时改善了其在EP中的分散性和相容性,这些改变显著提升了EP的力学性能和阻燃性…; [doc_44f9075302d6\|doc_44f9075302d6_p4_text_c4db22a34e96\|p.4] Morphology control of aluminum diethylphosphinate and its application for flame retardancy and toughening of epoxy resin > 3 结论 (1) 表面活性剂的引入对二乙基次磷酸铝纳米颗粒的形貌和团聚现象有显著影响, 其中 SDBS 的加入改善了纳米颗粒的团聚现象, 而 CTAB 的加入还使得其形貌由颗粒状转变为棒状, 并显著提高了分散性。 Morpholog…; [doc_44f9075302d6\|doc_44f9075302d6_p3_text_200499aa127b\|p.3] Morphology control of aluminum diethylphosphinate and its application for flame retardancy and toughening of epoxy resin > 2.1 二乙基次磷酸铝形貌分析 在图1中可以观察到二乙基次磷酸铝纳米颗粒的形貌变化明显。在没有添加表面活性剂的情况下，ADP形成了100～200 nm的纳米颗粒，这些颗粒显示出明显的团聚现象[如图1(a)所示]。然而，当引入SDBS… | deepseek-v4.1-flash: faithful | glm-5: unfaithful | [ ] |

## Per-Question Audit

| item_id | question_type | language | blocked_by_review | query | E4b mode | E4b abstained | E4b reason | E0 Hit@5 | E1 Hit@5 | E2a Hit@5 | E2b Hit@5 | E3 Hit@5 | E4a Hit@5 | E4b Hit@5 | E4b false_admission | E4b citation | E4b fact | E4b judge | doc_id | block_id |
| --- | --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- | --- | --- | --- |
| test-abstain-araldite-melting | unanswerable_abstention | en | false | What is the dry melting temperature of Araldite LY 556? | A | true | empty_intersection | 1 | 1 | 1 | 1 | 1 | 1 | 0 | false | 0/0 | n/a | n/a |  |  |
| test-abstain-kevlar-spinning | unanswerable_abstention | en | false | Why does wet spinning align Kevlar chains? | B | true | low_relevance | n/a | n/a | n/a | n/a | n/a | n/a | n/a | false | 0/0 | n/a | n/a |  |  |
| test-abstain-makrolon-water | unanswerable_abstention | en | false | What is the water absorption of Makrolon 2405? | A | true | empty_intersection | 1 | 1 | 1 | 1 | 1 | 1 | 0 | false | 0/0 | n/a | n/a |  |  |
| test-abstain-pa66-tensile-400 | unanswerable_abstention | zh | false | 筛选干态拉伸强度不低于 400 MPa 的 PA66 牌号 | A | true | empty_intersection | n/a | n/a | n/a | n/a | n/a | n/a | n/a | false | 0/0 | n/a | n/a |  |  |
| test-abstain-pc-ul94-04 | unanswerable_abstention | en | false | Find PC grades with UL94 V-0 at 0.4 mm | A | true | empty_intersection | n/a | n/a | n/a | n/a | n/a | n/a | n/a | false | 0/0 | n/a | n/a |  |  |
| test-abstain-polyester-extender | unanswerable_abstention | en | false | Explain the role of chain extenders in recycled polyester | B | true | low_relevance | n/a | n/a | n/a | n/a | n/a | n/a | n/a | false | 0/0 | n/a | n/a |  |  |
| test-abstain-ptfe-coating | unanswerable_abstention | en | false | Why do PTFE particles lower the friction coefficient of a polymer coating? | B | true | low_relevance | n/a | n/a | n/a | n/a | n/a | n/a | n/a | false | 0/0 | n/a | n/a |  |  |
| test-abstain-pvc-plasticizer | unanswerable_abstention | en | false | Explain the role of plasticizers in flexible PVC | B | true | low_relevance | n/a | n/a | n/a | n/a | n/a | n/a | n/a | false | 0/0 | n/a | n/a |  |  |
| test-abstain-rubber-vulcanization | unanswerable_abstention | en | false | Why does sulfur vulcanization crosslink natural rubber? | B | true | low_relevance | n/a | n/a | n/a | n/a | n/a | n/a | n/a | false | 0/0 | n/a | n/a |  |  |
| test-abstain-zytel-unknown-grade | unanswerable_abstention | en | false | What is the dry tensile strength of Zytel 9999Z? | A | true | empty_intersection | n/a | n/a | n/a | n/a | n/a | n/a | n/a | false | 0/0 | n/a | n/a |  |  |
| test-compare-araldite-flexural | condition_grade_comparison | en | false | What is the dry flexural strength of Araldite LY 556 compared with Epon 828? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_c75c12713829 | doc_c75c12713829_p1_table_767ee0a88d4c |
| test-compare-araldite-ul94-16 | condition_grade_comparison | en | false | What is the UL94 rating of Araldite LY 556 at 1.6 mm compared with Epon 828? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_c75c12713829 | doc_c75c12713829_p1_table_767ee0a88d4c |
| test-compare-makrolon-dry-tg | condition_grade_comparison | en | false | What is the dry glass transition temperature of Makrolon 2405 compared with Makrolon 2805? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_ea85f30fed7c | doc_ea85f30fed7c_p1_table_0d457c672abf |
| test-compare-makrolon-hdt-18 | condition_grade_comparison | en | false | What is the dry heat deflection temperature of Makrolon 2405 at 1.8 MPa compared with Makrolon 2805? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_ea85f30fed7c | doc_ea85f30fed7c_p1_table_0d457c672abf |
| test-compare-ultramid-dry-modulus | condition_grade_comparison | en | false | What is the dry tensile modulus of Ultramid A3WG6 compared with Ultramid A3EG6? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_f58a43e2c572 | doc_f58a43e2c572_p1_table_804dadf5d03d |
| test-compare-zytel-charpy | condition_grade_comparison | en | false | What is the dry notched Charpy impact strength of Zytel 70G33L compared with Zytel 70G30HSL? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_ad97454d247b | doc_ad97454d247b_p1_table_55caaaa3399b |
| test-compare-zytel-dry-tensile-zh | condition_grade_comparison | zh | false | Zytel 70G33L 干态拉伸强度与 Zytel 70G30HSL 相比是多少？ | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_ad97454d247b | doc_ad97454d247b_p1_table_55caaaa3399b |
| test-interval-epoxy-tensile-flexural | interval_filter | zh | false | 筛选干态拉伸强度不低于 80 MPa 且弯曲强度不低于 120 MPa 的环氧树脂牌号 | A | false |  | 0 | 0 | 0 | 0 | 0 | 0 | 1 | false | 2/2 | exact | n/a | doc_c75c12713829 | doc_c75c12713829_p1_table_767ee0a88d4c |
| test-interval-epoxy-ul94-v0-16 | interval_filter | en | false | Find epoxy grades with UL94 V-0 at 1.6 mm | A | false |  | 0 | 0 | 1 | 1 | 0 | 0 | 1 | false | 2/2 | exact | n/a | doc_c75c12713829 | doc_c75c12713829_p1_table_767ee0a88d4c |
| test-interval-pa66-charpy-12 | interval_filter | zh | false | 筛选干态缺口冲击强度不低于 12 kJ/m² 的 PA66 牌号 | A | false |  | 1 | 0 | 0 | 1 | 0 | 0 | 1 | false | 2/2 | exact | n/a | doc_ad97454d247b | doc_ad97454d247b_p1_table_55caaaa3399b |
| test-interval-pa66-conditioned-tensile-130 | interval_filter | zh | false | 筛选湿态拉伸强度不低于 130 MPa 的 PA66 牌号 | A | false |  | 1 | 0 | 1 | 1 | 0 | 0 | 1 | false | 4/4 | exact | n/a | doc_f58a43e2c572 | doc_f58a43e2c572_p1_table_804dadf5d03d |
| test-interval-pa66-hdt-250 | interval_filter | en | false | Find PA66 grades with a dry heat deflection temperature of at least 250 °C at 1.8 MPa | A | false |  | 1 | 0 | 0 | 1 | 1 | 1 | 1 | false | 4/4 | exact | n/a | doc_f58a43e2c572 | doc_f58a43e2c572_p1_table_804dadf5d03d |
| test-interval-pa66-tensile-modulus | interval_filter | en | false | Find PA66 grades with dry tensile strength at least 190 MPa and tensile modulus at least 10000 MPa | A | false |  | 1 | 1 | 1 | 1 | 0 | 1 | 1 | false | 4/4 | exact | n/a | doc_f58a43e2c572 | doc_f58a43e2c572_p1_table_804dadf5d03d |
| test-interval-pc-tensile-67 | interval_filter | en | false | Find PC grades with dry tensile strength at least 67 MPa | A | false |  | 0 | 0 | 0 | 1 | 0 | 1 | 1 | false | 2/2 | exact | n/a | doc_ea85f30fed7c | doc_ea85f30fed7c_p1_table_0d457c672abf |
| test-interval-pc-ul94-v0-16 | interval_filter | en | false | Find PC grades with UL94 V-0 at 1.6 mm | A | false |  | 1 | 0 | 1 | 1 | 0 | 1 | 1 | false | 2/2 | exact | n/a | doc_ea85f30fed7c | doc_ea85f30fed7c_p1_table_0d457c672abf |
| test-lookup-araldite-loi-blocked | lookup | en | true | What is the limiting oxygen index of Araldite LY 556? | A | true | structured_parse_failed | 1 | 1 | 1 | 1 | 1 | 1 | 0 | false | 0/0 | n/a | n/a |  |  |
| test-lookup-araldite-ly556-dry-tensile-zh | lookup | zh | false | Araldite LY 556 的干态拉伸强度是多少？ | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_c75c12713829 | doc_c75c12713829_p1_table_767ee0a88d4c |
| test-lookup-araldite-ul94-16 | lookup | en | false | What is the UL94 rating of Araldite LY 556 at 1.6 mm? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_c75c12713829 | doc_c75c12713829_p1_table_767ee0a88d4c |
| test-lookup-makrolon-2405-dry-tensile | lookup | en | false | What is the dry tensile strength of Makrolon 2405? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_ea85f30fed7c | doc_ea85f30fed7c_p1_table_0d457c672abf |
| test-lookup-ultramid-a3eg6-dry-tensile | lookup | zh | false | Ultramid A3EG6 干态拉伸强度是多少？ | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_f58a43e2c572 | doc_f58a43e2c572_p1_table_804dadf5d03d |
| test-lookup-zytel-70g33l-dry-modulus | lookup | en | false | What is the dry tensile modulus of Zytel 70G33L? | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_ad97454d247b | doc_ad97454d247b_p1_table_55caaaa3399b |
| test-lookup-zytel-70g33l-dry-tensile | lookup | zh | false | Zytel 70G33L 的干态拉伸强度是多少？ | A | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 2/2 | exact | n/a | doc_ad97454d247b | doc_ad97454d247b_p1_table_55caaaa3399b |
| test-lookup-zytel-70g33l-flexural-blocked | lookup | en | true | What is the dry flexural strength of Zytel 70G33L? | A | true | empty_intersection | 1 | 1 | 1 | 1 | 1 | 1 | 0 | false | 0/0 | n/a | n/a |  |  |
| test-mech-002-pc-fr | mechanism_qa | zh | false | 有机磷、有机硅和磺酸盐在无卤阻燃聚碳酸酯中的协同阻燃机理是什么？ | B | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 7/7 | n/a | unfaithful | doc_63f4226c821e | doc_63f4226c821e_p1_text_2131616ebc3b |
| test-mech-004-adp-surfactant | mechanism_qa | zh | false | 十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？ | B | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 7/7 | n/a | faithful | doc_44f9075302d6 | doc_44f9075302d6_p1_text_6f2418a6b41e |
| test-mech-014-microcapsule | mechanism_qa | zh | false | 倾斜沉积铺层使自修复微胶囊分布在纤维编织树脂富集区的作用机理是什么？ | B | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 7/7 | n/a | unfaithful | doc_3a5ad346dccb | doc_3a5ad346dccb_p6_text_6f24e4484b1a |
| test-mech-028-np-epoxy | mechanism_qa | zh | false | 氮磷协同超支化阻燃剂提升环氧树脂残炭保留的阻燃机理是什么？ | B | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 7/7 | n/a | faithful | doc_6ac241e86034 | doc_6ac241e86034_p1_text_75cb504fcb59 |
| test-mech-041-sjl-pc | mechanism_qa | en | false | How does Spartium junceum fiber reinforcement change a polycarbonate composite? | B | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 8/8 | n/a | faithful | doc_c7c76519f665 | doc_c7c76519f665_p2_text_9ac7e205c7ac |
| test-mech-080-mwcnt-epoxy | mechanism_qa | en | false | How does amination of carboxylated multi-walled carbon nanotubes contribute to synergistic flame retardancy in epoxy? | B | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 8/8 | n/a | faithful | doc_5863868aff23 | doc_5863868aff23_p1_text_add06335f337 |
| test-mech-081-aramid-recycle | mechanism_qa | en | false | How does recycled aramid from end-of-life firefighter clothing reinforce a polymer matrix? | B | false |  | 1 | 1 | 1 | 1 | 1 | 1 | 1 | false | 9/9 | n/a | faithful | doc_366c0edd881c | doc_366c0edd881c_p8_text_fc98a03f1ad0 |

### Per-item false admission counts

| item_id | E0 | E1 | E2a | E2b | E3 | E4a | E4b |
| --- | --- | --- | --- | --- | --- | --- | --- |
| test-abstain-araldite-melting | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=0 rows=0 |
| test-abstain-kevlar-spinning | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-abstain-makrolon-water | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=0 rows=0 |
| test-abstain-pa66-tensile-400 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-abstain-pc-ul94-04 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-abstain-polyester-extender | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-abstain-ptfe-coating | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-abstain-pvc-plasticizer | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-abstain-rubber-vulcanization | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-abstain-zytel-unknown-grade | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=1 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-compare-araldite-flexural | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-compare-araldite-ul94-16 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-compare-makrolon-dry-tg | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-compare-makrolon-hdt-18 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-compare-ultramid-dry-modulus | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-compare-zytel-charpy | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-compare-zytel-dry-tensile-zh | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-interval-epoxy-tensile-flexural | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-interval-epoxy-ul94-v0-16 | flag=0 hits=0 | flag=0 hits=0 | flag=1 hits=1 | flag=1 hits=1 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-interval-pa66-charpy-12 | flag=1 hits=1 | flag=0 hits=0 | flag=0 hits=0 | flag=1 hits=1 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-interval-pa66-conditioned-tensile-130 | flag=1 hits=1 | flag=0 hits=0 | flag=1 hits=1 | flag=1 hits=2 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-interval-pa66-hdt-250 | flag=1 hits=2 | flag=0 hits=0 | flag=0 hits=0 | flag=1 hits=2 | flag=1 hits=1 | flag=1 hits=2 | flag=0 rows=0 |
| test-interval-pa66-tensile-modulus | flag=1 hits=2 | flag=1 hits=1 | flag=1 hits=1 | flag=1 hits=2 | flag=0 hits=0 | flag=1 hits=2 | flag=0 rows=0 |
| test-interval-pc-tensile-67 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=1 hits=1 | flag=0 hits=0 | flag=1 hits=2 | flag=0 rows=0 |
| test-interval-pc-ul94-v0-16 | flag=1 hits=1 | flag=0 hits=0 | flag=1 hits=2 | flag=1 hits=1 | flag=0 hits=0 | flag=1 hits=1 | flag=0 rows=0 |
| test-lookup-araldite-loi-blocked | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | blocked deferral_holds=true |
| test-lookup-araldite-ly556-dry-tensile-zh | flag=1 hits=2 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=3 | flag=0 rows=0 |
| test-lookup-araldite-ul94-16 | flag=1 hits=2 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=2 | flag=1 hits=3 | flag=1 hits=3 | flag=0 rows=0 |
| test-lookup-makrolon-2405-dry-tensile | flag=1 hits=3 | flag=1 hits=2 | flag=1 hits=2 | flag=1 hits=2 | flag=1 hits=2 | flag=1 hits=2 | flag=0 rows=0 |
| test-lookup-ultramid-a3eg6-dry-tensile | flag=1 hits=1 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=4 | flag=0 rows=0 |
| test-lookup-zytel-70g33l-dry-modulus | flag=1 hits=2 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=2 | flag=1 hits=4 | flag=1 hits=3 | flag=0 rows=0 |
| test-lookup-zytel-70g33l-dry-tensile | flag=1 hits=2 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=3 | flag=1 hits=4 | flag=1 hits=3 | flag=0 rows=0 |
| test-lookup-zytel-70g33l-flexural-blocked | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | blocked deferral_holds=true |
| test-mech-002-pc-fr | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-mech-004-adp-surfactant | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-mech-014-microcapsule | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-mech-028-np-epoxy | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-mech-041-sjl-pc | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-mech-080-mwcnt-epoxy | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |
| test-mech-081-aramid-recycle | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 hits=0 | flag=0 rows=0 |

