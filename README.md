> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 工程招投标规范对话检索与标段密级版本失效（`tender_rag_vault`）

基于 Python 3.11 纯标准库实现的工程招投标规范多轮对话检索与合规核验服务。面向造价师多轮评标追问、招标补遗生效链与标段底价密级隔离场景，按开标时点自动屏蔽已废止或未生效条款，输出逐句绑定原文字符级偏移的答疑依据单与零越权审计台账。

## 核心架构

系统由 7 个物理隔离的领域子包构成严格无环依赖图（DAG）：

- `bid_dialog_normalizer`（M1）：多轮评标追问指代补全、标段/清单项切分与 NFKC/零宽字符原文 Offset 精确映射。
- `lot_secret_acl_gate`（M2）：标段权限与底价密级检索前置过滤，保障单条与拼批隔离不变性。
- `addendum_timeline_db`（M3）：SQLite WAL 补遗生效链乐观锁版本推进、生效时间窗冲突检测与配置哈希传播。
- `clause_dual_retriever`（M4）：BM25 与工程量清单语义向量 RRF 秩融合检索、数值稳定归一、空授权集安全语义与配置哈希缓存失效。
- `expired_term_shield`（M5）：按开标时点追踪多跳替代链并屏蔽已废止/未生效条款。
- `verified_answer_forge`（M6）：逐句引用原文偏移还原校验、答疑依据单合成与无有效条款显式拒答。
- `bidding_qa_journal`（M7）：SQLite WAL 审计台账记录、零越权零失效核验与原子 JSON 导出。

详见 [docs/SPEC.md](docs/SPEC.md)。

## 快速运行（零第三方依赖）

```bash
# 1. 运行全部单元测试与端到端集成测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 运行正常评标多轮对话演示（输出结构化 JSON）
PYTHONPATH=src python3 -m tender_rag_vault.cli demo

# 3. 运行退化与越权/脏文本演练（输出结构化 JSON）
PYTHONPATH=src python3 -m tender_rag_vault.cli degraded

# 4. 启动纯标准库 HTTP API 服务
PYTHONPATH=src python3 -m tender_rag_vault.server --host 127.0.0.1 --port 8000
```

## 容器部署

```bash
docker compose up --build
# 服务健康检查：http://127.0.0.1:18320/healthz
```
