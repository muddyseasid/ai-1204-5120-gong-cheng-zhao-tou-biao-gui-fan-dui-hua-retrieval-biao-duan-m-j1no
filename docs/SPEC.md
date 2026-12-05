# 工程招投标规范对话检索与标段密级版本失效 — 系统契约规范

## 1. 数据模型与 SQLite WAL 表结构

数据库默认以 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON` 启动，包含 5 张核心表：

- `tender_clauses`：存储标段（`lot_code`）、密级（`security_level`）、工程量清单编码（`boq_code`）、条款版次（`revision_no`）、生效时间窗（`effective_from` / `effective_until`）、替代指向（`superseded_by`）、状态（`ACTIVE` / `SUPERSEDED` / `REVOKED`）与原始文本（`raw_text`）。
- `addendum_revisions`：记录补遗编号、父版本与新版本（乐观锁推进）、生效时点、开标截止时点、废止条款集与新条款集。
- `lot_acl_grants`：记录主体（`principal_id`）授权标段集合（`allowed_lots_json`）、最高可读密级（`max_security_level`）与 `acl_edition_no`。
- `vault_state_meta`：全局单行状态元数据，维护 `edition_no`、`acl_edition_no`、`policy_hash` 与策略 JSON。
- `qa_audit_records`：保存每次答疑依据单的会话、主体、开标时点、引用条款集以及独立合规核验结果（`leaked_count`、`expired_count`、`offset_mismatch_count`）。

## 2. 密级与标段隔离策略

密级严格按序分级，未登记密级按 fail-closed 原则拒绝访问：

| 密级标识 | 数值等级 | 典型招标文件范围 |
| --- | --- | --- |
| `PUBLIC` | 0 | 招标公告、履约担保、通用合同条款 |
| `BIDDER_ONLY` | 1 | 已购标投标人可见的技术规范、主材调差、补遗答疑 |
| `CONFIDENTIAL_FLOOR` | 2 | 招标控制价内部测算说明、设备复核限价 |
| `SECRET_RESERVE` | 3 | 评标底价下浮基准系数、异常低价评审参数 |

前置 ACL 门禁在检索之前构造授权条款子集；当主体被撤权（`allowed_lots=[]`）、请求跨标段或未登记时，直接返回空授权集，下游检索模块严禁回退至全库。

## 3. 开标时点条款失效规则

在指定 `bid_opening_time`（UTC ISO-8601）下，条款必须同时满足以下条件才可进入答疑依据单：
1. `status != "REVOKED"`；
2. `effective_from <= bid_opening_time`（拒绝引用尚未生效的未来补遗）；
3. `effective_until is None or effective_until > bid_opening_time`；
4. 沿 `superseded_by` 追踪无环路，且不存在已在 `bid_opening_time` 生效的替代条款。

若命中条款全部被屏蔽或主体无权访问，M6 必须显式输出 `REFUSED_ACL_DENIED` 或 `REFUSED_NO_VALID_CLAUSE`，引文数组为空。

### 3.1 同标段同清单项生效时间窗重叠防护（INV-09）

补遗发版必须承接复杂补遗（一废多补遗、被覆盖条款并入），同时防止新旧条款在开标时点并行有效：

- **重叠检测键**：`(lot_code, boq_code, security_level)`。同标段、同工程量清单项、同密级层级下，若拟写入的新条款与任一未在本补遗声明废止的 `ACTIVE` 条款的半开生效时间窗 `[effective_from, effective_until)` 相交，且两者在开标截止时点同时处于有效状态，即判定为并存冲突。跨密级条款（如通用条款与绝密控制价）受众不同，属合法分层并存，不计冲突。
- **发版入口裁决**（`overlap_resolution_mode`）：
  - `REJECT_BATCH`（默认，fail-closed）：整批退回，抛出 `OverlapWindowConflictError`（HTTP `422`），回执附带逐组冲突明细，要求补齐废止关系后重新提交，事务不落盘。
  - `MERGE_REVOKE_COVERED`：把被覆盖的 ACTIVE 条款并入本补遗一并废止（置 `SUPERSEDED`、关窗、补 `superseded_by`），并在回执 `merged_revoked_ids` 与 `origin_map` 中留痕。
- **替代链来源可溯（INV-10）**：一废多补遗必须通过 `supersession_map`（`{新条款id: 原条款id}`）显式声明承接关系，保证每条新条款都能沿替代链追到原条款；缺失或映射到不存在条款时抛出 `SupersessionTraceabilityError`（HTTP `422`）。未显式声明时仅允许单新条款承接全部旧条款（兼容历史单条补遗）。
- **评标入口联动**：M4 检索排序对冲突组条款沉底并打 `coexistence_conflict` 标记；M5 屏蔽器把同组并行有效条款改判 `COEXISTING_WINDOW_CONFLICT`；M6 输出 `REFUSED_COEXISTING_CLAUSE_CONFLICT` 显式拒答；M7 独立全库巡检并把冲突计入 `coexistence_conflict_count`，`zero_coexistence_conflict_invariant` 为假时合规核验不通过。并存冲突不得被检索排序或审计对账判作正常结果。

## 4. HTTP API 契约

服务监听 `--host` 与 `--port`（容器内默认 `8000`，Compose 映射宿主机 `18320`）：

- `GET /healthz`：返回服务状态、WAL 模式与当前 `edition_no` / `acl_edition_no` / `policy_hash`。
- `GET /routes`：返回全部注册路由清单。
- `GET /api/v1/version`：返回版本令牌及 M2/M4/M5 缓存状态。
- `GET /api/v1/clauses?lot=LOT-A`：查询招标条款清单。
- `GET /api/v1/audit?lot=LOT-A&principal_id=...`：查询审计台账与合规汇总。
- `POST /api/v1/dialog/normalize`：M1 多轮追问指代补全与偏移映射。
- `POST /api/v1/acl/filter`：M2 单条或拼批前置 ACL 过滤。
- `POST /api/v1/addendum/publish`：M3 乐观锁补遗提交（版本冲突返回 `409`，时间窗/环路/来源链断裂/并存重叠返回 `422`）。请求体可选 `overlap_resolution_mode`（`REJECT_BATCH` 默认 / `MERGE_REVOKE_COVERED`）与 `supersession_map`（一废多补遗来源映射）；重叠退回时 422 响应体含 `conflict_kind=COEXISTING_WINDOW_OVERLAP` 与逐组 `conflicts` 明细。
- `POST /api/v1/policy/update`：M3 更新策略并刷新 `policy_hash`。
- `POST /api/v1/qa/ask`：端到端检索、开标时点屏蔽、偏移核验合成与审计落盘。
- `POST /api/v1/audit/export`：M7 原子导出合规审计 JSON 文件。
