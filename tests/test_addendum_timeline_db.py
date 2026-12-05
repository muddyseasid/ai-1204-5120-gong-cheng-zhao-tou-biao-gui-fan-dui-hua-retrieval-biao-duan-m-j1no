"""M3 SQLite WAL 招标补遗生效链乐观锁与配置哈希失效单元测试（含 , , ）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tender_rag_vault.addendum_timeline_db import (
    AclGrantRecord,
    AddendumPublishRequest,
    AddendumTimelineService,
    RevisionConflictError,
    TenderClauseRecord,
    TimelineWindowConflictError,
)
from tender_rag_vault.core import TenderWalDatabase


class TestAddendumTimelineDb(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "timeline.db"
        self.db = TenderWalDatabase(self.db_path)
        self.svc = AddendumTimelineService(self.db)
        self.base_clause = TenderClauseRecord(
            clause_id="CL-A-01-V1",
            lot_code="LOT-A",
            security_level="BIDDER_ONLY",
            boq_code="010401001001",
            chapter_ref="第三章 4.2.1",
            revision_no=1,
            effective_from="2026-05-01T00:00:00Z",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="标段LOT-A主材价差风险幅度为±5%。",
        )
        self.svc.upsert_clauses([self.base_clause])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sqlite_wal_mode_and_version_token_propagation(self) -> None:
        """确认 SQLite WAL 持久化开启且补遗提交后版本令牌与策略哈希同步推进。"""
        self.assertEqual(self.db.journal_mode(), "wal")
        before = self.svc.current_version_token()
        replacement = TenderClauseRecord(
            clause_id="CL-A-01-V2",
            lot_code="LOT-A",
            security_level="BIDDER_ONLY",
            boq_code="010401001001",
            chapter_ref="补遗1号 4.2.1",
            revision_no=2,
            effective_from="2026-05-20T00:00:00Z",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="标段LOT-A主材价差风险幅度调整为±3%。",
        )
        receipt = self.svc.publish_addendum(
            AddendumPublishRequest(
                addendum_id="ADD-001",
                project_code="GZ-L18",
                lot_code="LOT-A",
                expected_edition_no=before.edition_no,
                effective_from="2026-05-20T00:00:00Z",
                bid_opening_deadline="2026-06-15T09:30:00Z",
                supersedes_clause_ids=("CL-A-01-V1",),
                replacement_clauses=(replacement,),
                notes="收窄风险幅度",
            )
        )
        after = self.svc.current_version_token()
        self.assertEqual(receipt.new_edition_no, before.edition_no + 1)
        self.assertEqual(after.edition_no, receipt.new_edition_no)
        self.assertNotEqual(after.policy_hash, before.policy_hash)

        old_rec = self.svc.get_clause("CL-A-01-V1")
        assert old_rec is not None
        self.assertEqual(old_rec.status, "SUPERSEDED")
        self.assertEqual(old_rec.superseded_by, "CL-A-01-V2")
        self.assertEqual(old_rec.effective_until, "2026-05-20T00:00:00Z")

    def test_optimistic_lock_rejects_stale_edition_writer(self) -> None:
        """并发陈旧版本号写入补遗时触发乐观锁冲突并保持数据库未污染。"""
        token = self.svc.current_version_token()
        stale_edition = token.edition_no - 1
        rep = TenderClauseRecord(
            clause_id="CL-A-01-STALE",
            lot_code="LOT-A",
            security_level="BIDDER_ONLY",
            boq_code="010401001001",
            chapter_ref="过期并发补遗",
            revision_no=2,
            effective_from="2026-05-22T00:00:00Z",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="并发冲突补遗不应落盘。",
        )
        with self.assertRaises(RevisionConflictError) as ctx:
            self.svc.publish_addendum(
                AddendumPublishRequest(
                    addendum_id="ADD-STALE",
                    project_code="GZ-L18",
                    lot_code="LOT-A",
                    expected_edition_no=stale_edition,
                    effective_from="2026-05-22T00:00:00Z",
                    bid_opening_deadline="2026-06-15T09:30:00Z",
                    supersedes_clause_ids=("CL-A-01-V1",),
                    replacement_clauses=(rep,),
                )
            )
        self.assertEqual(ctx.exception.expected_edition, stale_edition)
        self.assertEqual(ctx.exception.actual_edition, token.edition_no)
        self.assertIsNone(self.svc.get_clause("CL-A-01-STALE"))

    def test_temporal_inversion_and_post_deadline_blocked(self) -> None:
        """补遗生效时点早于旧条款或晚于开标截止时点时拒绝提交。"""
        token = self.svc.current_version_token()
        with self.assertRaises(TimelineWindowConflictError):
            self.svc.publish_addendum(
                AddendumPublishRequest(
                    addendum_id="ADD-INVERTED",
                    project_code="GZ-L18",
                    lot_code="LOT-A",
                    expected_edition_no=token.edition_no,
                    effective_from="2026-04-01T00:00:00Z",
                    bid_opening_deadline="2026-06-15T09:30:00Z",
                    supersedes_clause_ids=("CL-A-01-V1",),
                    replacement_clauses=(),
                )
            )

        with self.assertRaises(TimelineWindowConflictError):
            self.svc.publish_addendum(
                AddendumPublishRequest(
                    addendum_id="ADD-AFTER-OPENING",
                    project_code="GZ-L18",
                    lot_code="LOT-A",
                    expected_edition_no=token.edition_no,
                    effective_from="2026-06-20T00:00:00Z",
                    bid_opening_deadline="2026-06-15T09:30:00Z",
                    supersedes_clause_ids=("CL-A-01-V1",),
                    replacement_clauses=(),
                )
            )

    def test_self_cycle_supersession_rejected(self) -> None:
        """自环替代链在写入阶段被拦截。"""
        token = self.svc.current_version_token()
        cyclic = TenderClauseRecord(
            clause_id="CL-A-01-V1",
            lot_code="LOT-A",
            security_level="BIDDER_ONLY",
            boq_code="010401001001",
            chapter_ref="自环测试",
            revision_no=2,
            effective_from="2026-05-20T00:00:00Z",
            effective_until=None,
            superseded_by="CL-A-01-V1",
            status="ACTIVE",
            raw_text="自环条款。",
        )
        with self.assertRaises(TimelineWindowConflictError):
            self.svc.publish_addendum(
                AddendumPublishRequest(
                    addendum_id="ADD-CYCLE",
                    project_code="GZ-L18",
                    lot_code="LOT-A",
                    expected_edition_no=token.edition_no,
                    effective_from="2026-05-20T00:00:00Z",
                    bid_opening_deadline="2026-06-15T09:30:00Z",
                    supersedes_clause_ids=("CL-A-01-V1",),
                    replacement_clauses=(cyclic,),
                )
            )

    def test_policy_update_changes_config_hash(self) -> None:
        """检索或安全策略更新后配置哈希变化，驱动下游缓存失效。"""
        before = self.svc.current_version_token()
        after = self.svc.update_policy({"retrieval": {"rrf_k": 30, "semantic_weight": 0.65}})
        self.assertEqual(after.edition_no, before.edition_no + 1)
        self.assertNotEqual(after.policy_hash, before.policy_hash)
        self.assertEqual(after.policy["retrieval"]["rrf_k"], 30)

    def test_acl_grant_optimistic_lock_conflict(self) -> None:
        token = self.svc.current_version_token()
        self.svc.upsert_acl_grant(
            AclGrantRecord("G1", "eng_a", "造价员", ("LOT-A",), "BIDDER_ONLY"),
            expected_acl_edition=token.acl_edition_no,
        )
        with self.assertRaises(RevisionConflictError):
            self.svc.upsert_acl_grant(
                AclGrantRecord("G1", "eng_a", "造价员", ("LOT-A",), "SECRET_RESERVE"),
                expected_acl_edition=token.acl_edition_no,
            )

    def test_cross_lot_supersession_rejected(self) -> None:
        token = self.svc.current_version_token()
        with self.assertRaises(TimelineWindowConflictError):
            self.svc.publish_addendum(
                AddendumPublishRequest(
                    addendum_id="ADD-CROSSLOT",
                    project_code="GZ-L18",
                    lot_code="LOT-B",
                    expected_edition_no=token.edition_no,
                    effective_from="2026-05-20T00:00:00Z",
                    bid_opening_deadline="2026-06-15T09:30:00Z",
                    supersedes_clause_ids=("CL-A-01-V1",),
                    replacement_clauses=(),
                )
            )


if __name__ == "__main__":
    unittest.main()
