"""M5 对外门面服务：按开标时点与 M3 补遗版本快照执行失效条款屏蔽。"""

from __future__ import annotations

from typing import Sequence

from tender_rag_vault.addendum_timeline_db.contracts import (
    TenderClauseRecord,
    VaultVersionToken,
)
from tender_rag_vault.addendum_timeline_db.service import AddendumTimelineService
from tender_rag_vault.core import parse_utc_iso

from .contracts import CoexistenceConflictVerdict, ShieldedClauseVerdict, TemporalShieldReport
from .validity_guard import (
    detect_coexistence_conflicts,
    evaluate_clause_at_bid_opening,
    shield_candidate_clauses,
    trace_supersession_chain,
)


class ExpiredTermShieldService:
    """绑定 M3 补遗版本令牌的开标时点条款失效屏蔽服务。"""

    def __init__(self, timeline_service: AddendumTimelineService) -> None:
        self._timeline = timeline_service
        self._cached_hash: str | None = None
        self._clause_index: dict[str, TenderClauseRecord] = {}
        self._reloads: int = 0

    def _sync_clause_index(
        self,
        version_token: VaultVersionToken | None = None,
    ) -> tuple[VaultVersionToken, dict[str, TenderClauseRecord]]:
        token = version_token or self._timeline.current_version_token()
        if self._cached_hash != token.policy_hash:
            self._clause_index = {c.clause_id: c for c in self._timeline.list_clauses()}
            self._cached_hash = token.policy_hash
            self._reloads += 1
        return token, self._clause_index

    def shield_candidates(
        self,
        candidates: Sequence[TenderClauseRecord],
        bid_opening_time: str,
        version_token: VaultVersionToken | None = None,
    ) -> TemporalShieldReport:
        token, index = self._sync_clause_index(version_token)
        merged_index = dict(index)
        for c in candidates:
            merged_index.setdefault(c.clause_id, c)
        return shield_candidate_clauses(
            candidates=candidates,
            bid_opening_time=bid_opening_time,
            full_clause_index=merged_index,
            version_token=token,
        )

    def inspect_clause(
        self,
        clause_id: str,
        bid_opening_time: str,
        version_token: VaultVersionToken | None = None,
    ) -> ShieldedClauseVerdict | None:
        token, index = self._sync_clause_index(version_token)
        clause = index.get(clause_id)
        if clause is None:
            return None
        timeline_cfg = token.policy.get("timeline", {})
        return evaluate_clause_at_bid_opening(
            clause=clause,
            bid_opening_time=bid_opening_time,
            clause_index=index,
            max_hops=int(timeline_cfg.get("max_supersession_hops", 16)),
            allow_future=bool(timeline_cfg.get("allow_future_addendum_citations", False)),
        )

    def find_active_replacement(
        self,
        clause_id: str,
        bid_opening_time: str,
        version_token: VaultVersionToken | None = None,
    ) -> str | None:
        token, index = self._sync_clause_index(version_token)
        opening_dt = parse_utc_iso(bid_opening_time)
        if opening_dt is None or clause_id not in index:
            return None
        _, replacement_id, has_cycle = trace_supersession_chain(
            start_clause_id=clause_id,
            clause_index=index,
            bid_opening_dt=opening_dt,
            max_hops=int(token.policy.get("timeline", {}).get("max_supersession_hops", 16)),
        )
        return None if has_cycle else replacement_id

    def scan_coexistence_conflicts(
        self,
        bid_opening_time: str,
        lot_code: str | None = None,
        version_token: VaultVersionToken | None = None,
    ) -> tuple[CoexistenceConflictVerdict, ...]:
        """对全库（或指定标段）做开标时点并存冲突巡检，供检索排序与审计对账使用。"""
        token, index = self._sync_clause_index(version_token)
        clauses = list(index.values())
        if lot_code:
            clauses = [c for c in clauses if c.lot_code == lot_code.upper()]
        timeline_cfg = token.policy.get("timeline", {})
        max_hops = int(timeline_cfg.get("max_supersession_hops", 16))
        allow_future = bool(timeline_cfg.get("allow_future_addendum_citations", False))
        verdicts = {}
        for clause in clauses:
            verdicts[clause.clause_id] = evaluate_clause_at_bid_opening(
                clause=clause,
                bid_opening_time=bid_opening_time,
                clause_index=index,
                max_hops=max_hops,
                allow_future=allow_future,
            )
        return detect_coexistence_conflicts(clauses, verdicts, bid_opening_time)

    def snapshot_stats(self) -> dict[str, int | str | None]:
        return {
            "cached_policy_hash": self._cached_hash,
            "snapshot_reloads": self._reloads,
            "indexed_clause_count": len(self._clause_index),
        }
