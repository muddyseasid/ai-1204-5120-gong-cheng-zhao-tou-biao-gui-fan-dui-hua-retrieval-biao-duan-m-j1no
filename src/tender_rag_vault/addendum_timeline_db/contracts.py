"""M3 招投标补遗版本链、ACL 授权记录与跨模块版本令牌契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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


@dataclass(frozen=True)
class AddendumPublishRequest:
    """发布招标补遗文件并推进版本链的事务请求。"""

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

    def to_dict(self) -> dict[str, Any]:
        return {
            "addendum_id": self.addendum_id,
            "previous_edition_no": self.previous_edition_no,
            "new_edition_no": self.new_edition_no,
            "policy_hash": self.policy_hash,
            "superseded_ids": list(self.superseded_ids),
            "inserted_ids": list(self.inserted_ids),
            "committed_at": self.committed_at,
        }
