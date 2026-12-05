"""M2 对外门面服务：绑定 M3 版本快照的前置标段密级 ACL 门禁与单条/拼批隔离校验。"""

from __future__ import annotations

from typing import Sequence

from tender_rag_vault.addendum_timeline_db.contracts import (
    AclGrantRecord,
    TenderClauseRecord,
    VaultVersionToken,
)
from tender_rag_vault.addendum_timeline_db.service import AddendumTimelineService

from .acl_filter import (
    check_clause_permission,
    evaluate_batch_acl_isolated,
    evaluate_single_acl_gate,
)
from .contracts import AclGateDecision, PrincipalAccessQuery


class LotSecretAclGateService:
    """受 M3 版本令牌驱动的检索前标段与底价密级 ACL 过滤服务。"""

    def __init__(self, timeline_service: AddendumTimelineService) -> None:
        self._timeline = timeline_service
        self._cached_hash: str | None = None
        self._cached_clauses: tuple[TenderClauseRecord, ...] = ()
        self._cached_grants: dict[str, AclGrantRecord] = {}
        self._snapshot_reloads: int = 0

    def _sync_snapshot(self, version_token: VaultVersionToken | None = None) -> tuple[
        VaultVersionToken,
        tuple[TenderClauseRecord, ...],
        dict[str, AclGrantRecord],
    ]:
        token = version_token or self._timeline.current_version_token()
        if self._cached_hash != token.policy_hash:
            self._cached_clauses = tuple(self._timeline.list_clauses())
            self._cached_grants = {
                g.principal_id: g for g in self._timeline.list_acl_grants()
            }
            self._cached_hash = token.policy_hash
            self._snapshot_reloads += 1
        return token, self._cached_clauses, self._cached_grants

    def filter_for_principal(
        self,
        principal_id: str,
        requested_lot_code: str | None = None,
        request_id: str = "single",
        version_token: VaultVersionToken | None = None,
    ) -> AclGateDecision:
        token, clauses, grants = self._sync_snapshot(version_token)
        query = PrincipalAccessQuery(
            request_id=request_id,
            principal_id=principal_id,
            requested_lot_code=requested_lot_code,
        )
        return evaluate_single_acl_gate(
            query=query,
            grant=grants.get(principal_id),
            clauses=clauses,
            version_token=token,
        )

    def filter_batch(
        self,
        queries: Sequence[PrincipalAccessQuery],
        version_token: VaultVersionToken | None = None,
    ) -> list[AclGateDecision]:
        token, clauses, grants = self._sync_snapshot(version_token)
        return evaluate_batch_acl_isolated(
            queries=queries,
            grants_by_principal=grants,
            clauses=clauses,
            version_token=token,
        )

    def is_clause_permitted(
        self,
        principal_id: str,
        clause_id: str,
        requested_lot_code: str | None = None,
        version_token: VaultVersionToken | None = None,
    ) -> tuple[bool, str | None]:
        token, clauses, grants = self._sync_snapshot(version_token)
        clause = next((c for c in clauses if c.clause_id == clause_id), None)
        if clause is None:
            return False, "CLAUSE_NOT_FOUND"
        return check_clause_permission(
            grant=grants.get(principal_id),
            clause=clause,
            requested_lot_code=requested_lot_code,
            version_token=token,
        )

    def snapshot_stats(self) -> dict[str, int | str | None]:
        return {
            "cached_policy_hash": self._cached_hash,
            "snapshot_reloads": self._snapshot_reloads,
            "cached_clause_count": len(self._cached_clauses),
            "cached_grant_count": len(self._cached_grants),
        }
