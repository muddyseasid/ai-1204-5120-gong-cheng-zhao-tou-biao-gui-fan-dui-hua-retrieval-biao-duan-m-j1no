"""M6 核心合成引擎：逐句证据摘录偏移核验、依据单组装与无依据显式拒答。"""

from __future__ import annotations

import hashlib
from typing import Mapping, Sequence

from tender_rag_vault.addendum_timeline_db.contracts import (
    TenderClauseRecord,
    VaultVersionToken,
)
from tender_rag_vault.bid_dialog_normalizer.contracts import ClauseSegment, ResolvedBidQuery
from tender_rag_vault.bid_dialog_normalizer.service import BidDialogNormalizerService
from tender_rag_vault.clause_dual_retriever.contracts import DualRetrievalHit, RetrievalOutcome
from tender_rag_vault.expired_term_shield.contracts import TemporalShieldReport
from tender_rag_vault.lot_secret_acl_gate.contracts import AclGateDecision

from .contracts import (
    VERDICT_GROUNDED,
    VERDICT_REFUSED_ACL,
    VERDICT_REFUSED_COEXISTENCE,
    VERDICT_REFUSED_NO_VALID,
    AnswerStatement,
    GroundedCitation,
    TenderAnswerSheet,
)


def _generate_sheet_id(
    session_id: str,
    principal_id: str,
    policy_hash: str,
    resolved_query: str,
) -> str:
    payload = f"{session_id}|{principal_id}|{policy_hash}|{resolved_query}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12].upper()
    return f"SHEET-{digest}"


def _score_segment_overlap(
    segment: ClauseSegment,
    query_tokens: Sequence[str],
    normalizer: BidDialogNormalizerService,
) -> int:
    if not query_tokens:
        return 0
    seg_tokens = set(normalizer.tokenize(segment.normalized_text))
    return sum(1 for tok in query_tokens if tok in seg_tokens)


def select_verified_citation(
    hit: DualRetrievalHit,
    resolved_query: ResolvedBidQuery,
    normalizer: BidDialogNormalizerService,
    min_excerpt_chars: int = 8,
    require_exact_offset: bool = True,
) -> tuple[GroundedCitation | None, int]:
    """从有效条款中挑选最相关句段并做原文偏移还原校验，返回 (引文, 丢弃计数)。"""
    clause = hit.clause
    segments = normalizer.segment_clause(clause.raw_text)
    if not segments:
        return None, 1

    ranked_segments = sorted(
        segments,
        key=lambda seg: (
            -_score_segment_overlap(seg, resolved_query.query_tokens, normalizer),
            -len(seg.normalized_text),
            seg.segment_index,
        ),
    )

    dropped = 0
    for seg in ranked_segments:
        if len(seg.normalized_text) < min_excerpt_chars and len(ranked_segments) > 1:
            continue
        is_exact = normalizer.verify_raw_span(
            raw_text=clause.raw_text,
            orig_start=seg.orig_start,
            orig_end=seg.orig_end,
            expected_raw_excerpt=seg.raw_excerpt,
        )
        if require_exact_offset and not is_exact:
            dropped += 1
            continue
        return (
            GroundedCitation(
                clause_id=clause.clause_id,
                lot_code=clause.lot_code,
                security_level=clause.security_level,
                boq_code=clause.boq_code,
                chapter_ref=clause.chapter_ref,
                revision_no=clause.revision_no,
                orig_start=seg.orig_start,
                orig_end=seg.orig_end,
                raw_excerpt=seg.raw_excerpt,
                normalized_excerpt=seg.normalized_text,
                rrf_score=hit.rrf_score,
                offset_verified=is_exact,
            ),
            dropped,
        )

    return None, max(1, dropped)


def build_answer_sheet(
    session_id: str,
    principal_id: str,
    lot_code: str,
    bid_opening_time: str,
    resolved_query: ResolvedBidQuery,
    acl_decision: AclGateDecision,
    retrieval_outcome: RetrievalOutcome,
    shield_report: TemporalShieldReport,
    version_token: VaultVersionToken,
    normalizer: BidDialogNormalizerService,
) -> TenderAnswerSheet:
    """合成招投标答疑依据单；若无权限或无开标时点有效条款，必须显式拒答。"""
    sheet_id = _generate_sheet_id(
        session_id=session_id,
        principal_id=principal_id,
        policy_hash=version_token.policy_hash,
        resolved_query=resolved_query.resolved_query or resolved_query.raw_query,
    )
    shielded_ids = tuple(v.clause_id for v in shield_report.blocked_verdicts)
    acl_rejected_count = len(acl_decision.rejected_details)

    if acl_decision.denied_entirely:
        reason = acl_decision.denial_reason or "ACL_ACCESS_DENIED"
        return TenderAnswerSheet(
            sheet_id=sheet_id,
            session_id=session_id,
            principal_id=principal_id,
            lot_code=lot_code,
            bid_opening_time=bid_opening_time,
            addendum_edition=version_token.edition_no,
            acl_edition=version_token.acl_edition_no,
            policy_hash=version_token.policy_hash,
            raw_query=resolved_query.raw_query,
            resolved_query=resolved_query.resolved_query,
            verdict=VERDICT_REFUSED_ACL,
            refusal_reason=reason,
            summary_answer=f"拒绝答复：主体 {principal_id} 对标段 {lot_code} 无检索授权（{reason}）。",
            statements=(),
            citations=(),
            shielded_expired_clause_ids=shielded_ids,
            acl_rejected_count=acl_rejected_count,
            dropped_unverified_spans=0,
        )

    valid_id_set = set(shield_report.valid_clause_ids())
    surviving_hits = [hit for hit in retrieval_outcome.hits if hit.clause.clause_id in valid_id_set]

    # 并存冲突（同标段同清单项开标时点并行有效）一律拒答，不得把冲突判作正常依据
    if shield_report.has_coexistence_conflict():
        conflict_ids = shield_report.conflict_clause_ids()
        conflict_detail = "; ".join(
            f"清单项 {grp.boq_code}: {', '.join(grp.coexisting_clause_ids)}"
            for grp in shield_report.coexistence_conflicts
        )
        return TenderAnswerSheet(
            sheet_id=sheet_id,
            session_id=session_id,
            principal_id=principal_id,
            lot_code=lot_code,
            bid_opening_time=bid_opening_time,
            addendum_edition=version_token.edition_no,
            acl_edition=version_token.acl_edition_no,
            policy_hash=version_token.policy_hash,
            raw_query=resolved_query.raw_query,
            resolved_query=resolved_query.resolved_query,
            verdict=VERDICT_REFUSED_COEXISTENCE,
            refusal_reason="COEXISTING_WINDOW_CONFLICT",
            summary_answer=(
                f"拒绝答复：开标时点 {bid_opening_time} 下检测到同标段同清单项条款并行有效冲突"
                f"（{conflict_detail}），请退回补齐废止关系后重新发版。冲突条款：{', '.join(conflict_ids)}。"
            ),
            statements=(),
            citations=(),
            shielded_expired_clause_ids=shielded_ids,
            acl_rejected_count=acl_rejected_count,
            dropped_unverified_spans=0,
        )

    ans_cfg = version_token.policy.get("answer", {})
    timeline_cfg = version_token.policy.get("timeline", {})
    max_citations = max(1, int(ans_cfg.get("max_citations_per_sheet", 4)))
    min_excerpt_chars = int(ans_cfg.get("min_excerpt_chars", 8))
    require_exact = bool(timeline_cfg.get("require_exact_offset_match", True))

    citations: list[GroundedCitation] = []
    statements: list[AnswerStatement] = []
    dropped_total = 0

    for hit in surviving_hits[:max_citations]:
        citation, dropped = select_verified_citation(
            hit=hit,
            resolved_query=resolved_query,
            normalizer=normalizer,
            min_excerpt_chars=min_excerpt_chars,
            require_exact_offset=require_exact,
        )
        dropped_total += dropped
        if citation is None:
            continue
        citations.append(citation)
        stmt_text = (
            f"依据 {citation.chapter_ref}（版次V{citation.revision_no}，清单{citation.boq_code}）："
            f"{citation.normalized_excerpt} {citation.citation_tag()}"
        )
        statements.append(
            AnswerStatement(
                statement_index=len(statements),
                text=stmt_text,
                citation=citation,
            )
        )

    if not citations:
        if shielded_ids:
            refusal_reason = "ALL_MATCHING_CLAUSES_EXPIRED_OR_SUPERSEDED"
            summary = (
                f"拒绝答复：在开标时点 {bid_opening_time} 下，命中条款已全部被补遗废止或尚未生效"
                f"（屏蔽 {len(shielded_ids)} 条：{', '.join(shielded_ids)}），无合法有效评标依据。"
            )
        elif retrieval_outcome.empty_reason:
            refusal_reason = retrieval_outcome.empty_reason
            summary = f"拒绝答复：当前授权范围内无匹配有效招标条款（{refusal_reason}）。"
        else:
            refusal_reason = "NO_VERIFIED_CITATION"
            summary = "拒绝答复：未能通过原文字符级偏移核验，停止生成答疑依据单。"

        return TenderAnswerSheet(
            sheet_id=sheet_id,
            session_id=session_id,
            principal_id=principal_id,
            lot_code=lot_code,
            bid_opening_time=bid_opening_time,
            addendum_edition=version_token.edition_no,
            acl_edition=version_token.acl_edition_no,
            policy_hash=version_token.policy_hash,
            raw_query=resolved_query.raw_query,
            resolved_query=resolved_query.resolved_query,
            verdict=VERDICT_REFUSED_NO_VALID,
            refusal_reason=refusal_reason,
            summary_answer=summary,
            statements=(),
            citations=(),
            shielded_expired_clause_ids=shielded_ids,
            acl_rejected_count=acl_rejected_count,
            dropped_unverified_spans=dropped_total,
        )

    summary_lines = [s.text for s in statements]
    if shielded_ids:
        summary_lines.append(
            f"注：已按开标时点 {bid_opening_time} 自动屏蔽失效/未生效条款 {len(shielded_ids)} 条"
            f"（{', '.join(shielded_ids)}）。"
        )

    return TenderAnswerSheet(
        sheet_id=sheet_id,
        session_id=session_id,
        principal_id=principal_id,
        lot_code=lot_code,
        bid_opening_time=bid_opening_time,
        addendum_edition=version_token.edition_no,
        acl_edition=version_token.acl_edition_no,
        policy_hash=version_token.policy_hash,
        raw_query=resolved_query.raw_query,
        resolved_query=resolved_query.resolved_query,
        verdict=VERDICT_GROUNDED,
        refusal_reason=None,
        summary_answer="\n".join(summary_lines),
        statements=tuple(statements),
        citations=tuple(citations),
        shielded_expired_clause_ids=shielded_ids,
        acl_rejected_count=acl_rejected_count,
        dropped_unverified_spans=dropped_total,
    )


def verify_all_citations_against_corpus(
    sheet: TenderAnswerSheet,
    clause_lookup: Mapping[str, TenderClauseRecord],
    normalizer: BidDialogNormalizerService,
) -> tuple[bool, list[str]]:
    """独立复核依据单内全部引文的原文切片一致性，返回 (是否全通过, 失败原因列表)。"""
    errors: list[str] = []
    for cit in sheet.citations:
        record = clause_lookup.get(cit.clause_id)
        if record is None:
            errors.append(f"MISSING_CLAUSE:{cit.clause_id}")
            continue
        if not normalizer.verify_raw_span(
            raw_text=record.raw_text,
            orig_start=cit.orig_start,
            orig_end=cit.orig_end,
            expected_raw_excerpt=cit.raw_excerpt,
        ):
            errors.append(f"OFFSET_MISMATCH:{cit.clause_id}@{cit.orig_start}:{cit.orig_end}")
    return len(errors) == 0, errors
