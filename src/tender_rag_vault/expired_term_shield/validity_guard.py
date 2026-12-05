"""M5 核心时间窗守卫引擎：多跳补遗替代链追踪与开标时点条款失效阻断。"""

from __future__ import annotations

from datetime import datetime
from typing import Mapping, Sequence

from tender_rag_vault.addendum_timeline_db.contracts import (
    TenderClauseRecord,
    VaultVersionToken,
)
from tender_rag_vault.core import parse_utc_iso

from .contracts import (
    REASON_CYCLE_DETECTED,
    REASON_COEXISTING_CONFLICT,
    REASON_EXPIRED_WINDOW,
    REASON_INVALID_TIMESTAMP,
    REASON_NOT_YET_EFFECTIVE,
    REASON_REVOKED,
    REASON_SUPERSEDED,
    REASON_VALID,
    CoexistenceConflictVerdict,
    ShieldedClauseVerdict,
    TemporalShieldReport,
)


def detect_coexistence_conflicts(
    clauses: Sequence[TenderClauseRecord],
    valid_verdicts: Mapping[str, ShieldedClauseVerdict],
    bid_opening_time: str,
) -> tuple[CoexistenceConflictVerdict, ...]:
    """在开标时点有效的条款中，按 (lot_code, boq_code, security_level) 分组找并行有效冲突。

    同标段同清单项且处于同一密级层级的两条及以上条款同时通过有效性审查，说明废止
    关系未闭合（同一治理条款谱系的新旧版本并行有效），检索排序与审计对账不得把该状态
    判作正常结果。跨密级条款（如通用条款与绝密控制价）受众不同，属合法分层并存，不计冲突。
    """
    groups: dict[tuple[str, str, str], list[str]] = {}
    for clause in clauses:
        verdict = valid_verdicts.get(clause.clause_id)
        if verdict is None or not verdict.is_valid:
            continue
        key = (clause.lot_code.upper(), clause.boq_code, clause.security_level.upper())
        groups.setdefault(key, []).append(clause.clause_id)

    conflicts: list[CoexistenceConflictVerdict] = []
    for (lot_code, boq_code, _security_level), clause_ids in sorted(groups.items()):
        unique_ids = tuple(sorted(set(clause_ids)))
        if len(unique_ids) >= 2:
            conflicts.append(
                CoexistenceConflictVerdict(
                    lot_code=lot_code,
                    boq_code=boq_code,
                    bid_opening_time=bid_opening_time,
                    coexisting_clause_ids=unique_ids,
                )
            )
    return tuple(conflicts)


def trace_supersession_chain(
    start_clause_id: str,
    clause_index: Mapping[str, TenderClauseRecord],
    bid_opening_dt: datetime,
    max_hops: int = 16,
) -> tuple[tuple[str, ...], str | None, bool]:
    """沿 superseded_by 链路追踪至在开标时点生效的最新替代条款，并检测环路。"""
    chain: list[str] = [start_clause_id]
    seen: set[str] = {start_clause_id}
    current = clause_index.get(start_clause_id)
    active_replacement: str | None = None

    hops = 0
    while current is not None and current.superseded_by:
        hops += 1
        if hops > max_hops:
            return tuple(chain), None, True
        nxt_id = current.superseded_by
        if nxt_id in seen:
            return tuple(chain + [nxt_id]), None, True
        seen.add(nxt_id)
        chain.append(nxt_id)
        nxt = clause_index.get(nxt_id)
        if nxt is None:
            break
        nxt_eff = parse_utc_iso(nxt.effective_from)
        nxt_until = parse_utc_iso(nxt.effective_until)
        if nxt_eff is not None and nxt_eff <= bid_opening_dt:
            if nxt.status.upper() == "ACTIVE" and (nxt_until is None or nxt_until > bid_opening_dt):
                active_replacement = nxt.clause_id
        current = nxt

    return tuple(chain), active_replacement, False


def evaluate_clause_at_bid_opening(
    clause: TenderClauseRecord,
    bid_opening_time: str,
    clause_index: Mapping[str, TenderClauseRecord],
    max_hops: int = 16,
    allow_future: bool = False,
) -> ShieldedClauseVerdict:
    """判定单条招标条款在开标时点是否合法有效，失效或未生效一律阻断。"""
    opening_dt = parse_utc_iso(bid_opening_time)
    eff_from_dt = parse_utc_iso(clause.effective_from)
    if opening_dt is None or eff_from_dt is None:
        return ShieldedClauseVerdict(
            clause_id=clause.clause_id,
            is_valid=False,
            reason=REASON_INVALID_TIMESTAMP,
            effective_from=clause.effective_from,
            effective_until=clause.effective_until,
        )

    eff_until_dt: datetime | None = None
    if clause.effective_until is not None:
        eff_until_dt = parse_utc_iso(clause.effective_until)
        if eff_until_dt is None:
            return ShieldedClauseVerdict(
                clause_id=clause.clause_id,
                is_valid=False,
                reason=REASON_INVALID_TIMESTAMP,
                effective_from=clause.effective_from,
                effective_until=clause.effective_until,
            )

    status = clause.status.upper()
    if status == "REVOKED":
        return ShieldedClauseVerdict(
            clause_id=clause.clause_id,
            is_valid=False,
            reason=REASON_REVOKED,
            effective_from=clause.effective_from,
            effective_until=clause.effective_until,
        )

    if eff_from_dt > opening_dt and not allow_future:
        return ShieldedClauseVerdict(
            clause_id=clause.clause_id,
            is_valid=False,
            reason=REASON_NOT_YET_EFFECTIVE,
            effective_from=clause.effective_from,
            effective_until=clause.effective_until,
        )

    chain, replacement_id, has_cycle = trace_supersession_chain(
        clause.clause_id,
        clause_index=clause_index,
        bid_opening_dt=opening_dt,
        max_hops=max_hops,
    )
    if has_cycle:
        return ShieldedClauseVerdict(
            clause_id=clause.clause_id,
            is_valid=False,
            reason=REASON_CYCLE_DETECTED,
            effective_from=clause.effective_from,
            effective_until=clause.effective_until,
            supersession_chain=chain,
        )

    if eff_until_dt is not None and eff_until_dt <= opening_dt:
        reason = REASON_SUPERSEDED if (clause.superseded_by or status == "SUPERSEDED") else REASON_EXPIRED_WINDOW
        return ShieldedClauseVerdict(
            clause_id=clause.clause_id,
            is_valid=False,
            reason=reason,
            effective_from=clause.effective_from,
            effective_until=clause.effective_until,
            replacement_clause_id=replacement_id or clause.superseded_by,
            supersession_chain=chain if len(chain) > 1 else (),
        )

    if status == "SUPERSEDED":
        # 若被替代但 effective_until 严格晚于开标时点且替代条款尚未生效，则开标时点旧条款仍生效
        if eff_until_dt is not None and eff_until_dt > opening_dt and replacement_id is None:
            return ShieldedClauseVerdict(
                clause_id=clause.clause_id,
                is_valid=True,
                reason=REASON_VALID,
                effective_from=clause.effective_from,
                effective_until=clause.effective_until,
            )
        return ShieldedClauseVerdict(
            clause_id=clause.clause_id,
            is_valid=False,
            reason=REASON_SUPERSEDED,
            effective_from=clause.effective_from,
            effective_until=clause.effective_until,
            replacement_clause_id=replacement_id or clause.superseded_by,
            supersession_chain=chain if len(chain) > 1 else (),
        )

    if replacement_id is not None and replacement_id != clause.clause_id:
        return ShieldedClauseVerdict(
            clause_id=clause.clause_id,
            is_valid=False,
            reason=REASON_SUPERSEDED,
            effective_from=clause.effective_from,
            effective_until=clause.effective_until,
            replacement_clause_id=replacement_id,
            supersession_chain=chain,
        )

    return ShieldedClauseVerdict(
        clause_id=clause.clause_id,
        is_valid=True,
        reason=REASON_VALID,
        effective_from=clause.effective_from,
        effective_until=clause.effective_until,
    )


def shield_candidate_clauses(
    candidates: Sequence[TenderClauseRecord],
    bid_opening_time: str,
    full_clause_index: Mapping[str, TenderClauseRecord],
    version_token: VaultVersionToken,
) -> TemporalShieldReport:
    """批量过滤候选条款，产出在开标时点合法有效的条款集及阻断明细。"""
    timeline_cfg = version_token.policy.get("timeline", {})
    max_hops = int(timeline_cfg.get("max_supersession_hops", 16))
    allow_future = bool(timeline_cfg.get("allow_future_addendum_citations", False))

    all_list: list[ShieldedClauseVerdict] = []
    for clause in candidates:
        verdict = evaluate_clause_at_bid_opening(
            clause=clause,
            bid_opening_time=bid_opening_time,
            clause_index=full_clause_index,
            max_hops=max_hops,
            allow_future=allow_future,
        )
        all_list.append(verdict)

    # 并存冲突检测：同标段同清单项并行有效的条款不得作为正常有效依据
    initial_verdicts = {v.clause_id: v for v in all_list}
    conflicts = detect_coexistence_conflicts(candidates, initial_verdicts, bid_opening_time)
    conflict_groups: dict[str, tuple[str, ...]] = {}
    for conflict in conflicts:
        group = conflict.coexisting_clause_ids
        for cid in group:
            conflict_groups[cid] = group

    valid_list: list[TenderClauseRecord] = []
    blocked_list: list[ShieldedClauseVerdict] = []
    final_verdicts: list[ShieldedClauseVerdict] = []
    for clause in candidates:
        verdict = initial_verdicts[clause.clause_id]
        if verdict.is_valid and clause.clause_id in conflict_groups:
            verdict = ShieldedClauseVerdict(
                clause_id=clause.clause_id,
                is_valid=False,
                reason=REASON_COEXISTING_CONFLICT,
                effective_from=verdict.effective_from,
                effective_until=verdict.effective_until,
                replacement_clause_id=verdict.replacement_clause_id,
                supersession_chain=verdict.supersession_chain,
                coexistence_group=conflict_groups[clause.clause_id],
            )
        final_verdicts.append(verdict)
        if verdict.is_valid:
            valid_list.append(clause)
        else:
            blocked_list.append(verdict)

    return TemporalShieldReport(
        bid_opening_time=bid_opening_time,
        addendum_edition=version_token.edition_no,
        policy_hash=version_token.policy_hash,
        valid_clauses=tuple(valid_list),
        blocked_verdicts=tuple(blocked_list),
        all_verdicts=tuple(final_verdicts),
        coexistence_conflicts=conflicts,
    )
