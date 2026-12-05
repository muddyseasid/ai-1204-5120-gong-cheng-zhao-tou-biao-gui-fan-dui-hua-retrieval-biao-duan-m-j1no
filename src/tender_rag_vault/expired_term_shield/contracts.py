"""M5 开标时点条款有效性审查与过期屏蔽数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tender_rag_vault.addendum_timeline_db.contracts import TenderClauseRecord

REASON_VALID = "VALID_AT_BID_OPENING"
REASON_REVOKED = "REVOKED_CLAUSE"
REASON_SUPERSEDED = "SUPERSEDED_BY_ADDENDUM"
REASON_NOT_YET_EFFECTIVE = "NOT_YET_EFFECTIVE"
REASON_EXPIRED_WINDOW = "EXPIRED_WINDOW"
REASON_INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
REASON_CYCLE_DETECTED = "SUPERSESSION_CYCLE_DETECTED"
REASON_COEXISTING_CONFLICT = "COEXISTING_WINDOW_CONFLICT"


@dataclass(frozen=True)
class CoexistenceConflictVerdict:
    """开标时点同标段同清单项存在两条及以上并行有效条款的冲突对账明细。"""

    lot_code: str
    boq_code: str
    bid_opening_time: str
    coexisting_clause_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_code": self.lot_code,
            "boq_code": self.boq_code,
            "bid_opening_time": self.bid_opening_time,
            "coexisting_clause_ids": list(self.coexisting_clause_ids),
        }


@dataclass(frozen=True)
class ShieldedClauseVerdict:
    """单条招标条款在指定开标时点的生效/屏蔽判定结果。"""

    clause_id: str
    is_valid: bool
    reason: str
    effective_from: str
    effective_until: str | None
    replacement_clause_id: str | None = None
    supersession_chain: tuple[str, ...] = ()
    coexistence_group: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "is_valid": self.is_valid,
            "reason": self.reason,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "replacement_clause_id": self.replacement_clause_id,
            "supersession_chain": list(self.supersession_chain),
            "coexistence_group": list(self.coexistence_group),
        }


@dataclass(frozen=True)
class TemporalShieldReport:
    """按开标时点过滤后的有效条款集合与被阻断的失效依据明细。"""

    bid_opening_time: str
    addendum_edition: int
    policy_hash: str
    valid_clauses: tuple[TenderClauseRecord, ...]
    blocked_verdicts: tuple[ShieldedClauseVerdict, ...]
    all_verdicts: tuple[ShieldedClauseVerdict, ...]
    coexistence_conflicts: tuple[CoexistenceConflictVerdict, ...] = ()

    def valid_clause_ids(self) -> tuple[str, ...]:
        return tuple(c.clause_id for c in self.valid_clauses)

    def conflict_clause_ids(self) -> tuple[str, ...]:
        grouped = sorted({cid for grp in self.coexistence_conflicts for cid in grp.coexisting_clause_ids})
        return tuple(grouped)

    def has_coexistence_conflict(self) -> bool:
        return bool(self.coexistence_conflicts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bid_opening_time": self.bid_opening_time,
            "addendum_edition": self.addendum_edition,
            "policy_hash": self.policy_hash,
            "valid_count": len(self.valid_clauses),
            "valid_clause_ids": list(self.valid_clause_ids()),
            "blocked_count": len(self.blocked_verdicts),
            "blocked_verdicts": [v.to_dict() for v in self.blocked_verdicts],
            "has_coexistence_conflict": self.has_coexistence_conflict(),
            "coexistence_conflict_clause_ids": list(self.conflict_clause_ids()),
            "coexistence_conflicts": [c.to_dict() for c in self.coexistence_conflicts],
        }
