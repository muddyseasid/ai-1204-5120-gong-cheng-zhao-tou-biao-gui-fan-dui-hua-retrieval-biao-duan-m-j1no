"""M2 核心过滤引擎：标段隔离、底价密级分级与单条/拼批不变性门禁。"""

from __future__ import annotations

from typing import Mapping, Sequence

from tender_rag_vault.addendum_timeline_db.contracts import (
    AclGrantRecord,
    TenderClauseRecord,
    VaultVersionToken,
)

from .contracts import AclGateDecision, AclRejectionDetail, PrincipalAccessQuery

DEFAULT_SECURITY_RANKS: dict[str, int] = {
    "PUBLIC": 0,
    "BIDDER_ONLY": 1,
    "CONFIDENTIAL_FLOOR": 2,
    "SECRET_RESERVE": 3,
}


def resolve_clause_security_rank(
    level: str,
    level_table: Mapping[str, int],
    fail_closed: bool = True,
) -> int:
    key = (level or "").strip().upper()
    if key in level_table:
        return int(level_table[key])
    return 999 if fail_closed else 0


def resolve_principal_clearance_rank(
    level: str,
    level_table: Mapping[str, int],
    fail_closed: bool = True,
) -> int:
    key = (level or "").strip().upper()
    if key in level_table:
        return int(level_table[key])
    return -1 if fail_closed else 0


def check_clause_permission(
    grant: AclGrantRecord | None,
    clause: TenderClauseRecord,
    requested_lot_code: str | None,
    version_token: VaultVersionToken,
) -> tuple[bool, str | None]:
    """判定单条招标条款是否允许指定主体在当前标段上下文中检索可见。"""
    if grant is None:
        return False, "PRINCIPAL_NOT_GRANTED"

    sec_cfg = version_token.policy.get("security", {})
    level_table = sec_cfg.get("levels", DEFAULT_SECURITY_RANKS)
    fail_closed = bool(sec_cfg.get("fail_closed_on_unknown_level", True))
    strict_lot = bool(sec_cfg.get("strict_lot_isolation", True))

    allowed_lots = frozenset(lot.upper() for lot in grant.allowed_lots)
    if not allowed_lots:
        return False, "EMPTY_LOT_ALLOWLIST"

    target_lot = requested_lot_code.upper() if requested_lot_code else None
    clause_lot = clause.lot_code.upper()

    if target_lot is not None:
        if target_lot not in allowed_lots:
            return False, f"LOT_NOT_AUTHORIZED:{target_lot}"
        if strict_lot and clause_lot != target_lot:
            return False, f"CROSS_LOT_MISMATCH:{clause_lot}!={target_lot}"
    elif clause_lot not in allowed_lots:
        return False, f"LOT_NOT_AUTHORIZED:{clause_lot}"

    principal_rank = resolve_principal_clearance_rank(
        grant.max_security_level, level_table, fail_closed=fail_closed
    )
    clause_rank = resolve_clause_security_rank(
        clause.security_level, level_table, fail_closed=fail_closed
    )
    if clause_rank > principal_rank:
        return False, f"SECRET_LEVEL_EXCEEDED:{clause.security_level}>{grant.max_security_level}"

    return True, None


def evaluate_single_acl_gate(
    query: PrincipalAccessQuery,
    grant: AclGrantRecord | None,
    clauses: Sequence[TenderClauseRecord],
    version_token: VaultVersionToken,
) -> AclGateDecision:
    """检索前执行标段与密级 ACL 门禁过滤，输出只读授权候选集。"""
    requested_lot = query.normalized_lot()
    ordered_clauses = tuple(sorted(clauses, key=lambda c: c.clause_id))

    if grant is None:
        rejected = tuple(
            AclRejectionDetail(
                clause_id=c.clause_id,
                lot_code=c.lot_code,
                security_level=c.security_level,
                reason="PRINCIPAL_NOT_GRANTED",
            )
            for c in ordered_clauses
        )
        return AclGateDecision(
            request_id=query.request_id,
            principal_id=query.principal_id,
            requested_lot_code=requested_lot,
            acl_edition_no=version_token.acl_edition_no,
            policy_hash=version_token.policy_hash,
            authorized_clause_ids=(),
            authorized_clauses=(),
            rejected_details=rejected,
            denied_entirely=True,
            denial_reason="PRINCIPAL_NOT_GRANTED",
        )

    allowed_lots = frozenset(lot.upper() for lot in grant.allowed_lots)
    if not allowed_lots:
        rejected = tuple(
            AclRejectionDetail(
                clause_id=c.clause_id,
                lot_code=c.lot_code,
                security_level=c.security_level,
                reason="EMPTY_LOT_ALLOWLIST",
            )
            for c in ordered_clauses
        )
        return AclGateDecision(
            request_id=query.request_id,
            principal_id=query.principal_id,
            requested_lot_code=requested_lot,
            acl_edition_no=version_token.acl_edition_no,
            policy_hash=version_token.policy_hash,
            authorized_clause_ids=(),
            authorized_clauses=(),
            rejected_details=rejected,
            denied_entirely=True,
            denial_reason="EMPTY_LOT_ALLOWLIST",
        )

    if requested_lot is not None and requested_lot not in allowed_lots:
        rejected = tuple(
            AclRejectionDetail(
                clause_id=c.clause_id,
                lot_code=c.lot_code,
                security_level=c.security_level,
                reason=f"LOT_NOT_AUTHORIZED:{requested_lot}",
            )
            for c in ordered_clauses
        )
        return AclGateDecision(
            request_id=query.request_id,
            principal_id=query.principal_id,
            requested_lot_code=requested_lot,
            acl_edition_no=version_token.acl_edition_no,
            policy_hash=version_token.policy_hash,
            authorized_clause_ids=(),
            authorized_clauses=(),
            rejected_details=rejected,
            denied_entirely=True,
            denial_reason=f"LOT_NOT_AUTHORIZED:{requested_lot}",
        )

    authorized: list[TenderClauseRecord] = []
    rejected_list: list[AclRejectionDetail] = []
    for clause in ordered_clauses:
        ok, reason = check_clause_permission(grant, clause, requested_lot, version_token)
        if ok:
            authorized.append(clause)
        else:
            rejected_list.append(
                AclRejectionDetail(
                    clause_id=clause.clause_id,
                    lot_code=clause.lot_code,
                    security_level=clause.security_level,
                    reason=reason or "DENIED",
                )
            )

    denied_entirely = len(authorized) == 0
    denial_reason = "NO_AUTHORIZED_CLAUSE" if denied_entirely else None
    return AclGateDecision(
        request_id=query.request_id,
        principal_id=query.principal_id,
        requested_lot_code=requested_lot,
        acl_edition_no=version_token.acl_edition_no,
        policy_hash=version_token.policy_hash,
        authorized_clause_ids=tuple(c.clause_id for c in authorized),
        authorized_clauses=tuple(authorized),
        rejected_details=tuple(rejected_list),
        denied_entirely=denied_entirely,
        denial_reason=denial_reason,
    )


def evaluate_batch_acl_isolated(
    queries: Sequence[PrincipalAccessQuery],
    grants_by_principal: Mapping[str, AclGrantRecord],
    clauses: Sequence[TenderClauseRecord],
    version_token: VaultVersionToken,
) -> list[AclGateDecision]:
    """拼批执行前置 ACL 门禁：每条请求完全独立求值，绝不跨主体共享可变候选池。"""
    frozen_clauses = tuple(clauses)
    results: list[AclGateDecision] = []
    for query in queries:
        grant = grants_by_principal.get(query.principal_id)
        decision = evaluate_single_acl_gate(
            query=query,
            grant=grant,
            clauses=frozen_clauses,
            version_token=version_token,
        )
        results.append(decision)
    return results
