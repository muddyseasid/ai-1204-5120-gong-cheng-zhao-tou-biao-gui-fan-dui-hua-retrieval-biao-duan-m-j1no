"""M4 双路 RRF 检索、数值稳定归一、空授权集安全与缓存失效单元测试（含 , , , ）。"""

from __future__ import annotations

import math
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
from tender_rag_vault.clause_dual_retriever.contracts import (
    EMPTY_REASON_AUTHORIZED_SET,
    EMPTY_REASON_QUERY,
)
from tender_rag_vault.clause_dual_retriever.hybrid_ranker import (
    safe_cosine_similarity,
    safe_minmax_normalize,
    stable_softmax,
)
from tender_rag_vault.core import TenderWalDatabase
from tender_rag_vault.lot_secret_acl_gate import LotSecretAclGateService


class TestClauseDualRetriever(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = TenderWalDatabase(Path(self._tmp.name) / "retriever.db")
        self.timeline = AddendumTimelineService(self.db)
        self.timeline.upsert_clauses(
            [
                TenderClauseRecord(
                    clause_id="CL-PRICE-ADJ",
                    lot_code="LOT-A",
                    security_level="BIDDER_ONLY",
                    boq_code="010401001001",
                    chapter_ref="主材价格波动风险调整",
                    revision_no=2,
                    effective_from="2026-05-20T00:00:00Z",
                    effective_until=None,
                    superseded_by=None,
                    status="ACTIVE",
                    raw_text="标段LOT-A清单010401001001盾构管片钢筋主材价格波动风险幅度为±3%，超过部分按信息价调差。",
                ),
                TenderClauseRecord(
                    clause_id="CL-BOND",
                    lot_code="LOT-A",
                    security_level="PUBLIC",
                    boq_code="010402003001",
                    chapter_ref="履约担保",
                    revision_no=1,
                    effective_from="2026-05-01T00:00:00Z",
                    effective_until=None,
                    superseded_by=None,
                    status="ACTIVE",
                    raw_text="标段LOT-A中标人须提交中标合同价10%不可撤销银行履约保函，有效期至竣工验收合格后28日。",
                ),
                TenderClauseRecord(
                    clause_id="CL-BOQ-DEV",
                    lot_code="LOT-A",
                    security_level="BIDDER_ONLY",
                    boq_code="010403004001",
                    chapter_ref="工程量清单偏差",
                    revision_no=1,
                    effective_from="2026-05-01T00:00:00Z",
                    effective_until=None,
                    superseded_by=None,
                    status="ACTIVE",
                    raw_text="标段LOT-A实际工程量偏差超过±15%时，超出部分综合单价按招标控制价下浮5%重新组价。",
                ),
            ]
        )
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G-A", "eng_a", "标段A造价师", ("LOT-A",), "BIDDER_ONLY")
        )
        self.timeline.upsert_acl_grant(
            AclGrantRecord("G-EMPTY", "revoked_eng", "撤权造价师", (), "PUBLIC")
        )
        self.normalizer = BidDialogNormalizerService()
        self.acl = LotSecretAclGateService(self.timeline)
        self.retriever = ClauseDualRetrieverService(self.normalizer)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_numerical_stability_zero_variance_nan_inf_and_zero_vectors(self) -> None:
        """全等零方差、NaN/Inf、超大数 1e308 与零范数向量均返回有限稳定结果。"""
        self.assertEqual(safe_minmax_normalize([5.0, 5.0, 5.0]), [0.0, 0.0, 0.0])
        normed = safe_minmax_normalize([float("nan"), 1.0, float("inf"), 3.0])
        self.assertTrue(all(math.isfinite(x) for x in normed))

        probs = stable_softmax([1e300, 1e300 - 1.0, float("-inf")])
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=6)

        self.assertEqual(safe_cosine_similarity([0.0, 0.0, 0.0], [1.0, 2.0, 3.0]), 0.0)
        self.assertAlmostEqual(
            safe_cosine_similarity([float("nan"), 1.0], [1.0, 1.0]),
            math.sqrt(0.5),
            places=6,
        )

    def test_rrf_fuses_bm25_and_semantic_synonym_without_scale_domination(self) -> None:
        """同义工程表述借助语义通道 + RRF 秩融合准确召回主材价差条款且分值有界。"""
        token = self.timeline.current_version_token()
        acl_dec = self.acl.filter_for_principal("eng_a", "LOT-A", version_token=token)
        # 使用"价差调差/钢筋"等语义近义问法
        q = self.normalizer.resolve_query("请问钢筋主材价差调差信息价如何执行？", explicit_lot_code="LOT-A")
        outcome = self.retriever.retrieve(q, acl_dec, token, top_k=3)
        self.assertIsNone(outcome.empty_reason)
        self.assertGreater(len(outcome.hits), 0)
        self.assertEqual(outcome.hits[0].clause.clause_id, "CL-PRICE-ADJ")
        self.assertTrue(all(math.isfinite(h.rrf_score) and 0.0 < h.rrf_score < 1.0 for h in outcome.hits))
        self.assertAlmostEqual(sum(h.softmax_prob for h in outcome.hits), 1.0, delta=0.5)

    def test_empty_authorized_set_fails_closed_without_corpus_fallback(self) -> None:
        """空授权集合时严格返回空命中与 EMPTY_AUTHORIZED_SET，不回退全库且不除零。"""
        token = self.timeline.current_version_token()
        acl_dec = self.acl.filter_for_principal("revoked_eng", "LOT-A", version_token=token)
        self.assertTrue(acl_dec.denied_entirely)
        q = self.normalizer.resolve_query("标段LOT-A主材价差调差比例是多少？")
        outcome = self.retriever.retrieve(q, acl_dec, token)
        self.assertEqual(outcome.hits, ())
        self.assertEqual(outcome.authorized_pool_size, 0)
        self.assertEqual(outcome.empty_reason, EMPTY_REASON_AUTHORIZED_SET)

    def test_blank_query_returns_empty_query_reason(self) -> None:
        """空白或纯不可见字符查询安全返回空命中与 EMPTY_QUERY。"""
        token = self.timeline.current_version_token()
        acl_dec = self.acl.filter_for_principal("eng_a", "LOT-A", version_token=token)
        q = self.normalizer.resolve_query("   \u3000\u200b ")
        outcome = self.retriever.retrieve(q, acl_dec, token)
        self.assertEqual(outcome.hits, ())
        self.assertEqual(outcome.empty_reason, EMPTY_REASON_QUERY)

    def test_cache_hits_same_policy_hash_and_evicts_on_policy_change(self) -> None:
        """相同 policy_hash 命中索引缓存，策略或版本变更后旧缓存自动淘汰重建。"""
        token1 = self.timeline.current_version_token()
        acl1 = self.acl.filter_for_principal("eng_a", "LOT-A", version_token=token1)
        q = self.normalizer.resolve_query("履约保函有效期多久？", explicit_lot_code="LOT-A")

        first = self.retriever.retrieve(q, acl1, token1)
        second = self.retriever.retrieve(q, acl1, token1)
        self.assertFalse(first.telemetry.cache_hit)
        self.assertTrue(second.telemetry.cache_hit)
        self.assertEqual(second.telemetry.evictions, 0)

        token2 = self.timeline.update_policy({"retrieval": {"rrf_k": 25, "bm25_weight": 0.4, "semantic_weight": 0.6}})
        acl2 = self.acl.filter_for_principal("eng_a", "LOT-A", version_token=token2)
        third = self.retriever.retrieve(q, acl2, token2)
        self.assertFalse(third.telemetry.cache_hit)
        self.assertGreaterEqual(third.telemetry.evictions, 1)
        self.assertEqual(third.policy_hash, token2.policy_hash)

    def test_top_k_respected_and_deterministic_ordering(self) -> None:
        token = self.timeline.current_version_token()
        acl_dec = self.acl.filter_for_principal("eng_a", "LOT-A", version_token=token)
        q = self.normalizer.resolve_query("标段LOT-A工程量清单综合单价偏差组价规则")
        out1 = self.retriever.retrieve(q, acl_dec, token, top_k=2)
        out2 = self.retriever.retrieve(q, acl_dec, token, top_k=2)
        self.assertLessEqual(len(out1.hits), 2)
        self.assertEqual(
            [h.clause.clause_id for h in out1.hits],
            [h.clause.clause_id for h in out2.hits],
        )
        self.assertEqual(out1.hits[0].clause.clause_id, "CL-BOQ-DEV")

    def test_boq_exact_code_boosts_target_clause(self) -> None:
        token = self.timeline.current_version_token()
        acl_dec = self.acl.filter_for_principal("eng_a", "LOT-A", version_token=token)
        q = self.normalizer.resolve_query("核查清单010402003001对应条款", explicit_lot_code="LOT-A")
        out = self.retriever.retrieve(q, acl_dec, token, top_k=2)
        self.assertGreater(len(out.hits), 0)
        self.assertEqual(out.hits[0].clause.clause_id, "CL-BOND")


if __name__ == "__main__":
    unittest.main()
