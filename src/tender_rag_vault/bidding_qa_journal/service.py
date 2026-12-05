"""M7 对外门面服务：评标问答审计记录、合规核验汇总与原子 JSON 导出。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tender_rag_vault.addendum_timeline_db.service import AddendumTimelineService
from tender_rag_vault.core import TenderWalDatabase
from tender_rag_vault.expired_term_shield.service import ExpiredTermShieldService
from tender_rag_vault.lot_secret_acl_gate.service import LotSecretAclGateService
from tender_rag_vault.verified_answer_forge.contracts import TenderAnswerSheet
from tender_rag_vault.verified_answer_forge.service import VerifiedAnswerForgeService

from .audit_ledger import BiddingAuditLedger, verify_sheet_compliance
from .contracts import AuditRecordEntry, ComplianceCheckResult, JournalExportReceipt


class BiddingQaJournalService:
    """招投标答疑依据单审计落盘与零越权零失效核验服务。"""

    def __init__(
        self,
        db: TenderWalDatabase,
        timeline_service: AddendumTimelineService,
        acl_service: LotSecretAclGateService,
        shield_service: ExpiredTermShieldService,
        forge_service: VerifiedAnswerForgeService,
    ) -> None:
        self._ledger = BiddingAuditLedger(db)
        self._timeline = timeline_service
        self._acl = acl_service
        self._shield = shield_service
        self._forge = forge_service

    def audit_and_record(
        self,
        sheet: TenderAnswerSheet,
    ) -> tuple[AuditRecordEntry, ComplianceCheckResult]:
        compliance = verify_sheet_compliance(
            sheet=sheet,
            timeline_service=self._timeline,
            acl_service=self._acl,
            shield_service=self._shield,
            forge_service=self._forge,
        )
        entry = self._ledger.append_record(sheet, compliance)
        return entry, compliance

    def list_audit_records(
        self,
        lot_code: str | None = None,
        principal_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditRecordEntry]:
        return self._ledger.query_records(
            lot_code=lot_code,
            principal_id=principal_id,
            limit=limit,
        )

    def compliance_summary(self) -> dict[str, Any]:
        return self._ledger.summarize()

    def export_journal(
        self,
        target_path: str | Path,
        lot_code: str | None = None,
    ) -> JournalExportReceipt:
        return self._ledger.export_atomic_json(target_path=target_path, lot_code=lot_code)
