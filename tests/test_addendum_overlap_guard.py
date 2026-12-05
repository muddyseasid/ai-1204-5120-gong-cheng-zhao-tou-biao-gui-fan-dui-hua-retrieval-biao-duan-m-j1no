"""补遗发版并存时间窗重叠、一废多补遗来源链与评标入口冲突对账回归测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tender_rag_vault.addendum_timeline_db import (
    AclGrantRecord,
    AddendumPublishRequest,
    AddendumTimelineService,
    OVERLAP_MODE_MERGE_REVOKE,
    OVERLAP_MODE_REJECT_BATCH,
    SupersessionTraceabilityError,
    TenderClauseRecord,
    OverlapWindowConflictError,
)
from tender_rag_vault.clause_dual_retriever.service import detect_pool_coexistence
from tender_rag_vault.core import TenderWalDatabase
from tender_rag_vault.expired_term_shield import ExpiredTermShieldService
from tender_rag_vault.expired_term_shield.contracts import REASON_COEXISTING_CONFLICT


def _clause(
    cid: str,
    *,
    lot: str = "LOT-A",
    level: str = "BIDDER_ONLY",
    boq: str = "010401001001",
    rev: int = 1,
    eff: str = "2026-05-01T00:00:00Z",
    until: str | None = None,
    status: str = "ACTIVE",
    sup: str | None = None,
    text: str | None = None,
) -> TenderClauseRecord:
    return TenderClauseRecord(
        clause_id=cid,
        lot_code=lot,
        security_level=level,
        boq_code=boq,
        chapter_ref="ch",
        revision_no=rev,
        effective_from=eff,
        effective_until=until,
        superseded_by=sup,
        status=status,
        raw_text=text or f"标段{lot}清单{boq}主材价差风险幅度条款{cid}",
    )


class TestOverlapAndTraceability(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = TenderWalDatabase(Path(self._tmp.name) / "overlap.db")
        self.svc = AddendumTimelineService(self.db)
        # 同 lot+boq+密级 的两条 ACTIVE 条款，模拟废止关系缺失的并存状态
        self.svc.upsert_clauses(
            [
                _clause("C-V1", eff="2026-05-01T00:00:00Z"),
                _clause("C-V1B", eff="2026-05-10T00:00:00Z"),
            ]
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_kwargs(self, **overrides) -> dict:
        ed = self.svc.current_version_token().edition_no
        base = dict(
            addendum_id="ADD-1",
            project_code="P",
            lot_code="LOT-A",
            expected_edition_no=ed,
            effective_from="2026-06-01T00:00:00Z",
            bid_opening_deadline="2026-06-15T09:30:00Z",
            supersedes_clause_ids=("C-V1",),
            replacement_clauses=(_clause("C-V2", rev=2, eff="2026-06-01T00:00:00Z"),),
        )
        base.update(overrides)
        return base

    def test_reject_batch_blocks_parallel_valid_window_at_bid_opening(self) -> None:
        """默认 fail-closed：同标段同清单项同密级并行有效，整批退回并附冲突明细。"""
        with self.assertRaises(OverlapWindowConflictError) as ctx:
            self.svc.publish_addendum(AddendumPublishRequest(**self._publish_kwargs()))
        conflict = ctx.exception.conflicts[0]
        self.assertEqual(conflict.incumbent_clause_id, "C-V1B")
        self.assertEqual(conflict.incoming_clause_id, "C-V2")
        self.assertTrue(conflict.at_bid_opening_deadline)
        self.assertEqual(ctx.exception.resolution_hint, OVERLAP_MODE_REJECT_BATCH)
        # 整批退回：数据库不被污染
        self.assertIsNone(self.svc.get_clause("C-V2"))
        self.assertEqual(self.svc.get_clause("C-V1").status, "ACTIVE")

    def test_touching_windows_without_overlap_are_allowed(self) -> None:
        """旧条款在新条款生效时点恰好关窗（半开区间端点相接）不构成重叠。"""
        self.svc.upsert_clauses(
            [_clause("D-V1", boq="010402003001", eff="2026-05-01T00:00:00Z", until="2026-06-01T00:00:00Z")]
        )
        ed = self.svc.current_version_token().edition_no
        receipt = self.svc.publish_addendum(
            AddendumPublishRequest(
                addendum_id="ADD-TOUCH",
                project_code="P",
                lot_code="LOT-A",
                expected_edition_no=ed,
                effective_from="2026-06-01T00:00:00Z",
                bid_opening_deadline="2026-06-15T09:30:00Z",
                supersedes_clause_ids=("D-V1",),
                replacement_clauses=(
                    _clause("D-V2", boq="010402003001", rev=2, eff="2026-06-01T00:00:00Z"),
                ),
            )
        )
        self.assertIn("D-V2", receipt.inserted_ids)

    def test_merge_revoke_absorbs_covered_clause_into_addendum(self) -> None:
        """MERGE_REVOKE 裁决：被覆盖条款并入补遗一并废止并补齐来源链。"""
        receipt = self.svc.publish_addendum(
            AddendumPublishRequest(
                **self._publish_kwargs(overlap_resolution_mode=OVERLAP_MODE_MERGE_REVOKE)
            )
        )
        self.assertEqual(receipt.merged_revoked_ids, ("C-V1B",))
        self.assertEqual(receipt.origin_map["C-V1B"], "C-V2")
        covered = self.svc.get_clause("C-V1B")
        self.assertEqual(covered.status, "SUPERSEDED")
        self.assertEqual(covered.superseded_by, "C-V2")
        self.assertEqual(covered.effective_until, "2026-06-01T00:00:00Z")
        persisted = self.svc.list_addenda()[0]
        self.assertEqual(persisted["overlap_resolution_mode"], OVERLAP_MODE_MERGE_REVOKE)
        self.assertEqual(persisted["merged_revoked"], ["C-V1B"])

    def test_cross_security_level_coexistence_is_legitimate(self) -> None:
        """跨密级条款（通用 vs 绝密控制价）受众不同，属合法分层并存，不拦截。"""
        self.svc.upsert_clauses(
            [_clause("SECRET-FLOOR", level="SECRET_RESERVE", eff="2026-05-15T00:00:00Z")]
        )
        ed = self.svc.current_version_token().edition_no
        receipt = self.svc.publish_addendum(
            AddendumPublishRequest(
                addendum_id="ADD-XLV",
                project_code="P",
                lot_code="LOT-A",
                expected_edition_no=ed,
                effective_from="2026-06-01T00:00:00Z",
                bid_opening_deadline="2026-06-15T09:30:00Z",
                supersedes_clause_ids=("C-V1", "C-V1B"),
                replacement_clauses=(_clause("C-V2", rev=2, eff="2026-06-01T00:00:00Z"),),
            )
        )
        self.assertIn("C-V2", receipt.inserted_ids)

    def test_multi_replacement_requires_explicit_origin_map(self) -> None:
        """一废多补遗缺来源映射时拒绝，防止第二条起的新条款追不到来源。"""
        ed = self.svc.current_version_token().edition_no
        with self.assertRaises(SupersessionTraceabilityError):
            self.svc.publish_addendum(
                AddendumPublishRequest(
                    addendum_id="ADD-MULTI",
                    project_code="P",
                    lot_code="LOT-A",
                    expected_edition_no=ed,
                    effective_from="2026-06-01T00:00:00Z",
                    bid_opening_deadline="2026-06-15T09:30:00Z",
                    supersedes_clause_ids=("C-V1", "C-V1B"),
                    replacement_clauses=(
                        _clause("C-V2A", rev=2, eff="2026-06-01T00:00:00Z"),
                        _clause("C-V2B", rev=2, eff="2026-06-01T00:00:00Z"),
                    ),
                )
            )

    def test_multi_replacement_with_origin_map_links_each_chain(self) -> None:
        """显式来源映射让每条新条款都沿替代链追到各自原条款（不同清单项，合法承接）。"""
        self.svc.upsert_clauses(
            [
                _clause("P-V1", boq="010403001001", eff="2026-05-01T00:00:00Z"),
                _clause("Q-V1", boq="010403002002", eff="2026-05-01T00:00:00Z"),
            ]
        )
        ed = self.svc.current_version_token().edition_no
        receipt = self.svc.publish_addendum(
            AddendumPublishRequest(
                addendum_id="ADD-MULTI-OK",
                project_code="P",
                lot_code="LOT-A",
                expected_edition_no=ed,
                effective_from="2026-06-01T00:00:00Z",
                bid_opening_deadline="2026-06-15T09:30:00Z",
                supersedes_clause_ids=("P-V1", "Q-V1"),
                replacement_clauses=(
                    _clause("P-V2", boq="010403001001", rev=2, eff="2026-06-01T00:00:00Z"),
                    _clause("Q-V2", boq="010403002002", rev=2, eff="2026-06-01T00:00:00Z"),
                ),
                supersession_map={"P-V2": "P-V1", "Q-V2": "Q-V1"},
            )
        )
        self.assertEqual(self.svc.get_clause("P-V1").superseded_by, "P-V2")
        self.assertEqual(self.svc.get_clause("Q-V1").superseded_by, "Q-V2")
        self.assertEqual(receipt.origin_map, {"P-V1": "P-V2", "Q-V1": "Q-V2"})

    def test_origin_map_referencing_unknown_clause_rejected(self) -> None:
        ed = self.svc.current_version_token().edition_no
        with self.assertRaises(SupersessionTraceabilityError):
            self.svc.publish_addendum(
                AddendumPublishRequest(
                    addendum_id="ADD-BAD-MAP",
                    project_code="P",
                    lot_code="LOT-A",
                    expected_edition_no=ed,
                    effective_from="2026-06-01T00:00:00Z",
                    bid_opening_deadline="2026-06-15T09:30:00Z",
                    supersedes_clause_ids=("C-V1",),
                    replacement_clauses=(_clause("C-V2", rev=2, eff="2026-06-01T00:00:00Z"),),
                    supersession_map={"C-V2": "GHOST-CLAUSE"},
                )
            )

    def test_intra_batch_overlapping_new_clauses_rejected(self) -> None:
        """同一批两条新条款同 lot+boq+密级且窗口重叠，构成批内自冲突。"""
        ed = self.svc.current_version_token().edition_no
        with self.assertRaises(OverlapWindowConflictError) as ctx:
            self.svc.publish_addendum(
                AddendumPublishRequest(
                    addendum_id="ADD-INTRA",
                    project_code="P",
                    lot_code="LOT-A",
                    expected_edition_no=ed,
                    effective_from="2026-06-01T00:00:00Z",
                    bid_opening_deadline="2026-06-15T09:30:00Z",
                    supersedes_clause_ids=("C-V1", "C-V1B"),
                    replacement_clauses=(
                        _clause("N-A", rev=2, eff="2026-06-01T00:00:00Z"),
                        _clause("N-B", rev=2, eff="2026-06-01T00:00:00Z"),
                    ),
                    supersession_map={"N-A": "C-V1", "N-B": "C-V1B"},
                )
            )
        ids = {c.incumbent_clause_id for c in ctx.exception.conflicts} | {
            c.incoming_clause_id for c in ctx.exception.conflicts
        }
        self.assertEqual(ids, {"N-A", "N-B"})


class TestBidEntryConflictHandling(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = TenderWalDatabase(Path(self._tmp.name) / "entry.db")
        self.svc = AddendumTimelineService(self.db)
        self.shield = ExpiredTermShieldService(self.svc)
        self.clauses = [
            _clause("X-V1", eff="2026-05-01T00:00:00Z"),
            _clause("X-V1B", eff="2026-05-10T00:00:00Z"),
        ]
        self.svc.upsert_clauses(self.clauses)
        self.svc.upsert_acl_grant(
            AclGrantRecord("G1", "eng", "造价员", ("LOT-A",), "BIDDER_ONLY")
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pool_coexistence_detection_marks_conflict_group(self) -> None:
        ids, groups = detect_pool_coexistence(self.clauses, "2026-06-15T09:30:00Z")
        self.assertEqual(set(ids), {"X-V1", "X-V1B"})
        self.assertEqual(groups, (("X-V1", "X-V1B"),))

    def test_shield_blocks_coexisting_clauses_and_exposes_groups(self) -> None:
        report = self.shield.shield_candidates(
            self.clauses, bid_opening_time="2026-06-15T09:30:00Z"
        )
        self.assertTrue(report.has_coexistence_conflict())
        self.assertEqual(report.valid_clause_ids(), ())
        reasons = {v.clause_id: v.reason for v in report.blocked_verdicts}
        self.assertTrue(all(r == REASON_COEXISTING_CONFLICT for r in reasons.values()))
        self.assertEqual(
            self.shield.scan_coexistence_conflicts("2026-06-15T09:30:00Z", lot_code="LOT-A")[
                0
            ].coexisting_clause_ids,
            ("X-V1", "X-V1B"),
        )

    def test_historical_opening_before_second_clause_has_no_conflict(self) -> None:
        """第二条条款生效之前的历史开标时点不存在并存冲突。"""
        report = self.shield.shield_candidates(
            self.clauses, bid_opening_time="2026-05-05T09:30:00Z"
        )
        self.assertFalse(report.has_coexistence_conflict())
        self.assertEqual(report.valid_clause_ids(), ("X-V1",))


if __name__ == "__main__":
    unittest.main()
