"""M4 双路检索命中结果、空集语义与缓存失效遥测契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tender_rag_vault.addendum_timeline_db.contracts import TenderClauseRecord

EMPTY_REASON_AUTHORIZED_SET = "EMPTY_AUTHORIZED_SET"
EMPTY_REASON_QUERY = "EMPTY_QUERY"
EMPTY_REASON_NO_MATCH = "NO_MATCHING_CLAUSE"
COEXISTENCE_CONFLICT_REASON = "COEXISTING_WINDOW_CONFLICT"


@dataclass(frozen=True)
class DualRetrievalHit:
    """单条招标条款的 BM25 与语义向量 RRF 秩融合打分明细。"""

    clause: TenderClauseRecord
    bm25_score: float
    semantic_score: float
    bm25_norm: float
    semantic_norm: float
    bm25_rank: int
    semantic_rank: int
    rrf_score: float
    softmax_prob: float
    coexistence_conflict: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause.clause_id,
            "lot_code": self.clause.lot_code,
            "security_level": self.clause.security_level,
            "boq_code": self.clause.boq_code,
            "revision_no": self.clause.revision_no,
            "status": self.clause.status,
            "bm25_score": round(self.bm25_score, 6),
            "semantic_score": round(self.semantic_score, 6),
            "bm25_norm": round(self.bm25_norm, 6),
            "semantic_norm": round(self.semantic_norm, 6),
            "bm25_rank": self.bm25_rank,
            "semantic_rank": self.semantic_rank,
            "rrf_score": round(self.rrf_score, 6),
            "softmax_prob": round(self.softmax_prob, 6),
            "coexistence_conflict": self.coexistence_conflict,
        }


@dataclass(frozen=True)
class RetrievalCacheTelemetry:
    """检索索引与结果缓存随配置哈希失效的运行统计。"""

    policy_hash: str
    cache_hit: bool
    evictions: int
    total_builds: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_hash": self.policy_hash,
            "cache_hit": self.cache_hit,
            "evictions": self.evictions,
            "total_builds": self.total_builds,
        }


@dataclass(frozen=True)
class RetrievalOutcome:
    """双路 RRF 检索完整输出，含空授权集安全语义。"""

    resolved_query: str
    policy_hash: str
    addendum_edition: int
    authorized_pool_size: int
    hits: tuple[DualRetrievalHit, ...]
    empty_reason: str | None
    telemetry: RetrievalCacheTelemetry
    coexistence_conflict_ids: tuple[str, ...] = ()
    coexistence_conflict_groups: tuple[tuple[str, ...], ...] = ()

    def has_coexistence_conflict(self) -> bool:
        return bool(self.coexistence_conflict_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "resolved_query": self.resolved_query,
            "policy_hash": self.policy_hash,
            "addendum_edition": self.addendum_edition,
            "authorized_pool_size": self.authorized_pool_size,
            "hit_count": len(self.hits),
            "empty_reason": self.empty_reason,
            "telemetry": self.telemetry.to_dict(),
            "has_coexistence_conflict": self.has_coexistence_conflict(),
            "coexistence_conflict_ids": list(self.coexistence_conflict_ids),
            "coexistence_conflict_groups": [list(g) for g in self.coexistence_conflict_groups],
            "hits": [h.to_dict() for h in self.hits],
        }
