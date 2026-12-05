"""M6 逐句引用偏移核验、答疑依据单合成与显式拒答单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tender_rag_vault.addendum_timeline_db import (
    AclGrantRecord,
    AddendumTimelineService,
    TenderClauseRecord,
)
from tender_rag_vault.bid_dialog_normalizer import BidDialogNormalizerService
from tender_rag_vault.clause_dual_retriever import ClauseDualRetrieverService
from tender_rag_vault.core import TenderWalDatabase
from tender_rag_vault.expired_term_shield import ExpiredTermShieldService
from tender_rag_vault.lot_secret_acl_gate import LotSecretAclGateService
from tender_rag_vault.verified_answer_forge import (
    VERDICT_GROUNDED,
    VERDICT_REFUSED_ACL,
    VERDICT_REFUSED_NO_VALID,
    GroundedCitation,
    VerifiedAnswerForgeService,
)


class TestVerifiedAnswerForge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = TenderWalDatabase(Path(self._tmp.name) / "forge.db")
        self.timeline = AddendumTimelineService(self.db)
        self.normalizer = BidDialogNormalizerService()
        self.acl = LotSecretAclGateService(self.timeline)
        self.retriever = ClauseDualRetrieverService(self.normalizer)
        self.shield = ExpiredTermShieldService(self.timeline)
        self.forge = VerifiedAnswerForgeService(self.normalizer)

        self.clauses = [
            TenderClauseRecord(
                clause_id="CL-RAW-V2",
                lot_code="LOT-A",
                security_level="PUBLIC",
                boq_code="010501002001",
                chapter_ref="补遗2号 防腐涂装质保",
                revision_no=2,
                effective_from="2026-06-01T00:00:00Z",
                effective_until=None,
                superseded_by=None,
                status="ACTIVE",
                raw_text="　ＬＯＴ－Ａ　清单０１０５０１００２００１\r\n钢箱梁防腐涂装\u200b质保期延至５年，质保金比例下调为３％。",
            ),
            TenderClauseRecord(
                clause_id="CL-REVOKED",
                lot_code="LOT-A",
                security_level="PUBLIC",
                boq_code="010509001001",
                chapter_ref="已废止便道补贴",
                revision_no=1,
                effective_from="2026-04-01T00:00:00Z",
                effective_until="2026-05-15T00:00:00Z",
                superseded_by=None,
                status="REVOKED",
                raw_text="标段LOT-A清单010509001001临时施工便道补贴每公里80万元。",
            ),
        ]
        self.timeline.upsert_clauses(self.clauses)
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G1", "clerk_a", "造价员", ("LOT-A",), "PUBLIC")
        )
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G2", "revoked_clerk", "撤权员", (), "PUBLIC")
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_forge(self, principal: str, lot: str, query: str, opening: str) -> object:
        token = self.timeline.current_version_token()
        rq = self.normalizer.resolve_query(query, explicit_lot_code=lot)
        acl_dec = self.acl.filter_for_principal(principal, lot, version_token=token)
        ret = self.retriever.retrieve(rq, acl_dec, token)
        sh = self.shield.shield_candidates([h.clause for h in ret.hits], opening, version_token=token)
        return self.forge.forge_answer_sheet(
            session_id="S-TEST",
            principal_id=principal,
            lot_code=lot,
            bid_opening_time=opening,
            resolved_query=rq,
            acl_decision=acl_dec,
            retrieval_outcome=ret,
            shield_report=sh,
            version_token=token,
        )

    def test_grounded_sheet_binds_exact_raw_offset_on_dirty_fullwidth_clause(self) -> None:
        sheet = self._run_forge(
            "clerk_a", "LOT-A", "钢箱梁防腐涂装质保期和质保金比例是多少？", "2026-06-20T10:00:00Z"
        )
        self.assertEqual(sheet.verdict, VERDICT_GROUNDED)
        self.assertEqual(sheet.cited_clause_ids(), ("CL-RAW-V2",))
        cit = sheet.citations[0]
        raw_text = self.clauses[0].raw_text
        self.assertEqual(raw_text[cit.orig_start : cit.orig_end], cit.raw_excerpt)
        self.assertTrue(cit.offset_verified)
        self.assertIn(cit.citation_tag(), sheet.summary_answer)

    def test_refuses_explicitly_when_acl_denied(self) -> None:
        sheet = self._run_forge(
            "revoked_clerk", "LOT-A", "钢箱梁防腐涂装质保期是多少？", "2026-06-20T10:00:00Z"
        )
        self.assertEqual(sheet.verdict, VERDICT_REFUSED_ACL)
        self.assertEqual(sheet.citations, ())
        self.assertEqual(sheet.statements, ())
        self.assertIn("拒绝答复", sheet.summary_answer)

    def test_refuses_explicitly_when_only_revoked_clause_matches(self) -> None:
        sheet = self._run_forge(
            "clerk_a", "LOT-A", "清单010509001001临时施工便道补贴每公里多少钱？", "2026-06-20T10:00:00Z"
        )
        self.assertEqual(sheet.verdict, VERDICT_REFUSED_NO_VALID)
        self.assertEqual(sheet.citations, ())
        self.assertIn("CL-REVOKED", sheet.shielded_expired_clause_ids)

    def test_refuses_explicitly_when_clause_not_yet_effective_at_opening(self) -> None:
        sheet = self._run_forge(
            "clerk_a", "LOT-A", "钢箱梁防腐涂装质保期是多少？", "2026-05-10T10:00:00Z"
        )
        self.assertEqual(sheet.verdict, VERDICT_REFUSED_NO_VALID)
        self.assertIn("CL-RAW-V2", sheet.shielded_expired_clause_ids)

    def test_refuses_explicitly_on_blank_query(self) -> None:
        sheet = self._run_forge("clerk_a", "LOT-A", "   \u3000  ", "2026-06-20T10:00:00Z")
        self.assertEqual(sheet.verdict, VERDICT_REFUSED_NO_VALID)
        self.assertEqual(sheet.refusal_reason, "EMPTY_QUERY")

    def test_verify_sheet_citations_detects_tampered_offset(self) -> None:
        sheet = self._run_forge(
            "clerk_a", "LOT-A", "钢箱梁防腐涂装质保期和质保金比例是多少？", "2026-06-20T10:00:00Z"
        )
        clause_map = {c.clause_id: c for c in self.clauses}
        ok, errs = self.forge.verify_sheet_citations(sheet, clause_map)
        self.assertTrue(ok)
        self.assertEqual(errs, [])

        bad_cit = GroundedCitation(
            clause_id="CL-RAW-V2",
            lot_code="LOT-A",
            security_level="PUBLIC",
            boq_code="010501002001",
            chapter_ref="篡改",
            revision_no=2,
            orig_start=0,
            orig_end=5,
            raw_excerpt="伪造原文片段",
            normalized_excerpt="伪造原文片段",
            rrf_score=0.01,
            offset_verified=False,
        )
        tampered_sheet = type(sheet)(
            **{**sheet.__dict__, "citations": (bad_cit,)}
        )
        ok2, errs2 = self.forge.verify_sheet_citations(tampered_sheet, clause_map)
        self.assertFalse(ok2)
        self.assertTrue(any("OFFSET_MISMATCH" in e for e in errs2))

    def test_answer_sheet_serialization_contains_edition_and_policy_hash(self) -> None:
        sheet = self._run_forge(
            "clerk_a", "LOT-A", "钢箱梁防腐涂装质保期？", "2026-06-20T10:00:00Z"
        )
        data = sheet.to_dict()
        self.assertTrue(data["sheet_id"].startswith("SHEET-"))
        self.assertGreaterEqual(data["addendum_edition"], 1)
        self.assertTrue(len(data["policy_hash"]) >= 16)


if __name__ == "__main__":
    unittest.main()
