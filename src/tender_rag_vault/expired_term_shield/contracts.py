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

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "is_valid": self.is_valid,
            "reason": self.reason,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "replacement_clause_id": self.replacement_clause_id,
            "supersession_chain": list(self.supersession_chain),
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

    def valid_clause_ids(self) -> tuple[str, ...]:
        return tuple(c.clause_id for c in self.valid_clauses)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bid_opening_time": self.bid_opening_time,
            "addendum_edition": self.addendum_edition,
            "policy_hash": self.policy_hash,
            "valid_count": len(self.valid_clauses),
            "valid_clause_ids": list(self.valid_clause_ids()),
            "blocked_count": len(self.blocked_verdicts),
            "blocked_verdicts": [v.to_dict() for v in self.blocked_verdicts],
        }
