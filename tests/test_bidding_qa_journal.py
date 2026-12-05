"""M7 招投标问答审计台账、零越权零失效核验与原子 JSON 导出单元测试（含 ）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tender_rag_vault.addendum_timeline_db import (
    AclGrantRecord,
    AddendumTimelineService,
    TenderClauseRecord,
)
from tender_rag_vault.bid_dialog_normalizer import BidDialogNormalizerService
from tender_rag_vault.bidding_qa_journal import BiddingQaJournalService
from tender_rag_vault.clause_dual_retriever import ClauseDualRetrieverService
from tender_rag_vault.core import TenderWalDatabase
from tender_rag_vault.expired_term_shield import ExpiredTermShieldService
from tender_rag_vault.lot_secret_acl_gate import LotSecretAclGateService
from tender_rag_vault.verified_answer_forge import (
    VERDICT_GROUNDED,
    GroundedCitation,
    TenderAnswerSheet,
    VerifiedAnswerForgeService,
)


class TestBiddingQaJournal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = TenderWalDatabase(self.root / "journal.db")
        self.timeline = AddendumTimelineService(self.db)
        self.normalizer = BidDialogNormalizerService()
        self.acl = LotSecretAclGateService(self.timeline)
        self.retriever = ClauseDualRetrieverService(self.normalizer)
        self.shield = ExpiredTermShieldService(self.timeline)
        self.forge = VerifiedAnswerForgeService(self.normalizer)
        self.journal = BiddingQaJournalService(
            db=self.db,
            timeline_service=self.timeline,
            acl_service=self.acl,
            shield_service=self.shield,
            forge_service=self.forge,
        )

        self.timeline.upsert_clauses(
            [
                TenderClauseRecord(
                    clause_id="CL-A-VALID",
                    lot_code="LOT-A",
                    security_level="PUBLIC",
                    boq_code="010402003001",
                    chapter_ref="履约担保",
                    revision_no=1,
                    effective_from="2026-05-01T00:00:00Z",
                    effective_until=None,
                    superseded_by=None,
                    status="ACTIVE",
                    raw_text="标段LOT-A中标人须提交中标合同价10%银行履约保函。",
                ),
                TenderClauseRecord(
                    clause_id="CL-A-SECRET",
                    lot_code="LOT-A",
                    security_level="SECRET_RESERVE",
                    boq_code="010401001001",
                    chapter_ref="保密标底",
                    revision_no=1,
                    effective_from="2026-05-01T00:00:00Z",
                    effective_until=None,
                    superseded_by=None,
                    status="ACTIVE",
                    raw_text="标段LOT-A评标底价下浮基准系数0.935。",
                ),
                TenderClauseRecord(
                    clause_id="CL-A-EXPIRED",
                    lot_code="LOT-A",
                    security_level="PUBLIC",
                    boq_code="010401001001",
                    chapter_ref="已废止调差",
                    revision_no=1,
                    effective_from="2026-05-01T00:00:00Z",
                    effective_until="2026-05-20T00:00:00Z",
                    superseded_by=None,
                    status="SUPERSEDED",
                    raw_text="标段LOT-A旧版调差幅度5%。",
                ),
            ]
        )
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G1", "pub_user", "公开查询员", ("LOT-A",), "PUBLIC")
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_sheet(self, query: str) -> TenderAnswerSheet:
        token = self.timeline.current_version_token()
        rq = self.normalizer.resolve_query(query, explicit_lot_code="LOT-A")
        acl_dec = self.acl.filter_for_principal("pub_user", "LOT-A", version_token=token)
        ret = self.retriever.retrieve(rq, acl_dec, token)
        sh = self.shield.shield_candidates([h.clause for h in ret.hits], "2026-06-15T09:30:00Z", token)
        return self.forge.forge_answer_sheet(
            session_id="S-JRN",
            principal_id="pub_user",
            lot_code="LOT-A",
            bid_opening_time="2026-06-15T09:30:00Z",
            resolved_query=rq,
            acl_decision=acl_dec,
            retrieval_outcome=ret,
            shield_report=sh,
            version_token=token,
        )

    def test_compliant_sheet_recorded_with_zero_leak_and_zero_expired(self) -> None:
        sheet = self._build_sheet("标段LOT-A银行履约保函比例是多少？")
        entry, compliance = self.journal.audit_and_record(sheet)
        self.assertTrue(compliance.passed)
        self.assertEqual(compliance.leaked_count, 0)
        self.assertEqual(compliance.expired_count, 0)
        self.assertEqual(compliance.offset_mismatch_count, 0)
        self.assertTrue(entry.audit_id.startswith("AUD-"))

    def test_audit_detects_injected_secret_leak_violation(self) -> None:
        token = self.timeline.current_version_token()
        secret_clause = self.timeline.get_clause("CL-A-SECRET")
        assert secret_clause is not None
        bad_cit = GroundedCitation(
            clause_id="CL-A-SECRET",
            lot_code="LOT-A",
            security_level="SECRET_RESERVE",
            boq_code="010401001001",
            chapter_ref="保密标底",
            revision_no=1,
            orig_start=0,
            orig_end=len(secret_clause.raw_text),
            raw_excerpt=secret_clause.raw_text,
            normalized_excerpt=secret_clause.raw_text,
            rrf_score=0.02,
            offset_verified=True,
        )
        forged_sheet = TenderAnswerSheet(
            sheet_id="SHEET-LEAK",
            session_id="S-LEAK",
            principal_id="pub_user",
            lot_code="LOT-A",
            bid_opening_time="2026-06-15T09:30:00Z",
            addendum_edition=token.edition_no,
            acl_edition=token.acl_edition_no,
            policy_hash=token.policy_hash,
            raw_query="底价",
            resolved_query="底价",
            verdict=VERDICT_GROUNDED,
            refusal_reason=None,
            summary_answer="越权模拟",
            statements=(),
            citations=(bad_cit,),
            shielded_expired_clause_ids=(),
            acl_rejected_count=0,
        )
        _, compliance = self.journal.audit_and_record(forged_sheet)
        self.assertFalse(compliance.passed)
        self.assertEqual(compliance.leaked_clause_ids, ("CL-A-SECRET",))

    def test_audit_detects_injected_expired_clause_violation(self) -> None:
        token = self.timeline.current_version_token()
        exp_clause = self.timeline.get_clause("CL-A-EXPIRED")
        assert exp_clause is not None
        bad_cit = GroundedCitation(
            clause_id="CL-A-EXPIRED",
            lot_code="LOT-A",
            security_level="PUBLIC",
            boq_code="010401001001",
            chapter_ref="已废止调差",
            revision_no=1,
            orig_start=0,
            orig_end=len(exp_clause.raw_text),
            raw_excerpt=exp_clause.raw_text,
            normalized_excerpt=exp_clause.raw_text,
            rrf_score=0.02,
            offset_verified=True,
        )
        forged_sheet = TenderAnswerSheet(
            sheet_id="SHEET-EXP",
            session_id="S-EXP",
            principal_id="pub_user",
            lot_code="LOT-A",
            bid_opening_time="2026-06-15T09:30:00Z",
            addendum_edition=token.edition_no,
            acl_edition=token.acl_edition_no,
            policy_hash=token.policy_hash,
            raw_query="调差",
            resolved_query="调差",
            verdict=VERDICT_GROUNDED,
            refusal_reason=None,
            summary_answer="过期模拟",
            statements=(),
            citations=(bad_cit,),
            shielded_expired_clause_ids=(),
            acl_rejected_count=0,
        )
        _, compliance = self.journal.audit_and_record(forged_sheet)
        self.assertFalse(compliance.passed)
        self.assertEqual(compliance.expired_clause_ids, ("CL-A-EXPIRED",))

    def test_atomic_json_export_produces_valid_file_with_checksum(self) -> None:
        """原子 JSON 导出通过同目录临时文件+fsync+os.replace 落盘且无残留临时文件。"""
        sheet = self._build_sheet("标段LOT-A银行履约保函比例是多少？")
        self.journal.audit_and_record(sheet)
        out_path = self.root / "exports" / "dossier.json"
        receipt = self.journal.export_journal(out_path)
        self.assertTrue(out_path.is_file())
        self.assertEqual(receipt.record_count, 1)
        self.assertTrue(receipt.zero_leak_verified)
        self.assertTrue(receipt.zero_expired_verified)
        self.assertEqual(len(receipt.sha256_checksum), 64)

        leftovers = [p.name for p in out_path.parent.iterdir() if p.suffix == ".tmp"]
        self.assertEqual(leftovers, [])

        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(len(loaded["records"]), 1)
        self.assertTrue(loaded["compliance_summary"]["zero_leak_invariant"])

    def test_query_records_filters_by_lot_and_principal(self) -> None:
        sheet = self._build_sheet("履约保函要求")
        self.journal.audit_and_record(sheet)
        lot_a = self.journal.list_audit_records(lot_code="LOT-A", principal_id="pub_user")
        lot_b = self.journal.list_audit_records(lot_code="LOT-B")
        self.assertEqual(len(lot_a), 1)
        self.assertEqual(len(lot_b), 0)

    def test_compliance_summary_counts_grounded_and_refused(self) -> None:
        self.journal.audit_and_record(self._build_sheet("标段LOT-A履约保函"))
        self.journal.audit_and_record(self._build_sheet("   "))
        summary = self.journal.compliance_summary()
        self.assertEqual(summary["total_records"], 2)
        self.assertEqual(summary["grounded_count"], 1)
        self.assertEqual(summary["refused_count"], 1)
        self.assertTrue(summary["zero_leak_invariant"])
        self.assertTrue(summary["zero_expired_invariant"])


if __name__ == "__main__":
    unittest.main()
