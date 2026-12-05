"""M3 招投标补遗版本链、ACL 授权记录与跨模块版本令牌契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence


class RevisionConflictError(RuntimeError):
    """乐观锁版本号不匹配，拒绝陈旧写请求覆盖最新补遗链。"""

    def __init__(self, expected_edition: int, actual_edition: int, detail: str = "") -> None:
        self.expected_edition = expected_edition
        self.actual_edition = actual_edition
        msg = f"乐观锁版本冲突: expected={expected_edition}, actual={actual_edition}"
        if detail:
            msg = f"{msg} ({detail})"
        super().__init__(msg)


class TimelineWindowConflictError(ValueError):
    """补遗生效时间窗倒挂、超开标截止时点或替代链成环异常。"""


class OverlapWindowConflictError(ValueError):
    """同标段同清单项条款在开标时点并行有效（生效时间窗重叠），整批补遗被退回。"""

    def __init__(
        self,
        conflicts: Sequence["CoexistenceConflict"],
        detail: str = "",
        resolution_hint: str = "",
    ) -> None:
        self.conflicts: tuple[CoexistenceConflict, ...] = tuple(conflicts)
        self.resolution_hint = resolution_hint
        ids = sorted({c.boq_code for c in self.conflicts})
        msg = f"同标段同清单项生效时间窗重叠（{len(self.conflicts)} 组，清单项: {', '.join(ids)}）"
        if detail:
            msg = f"{msg}: {detail}"
        if resolution_hint:
            msg = f"{msg}；裁决方式: {resolution_hint}"
        super().__init__(msg)


class SupersessionTraceabilityError(ValueError):
    """新条款无法沿替代链追溯到原条款（一废多补遗未补齐来源/废止关系）。"""


@dataclass(frozen=True)
class TenderClauseRecord:
    """持久化存储的招标规范条款记录。"""

    clause_id: str
    lot_code: str
    security_level: str
    boq_code: str
    chapter_ref: str
    revision_no: int
    effective_from: str
    effective_until: str | None
    superseded_by: str | None
    status: str
    raw_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "lot_code": self.lot_code,
            "security_level": self.security_level,
            "boq_code": self.boq_code,
            "chapter_ref": self.chapter_ref,
            "revision_no": self.revision_no,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "superseded_by": self.superseded_by,
            "status": self.status,
            "raw_text": self.raw_text,
        }


@dataclass(frozen=True)
class CoexistenceConflict:
    """同标段同清单项下，开标时点并行有效的并存条款冲突明细。"""

    lot_code: str
    boq_code: str
    incumbent_clause_id: str
    incumbent_effective_from: str
    incumbent_effective_until: str | None
    incoming_clause_id: str
    incoming_effective_from: str
    incoming_effective_until: str | None
    overlap_from: str
    overlap_until: str
    at_bid_opening_deadline: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_code": self.lot_code,
            "boq_code": self.boq_code,
            "incumbent_clause_id": self.incumbent_clause_id,
            "incumbent_effective_from": self.incumbent_effective_from,
            "incumbent_effective_until": self.incumbent_effective_until,
            "incoming_clause_id": self.incoming_clause_id,
            "incoming_effective_from": self.incoming_effective_from,
            "incoming_effective_until": self.incoming_effective_until,
            "overlap_window": [self.overlap_from, self.overlap_until],
            "at_bid_opening_deadline": self.at_bid_opening_deadline,
        }


@dataclass(frozen=True)
class AclGrantRecord:
    """主体标段权限与最高可读密级授权记录。"""

    grant_id: str
    principal_id: str
    role_name: str
    allowed_lots: tuple[str, ...]
    max_security_level: str
    acl_edition_no: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "principal_id": self.principal_id,
            "role_name": self.role_name,
            "allowed_lots": list(self.allowed_lots),
            "max_security_level": self.max_security_level,
            "acl_edition_no": self.acl_edition_no,
        }


@dataclass(frozen=True)
class VaultVersionToken:
    """跨模块传播的 WAL 版本快照与配置哈希令牌。"""

    edition_no: int
    acl_edition_no: int
    policy_hash: str
    policy: dict[str, Any] = field(default_factory=dict)
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_no": self.edition_no,
            "acl_edition_no": self.acl_edition_no,
            "policy_hash": self.policy_hash,
            "updated_at": self.updated_at,
        }


#: 发版入口对时间窗重叠的裁决方式：整批退回补齐废止关系（默认，fail-closed）
OVERLAP_MODE_REJECT_BATCH = "REJECT_BATCH"
#: 发版入口裁决为把被覆盖条款并入本补遗一并废止
OVERLAP_MODE_MERGE_REVOKE = "MERGE_REVOKE_COVERED"
OVERLAP_RESOLUTION_MODES: frozenset[str] = frozenset(
    {OVERLAP_MODE_REJECT_BATCH, OVERLAP_MODE_MERGE_REVOKE}
)


@dataclass(frozen=True)
class AddendumPublishRequest:
    """发布招标补遗文件并推进版本链的事务请求。

    supersession_map 显式声明每条被废止旧条款由哪条新条款承接（新条款 -> 被替代旧条款
    的来源映射），用于一废多补遗场景下让每条新条款都可沿替代链追溯到原条款；缺省时
    仅允许单新条款，由其承接全部旧条款（保持历史单条补遗语义）。
    """

    addendum_id: str
    project_code: str
    lot_code: str
    expected_edition_no: int
    effective_from: str
    bid_opening_deadline: str
    supersedes_clause_ids: tuple[str, ...]
    replacement_clauses: tuple[TenderClauseRecord, ...]
    notes: str = ""
    allow_post_deadline_extension: bool = False
    supersession_map: Mapping[str, str] = field(default_factory=dict)
    overlap_resolution_mode: str = OVERLAP_MODE_REJECT_BATCH


@dataclass(frozen=True)
class AddendumCommitReceipt:
    """补遗提交成功回执，包含新版本号与传播给下游的配置哈希。"""

    addendum_id: str
    previous_edition_no: int
    new_edition_no: int
    policy_hash: str
    superseded_ids: tuple[str, ...]
    inserted_ids: tuple[str, ...]
    committed_at: str
    origin_map: Mapping[str, str] = field(default_factory=dict)
    merged_revoked_ids: tuple[str, ...] = ()
    overlap_resolution_mode: str = OVERLAP_MODE_REJECT_BATCH

    def to_dict(self) -> dict[str, Any]:
        return {
            "addendum_id": self.addendum_id,
            "previous_edition_no": self.previous_edition_no,
            "new_edition_no": self.new_edition_no,
            "policy_hash": self.policy_hash,
            "superseded_ids": list(self.superseded_ids),
            "inserted_ids": list(self.inserted_ids),
            "committed_at": self.committed_at,
            "origin_map": dict(self.origin_map),
            "merged_revoked_ids": list(self.merged_revoked_ids),
            "overlap_resolution_mode": self.overlap_resolution_mode,
        }
