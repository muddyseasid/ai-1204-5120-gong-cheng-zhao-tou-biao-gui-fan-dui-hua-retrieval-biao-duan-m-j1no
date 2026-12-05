# 系统设计文档 · 工程招投标规范对话检索与标段密级版本失效（`tender_rag_vault`）

## 1. 系统定位与架构概览

- 领域分类：`AI/ML - 搜索与推荐`
- 交付形态：纯后端（Python 3.11 纯标准库 CLI + `ThreadingHTTPServer` 诊断与业务 API）
- 核心业务对象：造价师多轮评标条款追问 + 补遗文件生效链 + 标段密级 ACL → 按开标时点屏蔽失效条款并绑定标段权限的答疑依据单
- **业务对象与输出**：对象：造价师多轮评标条款追问与补遗文件生效链及标段 ACL；结果：按开标时点屏蔽失效条款并绑定标段权限的答疑依据单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 评标追问解析与偏移映射 | 造价师多轮评标追问指代补全、标段/清单项切分与原文字符级 Offset 精确映射 | 模块门面 `service.py` | `src/tender_rag_vault/bid_dialog_normalizer/dialog_parser.py`, `src/tender_rag_vault/bid_dialog_normalizer/contracts.py`, `src/tender_rag_vault/bid_dialog_normalizer/service.py` | `tests/test_bid_dialog_normalizer.py` |
| 标段密级前置 ACL 门禁 | 标段权限与底价密级 ACL 检索前置过滤及单条/拼批不变性权限隔离 | 模块门面 `service.py` | `src/tender_rag_vault/lot_secret_acl_gate/acl_filter.py`, `src/tender_rag_vault/lot_secret_acl_gate/contracts.py`, `src/tender_rag_vault/lot_secret_acl_gate/service.py` | `tests/test_lot_secret_acl_gate.py` |
| 补遗生效链 WAL 账本 | SQLite WAL 招标补遗生效链乐观锁版本推进、生效时间窗冲突检测与配置哈希缓存失效 | 模块门面 `service.py` | `src/tender_rag_vault/addendum_timeline_db/revision_ledger.py`, `src/tender_rag_vault/addendum_timeline_db/contracts.py`, `src/tender_rag_vault/addendum_timeline_db/service.py` | `tests/test_addendum_timeline_db.py` |
| 招标条款双路 RRF 检索 | 招标条款 BM25 与工程量清单语义向量 RRF 秩融合检索、数值稳定归一与空授权集安全语义 | 模块门面 `service.py` | `src/tender_rag_vault/clause_dual_retriever/hybrid_ranker.py`, `src/tender_rag_vault/clause_dual_retriever/contracts.py`, `src/tender_rag_vault/clause_dual_retriever/service.py` | `tests/test_clause_dual_retriever.py` |
| 开标时点失效条款屏蔽 | 按开标时点剔除已被补遗废止、撤销或未生效招标条款，阻断过期评标依据 | 模块门面 `service.py` | `src/tender_rag_vault/expired_term_shield/validity_guard.py`, `src/tender_rag_vault/expired_term_shield/contracts.py`, `src/tender_rag_vault/expired_term_shield/service.py` | `tests/test_expired_term_shield.py` |
| 依据单偏移校验与合成 | 逐句引用偏移还原校验与可溯源答疑依据单合成，无合法有效条款时显式拒答 | 模块门面 `service.py` | `src/tender_rag_vault/verified_answer_forge/citation_binder.py`, `src/tender_rag_vault/verified_answer_forge/contracts.py`, `src/tender_rag_vault/verified_answer_forge/service.py` | `tests/test_verified_answer_forge.py` |
| 评标问答审计台账核验 | 招投标问答权限与补遗版本审计台账落盘、原子 JSON 导出与零越权零失效核验 | 模块门面 `service.py` | `src/tender_rag_vault/bidding_qa_journal/audit_ledger.py`, `src/tender_rag_vault/bidding_qa_journal/contracts.py`, `src/tender_rag_vault/bidding_qa_journal/service.py` | `tests/test_bidding_qa_journal.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 | 并发写入陈旧版本号覆盖补遗链、生效时间窗倒挂、超开标截止时点或替代链成环 | 在 `BEGIN IMMEDIATE` 事务内校验 `expected_edition_no` 并执行图环路与时间窗检查 | `src/tender_rag_vault/addendum_timeline_db/revision_ledger.py:198` | `tests/test_addendum_timeline_db.py::TestAddendumTimelineDb::test_optimistic_lock_rejects_stale_edition_writer`, `tests/test_addendum_timeline_db.py::TestAddendumTimelineDb::test_temporal_inversion_and_post_deadline_blocked`, `tests/test_addendum_timeline_db.py::TestAddendumTimelineDb::test_self_cycle_supersession_rejected` |
| 并发更新乐观锁冲突拦截 | 进程异常退出导致状态半写或导出文件撕裂 | 采用 SQLite WAL 事务提交版本令牌并经同目录临时文件 + `fsync` + `os.replace` 原子落盘 | `src/tender_rag_vault/core/tender_wal_db.py:187`, `src/tender_rag_vault/core/tender_wal_db.py:230` | `tests/test_addendum_timeline_db.py::TestAddendumTimelineDb::test_sqlite_wal_mode_and_version_token_propagation`, `tests/test_bidding_qa_journal.py::TestBiddingQaJournal::test_atomic_json_export_produces_valid_file_with_checksum` |
| 极端得分数值溢出稳定性 | 检索得分零方差除零、零范数向量、`NaN/Inf` 污染或 Softmax 指数溢出 | 采用有限性过滤、零方差降级与平移最大值稳定 Softmax | `src/tender_rag_vault/clause_dual_retriever/hybrid_ranker.py:48`, `src/tender_rag_vault/clause_dual_retriever/hybrid_ranker.py:68` | `tests/test_clause_dual_retriever.py::TestClauseDualRetriever::test_numerical_stability_zero_variance_nan_inf_and_zero_vectors` |
| 空集与零正样本安全评测 | BM25 无界分值在线性加权时淹没语义近义通道 | 构建工程量清单语义概念与哈希单位向量，采用 Reciprocal Rank Fusion 秩融合输出有界稳定排序 | `src/tender_rag_vault/clause_dual_retriever/hybrid_ranker.py:217` | `tests/test_clause_dual_retriever.py::TestClauseDualRetriever::test_rrf_fuses_bm25_and_semantic_synonym_without_scale_domination` |
| 多字节混排与偏移映射保真 | 全角数字/符号、全角空格、CRLF 与零宽字符归一化后字符串长度变化导致引文 Offset 漂移 | 建立逐字符原文 `[orig_start, orig_end)` 映射表并逐句还原校验 | `src/tender_rag_vault/bid_dialog_normalizer/dialog_parser.py:33`, `src/tender_rag_vault/bid_dialog_normalizer/dialog_parser.py:160` | `tests/test_bid_dialog_normalizer.py::TestBidDialogNormalizer::test_fullwidth_zero_width_crlf_offset_roundtrip`, `tests/test_bid_dialog_normalizer.py::TestBidDialogNormalizer::test_clause_segmentation_preserves_exact_raw_slices` |
| 多路异构分数融合与位置纠偏 | 空授权候选集或纯空白追问触发除零崩溃或误回退检索全库 | 检索前拦截并显式返回 `EMPTY_AUTHORIZED_SET` / `EMPTY_QUERY` 空结果语义 | `src/tender_rag_vault/clause_dual_retriever/service.py:41`, `src/tender_rag_vault/clause_dual_retriever/hybrid_ranker.py:217` | `tests/test_clause_dual_retriever.py::TestClauseDualRetriever::test_empty_authorized_set_fails_closed_without_corpus_fallback`, `tests/test_clause_dual_retriever.py::TestClauseDualRetriever::test_blank_query_returns_empty_query_reason` |
| 单条与拼批推理结果一致性 | 检索后置过滤导致未授权底价密级混入 IDF 统计或拼批时跨主体串权 | 前置 ACL 门禁在检索前构造只读授权候选集，并保证单条与混批/反序拼批结果严格一致 | `src/tender_rag_vault/lot_secret_acl_gate/acl_filter.py:87`, `src/tender_rag_vault/lot_secret_acl_gate/acl_filter.py:199` | `tests/test_lot_secret_acl_gate.py::TestLotSecretAclGate::test_pre_retrieval_blocks_secret_and_cross_lot_clauses`, `tests/test_lot_secret_acl_gate.py::TestLotSecretAclGate::test_single_item_vs_batch_invariance_under_mixed_clearances` |
| 版本与参数变更缓存自动失效 | 补遗版本推进、ACL 更新或检索超参调整后仍命中陈旧索引缓存 | 以 M3 生成的 `policy_hash` 作为索引缓存键，配置哈希变更自动驱逐并重建索引 | `src/tender_rag_vault/addendum_timeline_db/revision_ledger.py:335`, `src/tender_rag_vault/clause_dual_retriever/service.py:30` | `tests/test_addendum_timeline_db.py::TestAddendumTimelineDb::test_policy_update_changes_config_hash`, `tests/test_clause_dual_retriever.py::TestClauseDualRetriever::test_cache_hits_same_policy_hash_and_evicts_on_policy_change` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。
- **生效窗不重叠与来源链闭合**：同标段同清单项同密级条款的半开生效窗不得在开标时点并行有效；发版默认整批退回（`REJECT_BATCH`），或由发版入口裁决并入废止（`MERGE_REVOKE_COVERED`）。一废多补遗必须经 `supersession_map` 让每条新条款沿替代链追到原条款；评标侧 M4/M5/M6/M7 全链路把并存冲突标记、屏蔽、拒答并计入审计，禁止判作正常结果。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
