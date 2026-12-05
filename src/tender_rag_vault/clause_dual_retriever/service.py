"""M4 对外门面服务：带配置哈希自动失效缓存的 BM25 + 语义向量 RRF 双路检索。"""

from __future__ import annotations

import hashlib

from tender_rag_vault.addendum_timeline_db.contracts import VaultVersionToken
from tender_rag_vault.bid_dialog_normalizer.contracts import ResolvedBidQuery
from tender_rag_vault.bid_dialog_normalizer.service import BidDialogNormalizerService
from tender_rag_vault.lot_secret_acl_gate.contracts import AclGateDecision

from .contracts import (
    EMPTY_REASON_AUTHORIZED_SET,
    RetrievalCacheTelemetry,
    RetrievalOutcome,
)
from .hybrid_ranker import AuthorizedClauseIndex, rank_with_rrf_fusion


class ClauseDualRetrieverService:
    """受 M3 policy_hash 驱动缓存失效的招标条款双路 RRF 检索服务。"""

    def __init__(self, normalizer: BidDialogNormalizerService | None = None) -> None:
        self._normalizer = normalizer or BidDialogNormalizerService()
        self._active_policy_hash: str | None = None
        self._index_cache: dict[str, AuthorizedClauseIndex] = {}
        self._evictions: int = 0
        self._total_builds: int = 0

    def _evict_if_stale(self, policy_hash: str) -> None:
        if self._active_policy_hash is not None and self._active_policy_hash != policy_hash:
            self._evictions += len(self._index_cache)
            self._index_cache.clear()
        self._active_policy_hash = policy_hash

    @staticmethod
    def _pool_fingerprint(acl_decision: AclGateDecision) -> str:
        joined = "|".join(acl_decision.authorized_clause_ids)
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]

    def retrieve(
        self,
        resolved_query: ResolvedBidQuery,
        acl_decision: AclGateDecision,
        version_token: VaultVersionToken,
        top_k: int | None = None,
    ) -> RetrievalOutcome:
        """在已授权条款集合上执行双路检索，严禁回退至未过滤语料。"""
        self._evict_if_stale(version_token.policy_hash)

        if acl_decision.denied_entirely or not acl_decision.authorized_clauses:
            telemetry = RetrievalCacheTelemetry(
                policy_hash=version_token.policy_hash,
                cache_hit=False,
                evictions=self._evictions,
                total_builds=self._total_builds,
            )
            return RetrievalOutcome(
                resolved_query=resolved_query.resolved_query,
                policy_hash=version_token.policy_hash,
                addendum_edition=version_token.edition_no,
                authorized_pool_size=0,
                hits=(),
                empty_reason=EMPTY_REASON_AUTHORIZED_SET,
                telemetry=telemetry,
            )

        pool_key = f"{version_token.policy_hash}:{self._pool_fingerprint(acl_decision)}"
        cached_index = self._index_cache.get(pool_key)
        cache_hit = cached_index is not None
        if cached_index is None:
            vector_dim = int(version_token.policy.get("retrieval", {}).get("vector_dim", 64))
            cached_index = AuthorizedClauseIndex(
                clauses=acl_decision.authorized_clauses,
                normalizer=self._normalizer,
                vector_dim=vector_dim,
            )
            self._index_cache[pool_key] = cached_index
            self._total_builds += 1

        hits, empty_reason = rank_with_rrf_fusion(
            index=cached_index,
            resolved_query=resolved_query,
            version_token=version_token,
            top_k=top_k,
        )
        telemetry = RetrievalCacheTelemetry(
            policy_hash=version_token.policy_hash,
            cache_hit=cache_hit,
            evictions=self._evictions,
            total_builds=self._total_builds,
        )
        return RetrievalOutcome(
            resolved_query=resolved_query.resolved_query,
            policy_hash=version_token.policy_hash,
            addendum_edition=version_token.edition_no,
            authorized_pool_size=len(acl_decision.authorized_clauses),
            hits=hits,
            empty_reason=empty_reason,
            telemetry=telemetry,
        )

    def cache_stats(self) -> dict[str, int | str | None]:
        return {
            "active_policy_hash": self._active_policy_hash,
            "cached_pools": len(self._index_cache),
            "evictions": self._evictions,
            "total_builds": self._total_builds,
        }
