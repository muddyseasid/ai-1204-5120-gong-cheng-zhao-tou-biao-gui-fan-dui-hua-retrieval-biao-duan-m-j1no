"""M3 对外门面服务：招标补遗生效链管理、乐观锁提交与跨模块版本令牌读取。"""

from __future__ import annotations

from typing import Any, Sequence

from tender_rag_vault.core import TenderWalDatabase

from .contracts import (
    AclGrantRecord,
    AddendumCommitReceipt,
    AddendumPublishRequest,
    TenderClauseRecord,
    VaultVersionToken,
)
from .revision_ledger import AddendumRevisionLedger


class AddendumTimelineService:
    """面向下游模块与接口层的补遗版本链及 ACL 账本门面服务。"""

    def __init__(self, db: TenderWalDatabase) -> None:
        self._db = db
        self._ledger = AddendumRevisionLedger(db)

    def current_version_token(self) -> VaultVersionToken:
        return self._ledger.read_version_token()

    def seed_corpus(self, corpus_payload: dict[str, Any]) -> VaultVersionToken:
        """从结构化语料字典初始化条款与主体标段 ACL 授权记录。"""
        clause_items = [
            TenderClauseRecord(
                clause_id=str(item["clause_id"]),
                lot_code=str(item["lot_code"]).upper(),
                security_level=str(item["security_level"]).upper(),
                boq_code=str(item.get("boq_code", "")),
                chapter_ref=str(item.get("chapter_ref", "")),
                revision_no=int(item.get("revision_no", 1)),
                effective_from=str(item["effective_from"]),
                effective_until=item.get("effective_until"),
                superseded_by=item.get("superseded_by"),
                status=str(item.get("status", "ACTIVE")).upper(),
                raw_text=str(item["raw_text"]),
            )
            for item in corpus_payload.get("clauses", [])
        ]
        token = self._ledger.upsert_clauses(clause_items)
        for grant_raw in corpus_payload.get("acl_grants", []):
            grant = AclGrantRecord(
                grant_id=str(grant_raw["grant_id"]),
                principal_id=str(grant_raw["principal_id"]),
                role_name=str(grant_raw.get("role_name", "")),
                allowed_lots=tuple(str(x).upper() for x in grant_raw.get("allowed_lots", [])),
                max_security_level=str(grant_raw["max_security_level"]).upper(),
            )
            token = self._ledger.upsert_acl_grant(grant)
        return token

    def upsert_clauses(self, clauses: Sequence[TenderClauseRecord]) -> VaultVersionToken:
        return self._ledger.upsert_clauses(clauses)

    def upsert_acl_grant(
        self,
        grant: AclGrantRecord,
        expected_acl_edition: int | None = None,
    ) -> VaultVersionToken:
        return self._ledger.upsert_acl_grant(grant, expected_acl_edition=expected_acl_edition)

    def publish_addendum(self, request: AddendumPublishRequest) -> AddendumCommitReceipt:
        return self._ledger.publish_addendum(request)

    def update_policy(self, policy_patch: dict[str, Any]) -> VaultVersionToken:
        return self._ledger.update_policy(policy_patch)

    def list_clauses(self, lot_code: str | None = None) -> list[TenderClauseRecord]:
        return self._ledger.list_clauses(lot_code=lot_code)

    def get_clause(self, clause_id: str) -> TenderClauseRecord | None:
        return self._ledger.get_clause(clause_id)

    def list_acl_grants(self) -> list[AclGrantRecord]:
        return self._ledger.list_acl_grants()

    def get_acl_grant(self, principal_id: str) -> AclGrantRecord | None:
        return self._ledger.get_acl_grant(principal_id)

    def list_addenda(self) -> list[dict[str, Any]]:
        return self._ledger.list_addenda()
