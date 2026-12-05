"""M6 可溯源答疑依据单与逐句引用偏移契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

VERDICT_GROUNDED = "GROUNDED"
VERDICT_REFUSED_ACL = "REFUSED_ACL_DENIED"
VERDICT_REFUSED_NO_VALID = "REFUSED_NO_VALID_CLAUSE"
VERDICT_REFUSED_COEXISTENCE = "REFUSED_COEXISTING_CLAUSE_CONFLICT"


@dataclass(frozen=True)
class GroundedCitation:
    """绑定原文字符级偏移区间并经过还原校验的单条规范引文。"""

    clause_id: str
    lot_code: str
    security_level: str
    boq_code: str
    chapter_ref: str
    revision_no: int
    orig_start: int
    orig_end: int
    raw_excerpt: str
    normalized_excerpt: str
    rrf_score: float
    offset_verified: bool

    def citation_tag(self) -> str:
        return f"[{self.clause_id}@{self.orig_start}:{self.orig_end}]"

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "lot_code": self.lot_code,
            "security_level": self.security_level,
            "boq_code": self.boq_code,
            "chapter_ref": self.chapter_ref,
            "revision_no": self.revision_no,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "raw_excerpt": self.raw_excerpt,
            "normalized_excerpt": self.normalized_excerpt,
            "rrf_score": round(self.rrf_score, 6),
            "offset_verified": self.offset_verified,
            "citation_tag": self.citation_tag(),
        }


@dataclass(frozen=True)
class AnswerStatement:
    """答疑依据单中的单句结论及其唯一绑定依据。"""

    statement_index: int
    text: str
    citation: GroundedCitation

    def to_dict(self) -> dict[str, Any]:
        return {
            "statement_index": self.statement_index,
            "text": self.text,
            "citation_tag": self.citation.citation_tag(),
            "clause_id": self.citation.clause_id,
        }


@dataclass(frozen=True)
class TenderAnswerSheet:
    """按开标时点屏蔽失效条款并绑定标段权限的招投标答疑依据单。"""

    sheet_id: str
    session_id: str
    principal_id: str
    lot_code: str
    bid_opening_time: str
    addendum_edition: int
    acl_edition: int
    policy_hash: str
    raw_query: str
    resolved_query: str
    verdict: str
    refusal_reason: str | None
    summary_answer: str
    statements: tuple[AnswerStatement, ...]
    citations: tuple[GroundedCitation, ...]
    shielded_expired_clause_ids: tuple[str, ...]
    acl_rejected_count: int
    dropped_unverified_spans: int = 0

    def cited_clause_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(c.clause_id for c in self.citations))

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet_id": self.sheet_id,
            "session_id": self.session_id,
            "principal_id": self.principal_id,
            "lot_code": self.lot_code,
            "bid_opening_time": self.bid_opening_time,
            "addendum_edition": self.addendum_edition,
            "acl_edition": self.acl_edition,
            "policy_hash": self.policy_hash,
            "raw_query": self.raw_query,
            "resolved_query": self.resolved_query,
            "verdict": self.verdict,
            "refusal_reason": self.refusal_reason,
            "summary_answer": self.summary_answer,
            "statements": [s.to_dict() for s in self.statements],
            "citations": [c.to_dict() for c in self.citations],
            "cited_clause_ids": list(self.cited_clause_ids()),
            "shielded_expired_clause_ids": list(self.shielded_expired_clause_ids),
            "acl_rejected_count": self.acl_rejected_count,
            "dropped_unverified_spans": self.dropped_unverified_spans,
        }
