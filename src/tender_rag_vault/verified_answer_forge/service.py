"""M6 对外门面服务：答疑依据单合成与引文原文偏移复核。"""

from __future__ import annotations

from typing import Mapping

from tender_rag_vault.addendum_timeline_db.contracts import (
    TenderClauseRecord,
    VaultVersionToken,
)
from tender_rag_vault.bid_dialog_normalizer.contracts import ResolvedBidQuery
from tender_rag_vault.bid_dialog_normalizer.service import BidDialogNormalizerService
from tender_rag_vault.clause_dual_retriever.contracts import RetrievalOutcome
from tender_rag_vault.expired_term_shield.contracts import TemporalShieldReport
from tender_rag_vault.lot_secret_acl_gate.contracts import AclGateDecision

from .citation_binder import build_answer_sheet, verify_all_citations_against_corpus
from .contracts import TenderAnswerSheet


class VerifiedAnswerForgeService:
    """将多轮追问、前置 ACL、双路 RRF 与开标时点屏蔽结果合成为可溯源答疑依据单。"""

    def __init__(self, normalizer: BidDialogNormalizerService | None = None) -> None:
        self._normalizer = normalizer or BidDialogNormalizerService()

    def forge_answer_sheet(
        self,
        session_id: str,
        principal_id: str,
        lot_code: str,
        bid_opening_time: str,
        resolved_query: ResolvedBidQuery,
        acl_decision: AclGateDecision,
        retrieval_outcome: RetrievalOutcome,
        shield_report: TemporalShieldReport,
        version_token: VaultVersionToken,
    ) -> TenderAnswerSheet:
        return build_answer_sheet(
            session_id=session_id,
            principal_id=principal_id,
            lot_code=lot_code,
            bid_opening_time=bid_opening_time,
            resolved_query=resolved_query,
            acl_decision=acl_decision,
            retrieval_outcome=retrieval_outcome,
            shield_report=shield_report,
            version_token=version_token,
            normalizer=self._normalizer,
        )

    def verify_sheet_citations(
        self,
        sheet: TenderAnswerSheet,
        clause_lookup: Mapping[str, TenderClauseRecord],
    ) -> tuple[bool, list[str]]:
        return verify_all_citations_against_corpus(
            sheet=sheet,
            clause_lookup=clause_lookup,
            normalizer=self._normalizer,
        )
