"""M1 造价师多轮评标追问解析与原文字符级偏移映射单元测试（含 ）。"""

from __future__ import annotations

import unittest

from tender_rag_vault.bid_dialog_normalizer import BidDialogNormalizerService


class TestBidDialogNormalizer(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = BidDialogNormalizerService()

    def test_fullwidth_zero_width_crlf_offset_roundtrip(self) -> None:
        """全角字符、零宽字符、全角空格与 CRLF 归一化后仍能精确还原原文切片。"""
        raw = "　ＬＯＴ－Ａ　清单０１０５０１００２００１\r\n钢箱梁防腐涂装\u200b质保期延至５年，质保金比例下调为３％。"
        mapping = self.svc.normalize_with_origin_map(raw)
        self.assertGreater(mapping.dropped_zero_width_count, 0)
        self.assertIn("LOT-A", mapping.normalized_text)
        self.assertIn("010501002001", mapping.normalized_text)

        located = self.svc.locate_normalized_excerpt_in_raw(raw, "质保期延至5年")
        self.assertIsNotNone(located)
        orig_start, orig_end, raw_slice = located  # type: ignore[misc]
        self.assertEqual(raw[orig_start:orig_end], raw_slice)
        self.assertEqual(raw_slice, "质保期延至５年")
        self.assertTrue(self.svc.verify_raw_span(raw, orig_start, orig_end, raw_slice))

    def test_clause_segmentation_preserves_exact_raw_slices(self) -> None:
        """含换行和零宽字符的多句招标条款切分后每句偏移与原文逐字对齐。"""
        raw = "第一条　ＬＯＴ－Ａ主材\u200b价差风险幅度为±３％；\r\n第二条   超出部分按信息价调差。"
        segments = self.svc.segment_clause(raw)
        self.assertEqual(len(segments), 2)
        for seg in segments:
            self.assertEqual(raw[seg.orig_start : seg.orig_end], seg.raw_excerpt)
            self.assertTrue(
                self.svc.verify_raw_span(raw, seg.orig_start, seg.orig_end, seg.raw_excerpt)
            )
        self.assertIn("LOT-A", segments[0].lot_codes)

    def test_multiturn_coreference_inherits_lot_boq_and_topic(self) -> None:
        history = [
            "请核对标段LOT-A清单项010401001001盾构管片钢筋主材价差调整规则。",
            "那这个清单项在补遗之后怎么算？",
        ]
        resolved = self.svc.resolve_query(
            current_query="前述标段该清单的这个比例最新规定是什么？",
            history=history,
        )
        self.assertTrue(resolved.coreference_applied)
        self.assertEqual(resolved.detected_lot_code, "LOT-A")
        self.assertIn("010401001001", resolved.detected_boq_codes)
        self.assertIn("主材价差调整", resolved.detected_topics)
        self.assertIn("LOT-A", resolved.resolved_query)
        self.assertIn("010401001001", resolved.resolved_query)

    def test_explicit_lot_code_fallback_when_dialog_omits_lot(self) -> None:
        resolved = self.svc.resolve_query(
            current_query="履约保函有效期到什么时候？",
            history=[],
            explicit_lot_code="lot-b",
        )
        self.assertEqual(resolved.detected_lot_code, "LOT-B")
        self.assertIn("履约担保", resolved.detected_topics)
        self.assertGreater(len(resolved.query_tokens), 0)

    def test_chinese_lot_expression_extraction(self) -> None:
        resolved = self.svc.resolve_query("B标段机电清单030402008001工程量偏差如何重新组价？")
        self.assertEqual(resolved.detected_lot_code, "LOT-B")
        self.assertEqual(resolved.detected_boq_codes, ("030402008001",))
        self.assertIn("工程量偏差", resolved.detected_topics)

    def test_blank_and_invisible_query_returns_empty_tokens(self) -> None:
        resolved = self.svc.resolve_query("  \u3000\u200b\r\n  ", history=[])
        self.assertEqual(resolved.normalized_query, "")
        self.assertEqual(resolved.resolved_query, "")
        self.assertEqual(resolved.query_tokens, ())

    def test_verify_raw_span_rejects_out_of_bounds_and_tampered_excerpt(self) -> None:
        raw = "标段LOT-A中标合同价10%履约保函。"
        self.assertFalse(self.svc.verify_raw_span(raw, -1, 5, "标段LOT"))
        self.assertFalse(self.svc.verify_raw_span(raw, 0, len(raw) + 5, raw))
        self.assertFalse(self.svc.verify_raw_span(raw, 0, 5, "篡改文本!"))
        self.assertIsNone(self.svc.locate_normalized_excerpt_in_raw(raw, "不存在的条款片段"))


if __name__ == "__main__":
    unittest.main()
