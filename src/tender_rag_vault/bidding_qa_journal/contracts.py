"""M7 招投标问答审计台账、零越权零失效核验与原子导出契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ComplianceCheckResult:
    """答疑依据单的独立合规核验结果（零越权、零失效、零偏移失真、零并存冲突）。"""

    passed: bool
    checked_citations: int
    leaked_clause_ids: tuple[str, ...]
    expired_clause_ids: tuple[str, ...]
    offset_mismatch_ids: tuple[str, ...]
    coexistence_conflict_ids: tuple[str, ...] = ()

    @property
    def leaked_count(self) -> int:
        return len(self.leaked_clause_ids)

    @property
    def expired_count(self) -> int:
        return len(self.expired_clause_ids)

    @property
    def offset_mismatch_count(self) -> int:
        return len(self.offset_mismatch_ids)

    @property
    def coexistence_conflict_count(self) -> int:
        return len(self.coexistence_conflict_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checked_citations": self.checked_citations,
            "leaked_count": self.leaked_count,
            "expired_count": self.expired_count,
            "offset_mismatch_count": self.offset_mismatch_count,
            "coexistence_conflict_count": self.coexistence_conflict_count,
            "leaked_clause_ids": list(self.leaked_clause_ids),
            "expired_clause_ids": list(self.expired_clause_ids),
            "offset_mismatch_ids": list(self.offset_mismatch_ids),
            "coexistence_conflict_ids": list(self.coexistence_conflict_ids),
        }


@dataclass(frozen=True)
class AuditRecordEntry:
    """持久化至 SQLite WAL 的单条评标问答审计台账记录。"""

    audit_id: str
    session_id: str
    principal_id: str
    lot_code: str
    bid_opening_time: str
    addendum_edition: int
    acl_edition: int
    policy_hash: str
    query_text: str
    resolved_query: str
    verdict: str
    cited_clause_ids: tuple[str, ...]
    leaked_count: int
    expired_count: int
    offset_mismatch_count: int
    created_at: str
    payload: dict[str, Any]
    coexistence_conflict_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "session_id": self.session_id,
            "principal_id": self.principal_id,
            "lot_code": self.lot_code,
            "bid_opening_time": self.bid_opening_time,
            "addendum_edition": self.addendum_edition,
            "acl_edition": self.acl_edition,
            "policy_hash": self.policy_hash,
            "query_text": self.query_text,
            "resolved_query": self.resolved_query,
            "verdict": self.verdict,
            "cited_clause_ids": list(self.cited_clause_ids),
            "leaked_count": self.leaked_count,
            "expired_count": self.expired_count,
            "offset_mismatch_count": self.offset_mismatch_count,
            "coexistence_conflict_count": self.coexistence_conflict_count,
            "created_at": self.created_at,
            "payload": self.payload,
        }


@dataclass(frozen=True)
class JournalExportReceipt:
    """原子 JSON 审计台账导出回执。"""

    export_path: str
    record_count: int
    zero_leak_verified: bool
    zero_expired_verified: bool
    exported_at: str
    sha256_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "record_count": self.record_count,
            "zero_leak_verified": self.zero_leak_verified,
            "zero_expired_verified": self.zero_expired_verified,
            "exported_at": self.exported_at,
            "sha256_checksum": self.sha256_checksum,
        }
