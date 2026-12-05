"""M5 按开标时点屏蔽失效或未生效招标条款单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tender_rag_vault.addendum_timeline_db import (
    AddendumTimelineService,
    TenderClauseRecord,
)
from tender_rag_vault.core import TenderWalDatabase
from tender_rag_vault.expired_term_shield import ExpiredTermShieldService
from tender_rag_vault.expired_term_shield.contracts import (
    REASON_CYCLE_DETECTED,
    REASON_INVALID_TIMESTAMP,
    REASON_NOT_YET_EFFECTIVE,
    REASON_REVOKED,
    REASON_SUPERSEDED,
    REASON_VALID,
)


class TestExpiredTermShield(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = TenderWalDatabase(Path(self._tmp.name) / "shield.db")
        self.timeline = AddendumTimelineService(self.db)
        self.clauses = [
            TenderClauseRecord(
                clause_id="CL-01-V1",
                lot_code="LOT-A",
                security_level="BIDDER_ONLY",
                boq_code="010401001001",
                chapter_ref="原版调差",
                revision_no=1,
                effective_from="2026-05-01T00:00:00Z",
                effective_until="2026-05-20T00:00:00Z",
                superseded_by="CL-01-V2",
                status="SUPERSEDED",
                raw_text="原版调差±5%。",
            ),
            TenderClauseRecord(
                clause_id="CL-01-V2",
                lot_code="LOT-A",
                security_level="BIDDER_ONLY",
                boq_code="010401001001",
                chapter_ref="补遗1号调差",
                revision_no=2,
                effective_from="2026-05-20T00:00:00Z",
                effective_until="2026-06-05T00:00:00Z",
                superseded_by="CL-01-V3",
                status="SUPERSEDED",
                raw_text="补遗1号调差±3%。",
            ),
            TenderClauseRecord(
                clause_id="CL-01-V3",
                lot_code="LOT-A",
                security_level="BIDDER_ONLY",
                boq_code="010401001001",
                chapter_ref="补遗2号调差",
                revision_no=3,
                effective_from="2026-06-05T00:00:00Z",
                effective_until=None,
                superseded_by=None,
                status="ACTIVE",
                raw_text="补遗2号调差±2.5%。",
            ),
            TenderClauseRecord(
                clause_id="CL-02-FUTURE",
                lot_code="LOT-A",
                security_level="PUBLIC",
                boq_code="010401005002",
                chapter_ref="未来生效暂列金",
                revision_no=1,
                effective_from="2026-07-01T00:00:00Z",
                effective_until=None,
                superseded_by=None,
                status="ACTIVE",
                raw_text="2026年7月起生效条款。",
            ),
            TenderClauseRecord(
                clause_id="CL-03-REVOKED",
                lot_code="LOT-A",
                security_level="PUBLIC",
                boq_code="010509001001",
                chapter_ref="已废止便道补贴",
                revision_no=1,
                effective_from="2026-04-01T00:00:00Z",
                effective_until="2026-05-10T00:00:00Z",
                superseded_by=None,
                status="REVOKED",
                raw_text="已废止条款。",
            ),
        ]
        self.timeline.upsert_clauses(self.clauses)
        self.shield = ExpiredTermShieldService(self.timeline)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_shields_superseded_future_and_revoked_at_june_opening(self) -> None:
        report = self.shield.shield_candidates(self.clauses, bid_opening_time="2026-06-15T09:30:00Z")
        self.assertEqual(report.valid_clause_ids(), ("CL-01-V3",))
        reasons = {v.clause_id: v.reason for v in report.blocked_verdicts}
        self.assertEqual(reasons["CL-01-V1"], REASON_SUPERSEDED)
        self.assertEqual(reasons["CL-01-V2"], REASON_SUPERSEDED)
        self.assertEqual(reasons["CL-02-FUTURE"], REASON_NOT_YET_EFFECTIVE)
        self.assertEqual(reasons["CL-03-REVOKED"], REASON_REVOKED)

    def test_earlier_bid_opening_respects_historical_governing_revision(self) -> None:
        """在 2026-05-25 开标时，CL-01-V2 尚未被 6月5日生效的 V3 替代，应视为当时有效。"""
        report = self.shield.shield_candidates(self.clauses, bid_opening_time="2026-05-25T09:30:00Z")
        self.assertEqual(report.valid_clause_ids(), ("CL-01-V2",))
        v3_verdict = next(v for v in report.blocked_verdicts if v.clause_id == "CL-01-V3")
        self.assertEqual(v3_verdict.reason, REASON_NOT_YET_EFFECTIVE)

    def test_multi_hop_supersession_chain_resolves_terminal_replacement(self) -> None:
        rep = self.shield.find_active_replacement("CL-01-V1", "2026-06-15T09:30:00Z")
        self.assertEqual(rep, "CL-01-V3")
        verdict = self.shield.inspect_clause("CL-01-V1", "2026-06-15T09:30:00Z")
        assert verdict is not None
        self.assertEqual(verdict.replacement_clause_id, "CL-01-V3")
        self.assertEqual(verdict.supersession_chain, ("CL-01-V1", "CL-01-V2", "CL-01-V3"))

    def test_invalid_timestamp_fails_closed(self) -> None:
        bad = TenderClauseRecord(
            clause_id="CL-BAD-TS",
            lot_code="LOT-A",
            security_level="PUBLIC",
            boq_code="010401001001",
            chapter_ref="脏时间",
            revision_no=1,
            effective_from="NOT-A-DATE",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="无法解析生效时间的条款。",
        )
        report = self.shield.shield_candidates([bad], bid_opening_time="2026-06-15T09:30:00Z")
        self.assertEqual(report.valid_clauses, ())
        self.assertEqual(report.blocked_verdicts[0].reason, REASON_INVALID_TIMESTAMP)

    def test_supersession_cycle_fails_closed(self) -> None:
        c1 = TenderClauseRecord(
            clause_id="CYC-1",
            lot_code="LOT-A",
            security_level="PUBLIC",
            boq_code="010401001001",
            chapter_ref="环1",
            revision_no=1,
            effective_from="2026-05-01T00:00:00Z",
            effective_until=None,
            superseded_by="CYC-2",
            status="SUPERSEDED",
            raw_text="环1",
        )
        c2 = TenderClauseRecord(
            clause_id="CYC-2",
            lot_code="LOT-A",
            security_level="PUBLIC",
            boq_code="010401001001",
            chapter_ref="环2",
            revision_no=2,
            effective_from="2026-05-02T00:00:00Z",
            effective_until=None,
            superseded_by="CYC-1",
            status="SUPERSEDED",
            raw_text="环2",
        )
        report = self.shield.shield_candidates([c1, c2], bid_opening_time="2026-06-15T09:30:00Z")
        self.assertEqual(report.valid_clauses, ())
        self.assertTrue(all(v.reason == REASON_CYCLE_DETECTED for v in report.blocked_verdicts))

    def test_snapshot_reloads_when_timeline_edition_changes(self) -> None:
        v1 = self.shield.inspect_clause("CL-01-V3", "2026-06-15T09:30:00Z")
        assert v1 is not None and v1.reason == REASON_VALID
        reloads_before = int(self.shield.snapshot_stats()["snapshot_reloads"] or 0)
        self.timeline.update_policy({"timeline": {"max_supersession_hops": 12}})
        self.shield.inspect_clause("CL-01-V3", "2026-06-15T09:30:00Z")
        self.assertGreater(int(self.shield.snapshot_stats()["snapshot_reloads"] or 0), reloads_before)

    def test_inspect_missing_clause_returns_none(self) -> None:
        self.assertIsNone(self.shield.inspect_clause("NO-SUCH-CLAUSE", "2026-06-15T09:30:00Z"))
        self.assertIsNone(self.shield.find_active_replacement("NO-SUCH-CLAUSE", "2026-06-15T09:30:00Z"))


if __name__ == "__main__":
    unittest.main()
