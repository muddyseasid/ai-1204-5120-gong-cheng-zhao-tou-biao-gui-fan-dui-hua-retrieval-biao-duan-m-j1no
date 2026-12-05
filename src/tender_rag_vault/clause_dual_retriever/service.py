"""M4 对外门面服务：带配置哈希自动失效缓存的 BM25 + 语义向量 RRF 双路检索。"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Sequence

from tender_rag_vault.addendum_timeline_db.contracts import (
    TenderClauseRecord,
    VaultVersionToken,
)
from tender_rag_vault.bid_dialog_normalizer.contracts import ResolvedBidQuery
from tender_rag_vault.bid_dialog_normalizer.service import BidDialogNormalizerService
from tender_rag_vault.core import parse_utc_iso
from tender_rag_vault.lot_secret_acl_gate.contracts import AclGateDecision

from .contracts import (
    EMPTY_REASON_AUTHORIZED_SET,
    RetrievalCacheTelemetry,
    RetrievalOutcome,
)
from .hybrid_ranker import AuthorizedClauseIndex, rank_with_rrf_fusion


def _active_at(clause: TenderClauseRecord, moment: datetime) -> bool:
    """条款在指定时点是否处于其生效时间窗内且未撤销。"""
    if clause.status.upper() == "REVOKED":
        return False
    start = parse_utc_iso(clause.effective_from)
    if start is None or start > moment:
        return False
    if clause.effective_until is None:
        return True
    end = parse_utc_iso(clause.effective_until)
    return end is None or end > moment


def detect_pool_coexistence(
    clauses: Sequence[TenderClauseRecord],
    bid_opening_time: str | None,
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """检索池内在开标时点同标段同清单项且同密级层级的并行有效条款检测（排序前预警）。

    跨密级条款受众不同，属合法分层并存，不计入并存冲突。
    """
    opening = parse_utc_iso(bid_opening_time) if bid_opening_time else None
    if opening is None:
        return (), ()
    groups: dict[tuple[str, str, str], list[str]] = {}
    for clause in clauses:
        if not _active_at(clause, opening):
            continue
        key = (clause.lot_code.upper(), clause.boq_code, clause.security_level.upper())
        groups.setdefault(key, []).append(clause.clause_id)
    conflict_groups = tuple(tuple(sorted(set(ids))) for ids in groups.values() if len(set(ids)) >= 2)
    conflict_ids = tuple(sorted({cid for group in conflict_groups for cid in group}))
    return conflict_ids, conflict_groups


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
        bid_opening_time: str | None = None,
    ) -> RetrievalOutcome:
        """在已授权条款集合上执行双路检索，严禁回退至未过滤语料。"""
        self._evict_if_stale(version_token.policy_hash)

        conflict_ids, conflict_groups = detect_pool_coexistence(
            acl_decision.authorized_clauses,
            bid_opening_time,
        )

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
                coexistence_conflict_ids=conflict_ids,
                coexistence_conflict_groups=conflict_groups,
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
            coexistence_conflict_ids=conflict_ids,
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
            coexistence_conflict_ids=conflict_ids,
            coexistence_conflict_groups=conflict_groups,
        )

    def cache_stats(self) -> dict[str, int | str | None]:
        return {
            "active_policy_hash": self._active_policy_hash,
            "cached_pools": len(self._index_cache),
            "evictions": self._evictions,
            "total_builds": self._total_builds,
        }
