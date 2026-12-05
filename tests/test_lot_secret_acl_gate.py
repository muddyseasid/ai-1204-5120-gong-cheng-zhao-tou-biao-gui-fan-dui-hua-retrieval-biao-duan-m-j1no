"""M2 标段权限与底价密级 ACL 前置过滤及单条/拼批不变性单元测试（含 ）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tender_rag_vault.addendum_timeline_db import (
    AclGrantRecord,
    AddendumTimelineService,
    TenderClauseRecord,
)
from tender_rag_vault.core import TenderWalDatabase
from tender_rag_vault.lot_secret_acl_gate import (
    LotSecretAclGateService,
    PrincipalAccessQuery,
)


def _sample_clauses() -> list[TenderClauseRecord]:
    return [
        TenderClauseRecord(
            clause_id="CL-A-PUB",
            lot_code="LOT-A",
            security_level="PUBLIC",
            boq_code="010402003001",
            chapter_ref="公开担保",
            revision_no=1,
            effective_from="2026-05-01T00:00:00Z",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="标段LOT-A公开履约保函条款。",
        ),
        TenderClauseRecord(
            clause_id="CL-A-BID",
            lot_code="LOT-A",
            security_level="BIDDER_ONLY",
            boq_code="010401001001",
            chapter_ref="投标人调差",
            revision_no=1,
            effective_from="2026-05-01T00:00:00Z",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="标段LOT-A投标人可见主材调差条款。",
        ),
        TenderClauseRecord(
            clause_id="CL-A-SECRET",
            lot_code="LOT-A",
            security_level="SECRET_RESERVE",
            boq_code="010401001001",
            chapter_ref="绝密底价",
            revision_no=1,
            effective_from="2026-05-01T00:00:00Z",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="标段LOT-A评标底价下浮基准系数0.935。",
        ),
        TenderClauseRecord(
            clause_id="CL-B-FLOOR",
            lot_code="LOT-B",
            security_level="CONFIDENTIAL_FLOOR",
            boq_code="030402008001",
            chapter_ref="标段B控制价",
            revision_no=1,
            effective_from="2026-05-01T00:00:00Z",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="标段LOT-B招标控制价内部复核上限4820万元。",
        ),
    ]


class TestLotSecretAclGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = TenderWalDatabase(Path(self._tmp.name) / "acl_test.db")
        self.timeline = AddendumTimelineService(self.db)
        self.timeline.upsert_clauses(_sample_clauses())
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G1", "public_user", "公开员", ("LOT-A",), "PUBLIC")
        )
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G2", "bidder_a", "标段A投标人", ("LOT-A",), "BIDDER_ONLY")
        )
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G3", "chair_ab", "评标主任", ("LOT-A", "LOT-B"), "SECRET_RESERVE")
        )
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G4", "revoked_user", "撤权账号", (), "PUBLIC")
        )
        self.gate = LotSecretAclGateService(self.timeline)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pre_retrieval_blocks_secret_and_cross_lot_clauses(self) -> None:
        """检索前门禁严格拦截超密级底价条款与跨标段条款。"""
        decision = self.gate.filter_for_principal("bidder_a", requested_lot_code="LOT-A")
        self.assertFalse(decision.denied_entirely)
        self.assertEqual(set(decision.authorized_clause_ids), {"CL-A-PUB", "CL-A-BID"})
        self.assertNotIn("CL-A-SECRET", decision.authorized_clause_ids)
        self.assertNotIn("CL-B-FLOOR", decision.authorized_clause_ids)

    def test_single_item_vs_batch_invariance_under_mixed_clearances(self) -> None:
        """绝密评标主任与低密公开员混批及反序拼批时，单条与拼批结果完全一致。"""
        queries = [
            PrincipalAccessQuery("q1", "chair_ab", "LOT-A"),
            PrincipalAccessQuery("q2", "public_user", "LOT-A"),
            PrincipalAccessQuery("q3", "bidder_a", "LOT-B"),
            PrincipalAccessQuery("q4", "chair_ab", "LOT-B"),
            PrincipalAccessQuery("q5", "revoked_user", "LOT-A"),
        ]
        single_results = [
            self.gate.filter_for_principal(q.principal_id, q.requested_lot_code, q.request_id)
            for q in queries
        ]
        batch_forward = self.gate.filter_batch(queries)
        batch_reverse = list(reversed(self.gate.filter_batch(list(reversed(queries)))))

        for single, fwd, rev in zip(single_results, batch_forward, batch_reverse):
            self.assertEqual(single.authorized_clause_ids, fwd.authorized_clause_ids)
            self.assertEqual(single.authorized_clause_ids, rev.authorized_clause_ids)
            self.assertEqual(single.denied_entirely, fwd.denied_entirely)
            self.assertEqual(single.denial_reason, rev.denial_reason)

    def test_cross_lot_request_denied_entirely(self) -> None:
        decision = self.gate.filter_for_principal("bidder_a", requested_lot_code="LOT-B")
        self.assertTrue(decision.denied_entirely)
        self.assertEqual(decision.authorized_clause_ids, ())
        self.assertIn("LOT_NOT_AUTHORIZED", decision.denial_reason or "")

    def test_empty_lot_allowlist_and_unknown_principal_fail_closed(self) -> None:
        revoked = self.gate.filter_for_principal("revoked_user", requested_lot_code="LOT-A")
        self.assertTrue(revoked.denied_entirely)
        self.assertEqual(revoked.denial_reason, "EMPTY_LOT_ALLOWLIST")

        unknown = self.gate.filter_for_principal("ghost_account", requested_lot_code="LOT-A")
        self.assertTrue(unknown.denied_entirely)
        self.assertEqual(unknown.denial_reason, "PRINCIPAL_NOT_GRANTED")

    def test_unknown_security_level_fails_closed(self) -> None:
        self.timeline.upsert_clauses(
            [
                TenderClauseRecord(
                    clause_id="CL-A-UNKNOWN-LVL",
                    lot_code="LOT-A",
                    security_level="TOP_CLASSIFIED_CUSTOM",
                    boq_code="010401001001",
                    chapter_ref="未登记密级",
                    revision_no=1,
                    effective_from="2026-05-01T00:00:00Z",
                    effective_until=None,
                    superseded_by=None,
                    status="ACTIVE",
                    raw_text="未登记自定义密级条款。",
                )
            ]
        )
        ok, reason = self.gate.is_clause_permitted("chair_ab", "CL-A-UNKNOWN-LVL", "LOT-A")
        self.assertFalse(ok)
        self.assertIn("SECRET_LEVEL_EXCEEDED", reason or "")

    def test_acl_edition_update_propagates_and_reloads_snapshot(self) -> None:
        before = self.gate.filter_for_principal("public_user", "LOT-A")
        self.assertEqual(before.authorized_clause_ids, ("CL-A-PUB",))
        reloads_before = int(self.gate.snapshot_stats()["snapshot_reloads"] or 0)

        self.timeline.upsert_acl_grant(
            AclGrantRecord("G1", "public_user", "升级员", ("LOT-A",), "BIDDER_ONLY")
        )
        after = self.gate.filter_for_principal("public_user", "LOT-A")
        self.assertEqual(set(after.authorized_clause_ids), {"CL-A-PUB", "CL-A-BID"})
        self.assertGreater(int(self.gate.snapshot_stats()["snapshot_reloads"] or 0), reloads_before)

    def test_clause_permission_lookup_for_missing_clause(self) -> None:
        ok, reason = self.gate.is_clause_permitted("chair_ab", "CL-NON-EXISTENT", "LOT-A")
        self.assertFalse(ok)
        self.assertEqual(reason, "CLAUSE_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
