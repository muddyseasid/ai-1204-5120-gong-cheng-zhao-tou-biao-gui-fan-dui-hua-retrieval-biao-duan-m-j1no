"""M2 标段与底价密级 ACL 前置过滤契约定义。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tender_rag_vault.addendum_timeline_db.contracts import TenderClauseRecord


@dataclass(frozen=True)
class PrincipalAccessQuery:
    """单次检索前 ACL 门禁判定请求。"""

    request_id: str
    principal_id: str
    requested_lot_code: str | None = None

    def normalized_lot(self) -> str | None:
        if not self.requested_lot_code:
            return None
        cleaned = self.requested_lot_code.strip().upper()
        return cleaned or None


@dataclass(frozen=True)
class AclRejectionDetail:
    """单条条款被前置 ACL 门禁拦截的原因记录。"""

    clause_id: str
    lot_code: str
    security_level: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "lot_code": self.lot_code,
            "security_level": self.security_level,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AclGateDecision:
    """检索前 ACL 过滤输出：仅包含合法授权条款集合及拦截明细。"""

    request_id: str
    principal_id: str
    requested_lot_code: str | None
    acl_edition_no: int
    policy_hash: str
    authorized_clause_ids: tuple[str, ...]
    authorized_clauses: tuple[TenderClauseRecord, ...]
    rejected_details: tuple[AclRejectionDetail, ...]
    denied_entirely: bool
    denial_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "principal_id": self.principal_id,
            "requested_lot_code": self.requested_lot_code,
            "acl_edition_no": self.acl_edition_no,
            "policy_hash": self.policy_hash,
            "authorized_count": len(self.authorized_clause_ids),
            "authorized_clause_ids": list(self.authorized_clause_ids),
            "rejected_count": len(self.rejected_details),
            "rejected_details": [item.to_dict() for item in self.rejected_details],
            "denied_entirely": self.denied_entirely,
            "denial_reason": self.denial_reason,
        }
