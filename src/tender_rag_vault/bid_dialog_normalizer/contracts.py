"""M1 多轮追问规范化与原文字符级偏移映射数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DialogTurn:
    """单轮造价师评标对话记录。"""

    turn_index: int
    utterance: str
    speaker: str = "cost_engineer"

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_index": self.turn_index,
            "utterance": self.utterance,
            "speaker": self.speaker,
        }


@dataclass(frozen=True)
class NormalizedTextMapping:
    """规范化文本与其在原始字符串上的逐字符区间映射表。"""

    raw_text: str
    normalized_text: str
    char_spans: tuple[tuple[int, int], ...]
    dropped_zero_width_count: int = 0
    collapsed_whitespace_count: int = 0

    def map_range_to_raw(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        """将规范化文本上的 [norm_start, norm_end) 精确还原为原文 [orig_start, orig_end)。"""
        if not self.char_spans or norm_start >= norm_end:
            return (0, 0)
        clamped_start = max(0, min(norm_start, len(self.char_spans) - 1))
        clamped_end = max(clamped_start + 1, min(norm_end, len(self.char_spans)))
        orig_start = self.char_spans[clamped_start][0]
        orig_end = self.char_spans[clamped_end - 1][1]
        return (orig_start, orig_end)

    def slice_raw(self, norm_start: int, norm_end: int) -> str:
        orig_start, orig_end = self.map_range_to_raw(norm_start, norm_end)
        return self.raw_text[orig_start:orig_end]

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_len": len(self.raw_text),
            "normalized_len": len(self.normalized_text),
            "normalized_text": self.normalized_text,
            "dropped_zero_width_count": self.dropped_zero_width_count,
            "collapsed_whitespace_count": self.collapsed_whitespace_count,
        }


@dataclass(frozen=True)
class ClauseSegment:
    """按条款句界切分后的句段及原文精确偏移。"""

    segment_index: int
    normalized_text: str
    raw_excerpt: str
    orig_start: int
    orig_end: int
    lot_codes: tuple[str, ...] = ()
    boq_codes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_index": self.segment_index,
            "normalized_text": self.normalized_text,
            "raw_excerpt": self.raw_excerpt,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "lot_codes": list(self.lot_codes),
            "boq_codes": list(self.boq_codes),
        }


@dataclass(frozen=True)
class ResolvedBidQuery:
    """指代补全与规范化后的多轮评标追问对象。"""

    raw_query: str
    normalized_query: str
    resolved_query: str
    detected_lot_code: str | None
    detected_boq_codes: tuple[str, ...]
    detected_topics: tuple[str, ...]
    coreference_applied: bool
    inherited_from_turn: int | None
    query_tokens: tuple[str, ...]
    mapping: NormalizedTextMapping
    history_turns: tuple[DialogTurn, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "resolved_query": self.resolved_query,
            "detected_lot_code": self.detected_lot_code,
            "detected_boq_codes": list(self.detected_boq_codes),
            "detected_topics": list(self.detected_topics),
            "coreference_applied": self.coreference_applied,
            "inherited_from_turn": self.inherited_from_turn,
            "query_tokens": list(self.query_tokens),
            "mapping": self.mapping.to_dict(),
        }
