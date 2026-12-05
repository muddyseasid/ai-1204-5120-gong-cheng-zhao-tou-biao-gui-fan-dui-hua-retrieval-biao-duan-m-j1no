"""M1 对外门面服务：提供多轮追问解析、条款句段切分与原文偏移核验接口。"""

from __future__ import annotations

from typing import Sequence

from .contracts import ClauseSegment, NormalizedTextMapping, ResolvedBidQuery
from .dialog_parser import (
    build_origin_mapping,
    resolve_dialog_query,
    segment_clause_with_offsets,
    tokenize_engineering_text,
)


class BidDialogNormalizerService:
    """造价师评标多轮追问规范化与原文偏移映射服务。"""

    def normalize_with_origin_map(self, raw_text: str) -> NormalizedTextMapping:
        return build_origin_mapping(raw_text)

    def resolve_query(
        self,
        current_query: str,
        history: Sequence[str] = (),
        explicit_lot_code: str | None = None,
    ) -> ResolvedBidQuery:
        return resolve_dialog_query(
            current_query=current_query,
            history=list(history),
            explicit_lot_code=explicit_lot_code,
        )

    def segment_clause(self, raw_clause_text: str) -> list[ClauseSegment]:
        return segment_clause_with_offsets(raw_clause_text)

    def tokenize(self, text: str) -> tuple[str, ...]:
        mapping = build_origin_mapping(text)
        return tokenize_engineering_text(mapping.normalized_text)

    def locate_normalized_excerpt_in_raw(
        self,
        raw_text: str,
        normalized_excerpt: str,
    ) -> tuple[int, int, str] | None:
        """在规范化文本中定位摘录并精确还原到原文字符偏移区间。"""
        mapping = build_origin_mapping(raw_text)
        target = build_origin_mapping(normalized_excerpt).normalized_text
        if not target or not mapping.normalized_text:
            return None
        pos = mapping.normalized_text.find(target)
        if pos < 0:
            return None
        orig_start, orig_end = mapping.map_range_to_raw(pos, pos + len(target))
        if orig_start >= orig_end:
            return None
        return (orig_start, orig_end, raw_text[orig_start:orig_end])

    def verify_raw_span(
        self,
        raw_text: str,
        orig_start: int,
        orig_end: int,
        expected_raw_excerpt: str,
    ) -> bool:
        """校验原文字符级偏移切片与声明摘录是否逐字节一致。"""
        if orig_start < 0 or orig_end > len(raw_text) or orig_start >= orig_end:
            return False
        return raw_text[orig_start:orig_end] == expected_raw_excerpt
