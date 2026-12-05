"""M1 核心解析引擎：原文字符级 Offset 映射、标段/清单抽取与多轮指代补全。"""

from __future__ import annotations

import re
import unicodedata

from .contracts import ClauseSegment, DialogTurn, NormalizedTextMapping, ResolvedBidQuery

ZERO_WIDTH_CHARS = frozenset({"\u200b", "\u200c", "\u200d", "\ufeff", "\u2060", "\u00ad"})
LOT_CODE_PATTERN = re.compile(r"(?<![A-Za-z0-9])LOT[-_ ]?([A-Z0-9]{1,6})(?![A-Za-z0-9])", re.IGNORECASE)
CN_LOT_PATTERN = re.compile(r"(?<![A-Za-z0-9])([A-Z0-9]{1,4})\s*标段|标段\s*([A-Z0-9]{1,4})(?![A-Za-z0-9])", re.IGNORECASE)
BOQ_CODE_PATTERN = re.compile(r"(?<!\d)(\d{9,12})(?!\d)")
SENTENCE_BOUNDARY_RE = re.compile(r"[。；;！？!\n]+")
ASCII_WORD_RE = re.compile(r"[a-z0-9][a-z0-9._%-]*")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

LOT_PRONOUNS = ("该标段", "前述标段", "上述标段", "这个标段", "此标段", "本标段")
BOQ_PRONOUNS = ("该清单", "前述清单", "这个清单项", "该清单项", "上述清单", "此清单")
TOPIC_PRONOUNS = ("这个比例", "该比例", "前述规定", "最新规定", "上述系数", "这个条款")

ENGINEERING_TOPICS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("主材价差调整", ("调差", "价差", "主材", "波动", "信息价", "钢筋", "混凝土")),
    ("履约担保", ("保函", "担保", "履约", "保证金")),
    ("工程量偏差", ("工程量", "偏差", "漏项", "综合单价", "重新组价")),
    ("评标底价与控制价", ("底价", "标底", "控制价", "拦标价", "限价", "基准系数", "异常低价")),
    ("暂列金额", ("暂列金额", "预留金", "补充协议")),
    ("质保与涂装", ("质保", "质保金", "涂装", "防腐", "钢箱梁", "尾款")),
    ("施工便道补贴", ("便道", "补贴", "临时施工")),
)


def build_origin_mapping(raw_text: str) -> NormalizedTextMapping:
    """执行 NFKC + 去零宽 + CRLF/全角空白归一，并保留逐字符原文 [start, end) 映射。"""
    if not raw_text:
        return NormalizedTextMapping(raw_text="", normalized_text="", char_spans=())

    norm_chars: list[str] = []
    spans: list[tuple[int, int]] = []
    dropped_zw = 0
    collapsed_ws = 0

    idx = 0
    length = len(raw_text)
    pending_ws_start: int | None = None
    pending_ws_end: int = 0

    while idx < length:
        ch = raw_text[idx]
        if ch in ZERO_WIDTH_CHARS:
            dropped_zw += 1
            idx += 1
            continue

        if ch == "\r" and idx + 1 < length and raw_text[idx + 1] == "\n":
            step_end = idx + 2
            is_space = True
        else:
            step_end = idx + 1
            is_space = ch.isspace() or ch == "\u3000"

        if is_space:
            if pending_ws_start is None:
                pending_ws_start = idx
            else:
                collapsed_ws += 1
            pending_ws_end = step_end
            idx = step_end
            continue

        if pending_ws_start is not None:
            if norm_chars:
                norm_chars.append(" ")
                spans.append((pending_ws_start, pending_ws_end))
            else:
                collapsed_ws += 1
            pending_ws_start = None

        nfkc_piece = unicodedata.normalize("NFKC", ch)
        if not nfkc_piece:
            idx = step_end
            continue
        for mapped_ch in nfkc_piece:
            if mapped_ch.isspace():
                if norm_chars and norm_chars[-1] != " ":
                    norm_chars.append(" ")
                    spans.append((idx, step_end))
                else:
                    collapsed_ws += 1
            else:
                norm_chars.append(mapped_ch)
                spans.append((idx, step_end))
        idx = step_end

    if pending_ws_start is not None:
        collapsed_ws += 1

    return NormalizedTextMapping(
        raw_text=raw_text,
        normalized_text="".join(norm_chars),
        char_spans=tuple(spans),
        dropped_zero_width_count=dropped_zw,
        collapsed_whitespace_count=collapsed_ws,
    )


def extract_lot_codes(normalized_text: str) -> tuple[str, ...]:
    found: list[str] = []
    for match in LOT_CODE_PATTERN.finditer(normalized_text):
        code = f"LOT-{match.group(1).upper()}"
        if code not in found:
            found.append(code)
    for match in CN_LOT_PATTERN.finditer(normalized_text):
        token = (match.group(1) or match.group(2) or "").upper()
        if token and not token.startswith("LOT"):
            code = f"LOT-{token}"
            if code not in found:
                found.append(code)
    return tuple(found)


def extract_boq_codes(normalized_text: str) -> tuple[str, ...]:
    found: list[str] = []
    for match in BOQ_CODE_PATTERN.finditer(normalized_text):
        code = match.group(0)
        if code not in found:
            found.append(code)
    return tuple(found)


def extract_topics(normalized_text: str) -> tuple[str, ...]:
    hits: list[str] = []
    for topic_name, keywords in ENGINEERING_TOPICS:
        if any(kw in normalized_text for kw in keywords):
            hits.append(topic_name)
    return tuple(hits)


def tokenize_engineering_text(normalized_text: str) -> tuple[str, ...]:
    """抽取适用于招投标规范检索的字母数字词元与中文双字切分。"""
    lowered = normalized_text.lower()
    tokens: list[str] = []
    for match in ASCII_WORD_RE.finditer(lowered):
        tok = match.group(0)
        if tok:
            tokens.append(tok)
    for match in CJK_RUN_RE.finditer(lowered):
        run = match.group(0)
        if len(run) == 1:
            tokens.append(run)
        else:
            for pos in range(len(run) - 1):
                tokens.append(run[pos : pos + 2])
            if len(run) >= 3:
                for pos in range(len(run) - 2):
                    tokens.append(run[pos : pos + 3])
    return tuple(tokens)


def segment_clause_with_offsets(raw_text: str) -> list[ClauseSegment]:
    """按条款句界切分，并将每个句段映射回原文字符级区间。"""
    mapping = build_origin_mapping(raw_text)
    norm_text = mapping.normalized_text
    if not norm_text:
        return []

    segments: list[ClauseSegment] = []
    cursor = 0
    for match in SENTENCE_BOUNDARY_RE.finditer(norm_text):
        seg_end = match.end()
        _append_segment(mapping, segments, cursor, seg_end)
        cursor = seg_end
    if cursor < len(norm_text):
        _append_segment(mapping, segments, cursor, len(norm_text))
    return segments


def _append_segment(
    mapping: NormalizedTextMapping,
    segments: list[ClauseSegment],
    raw_start: int,
    raw_end: int,
) -> None:
    norm = mapping.normalized_text
    left = raw_start
    right = raw_end
    while left < right and norm[left].isspace():
        left += 1
    while right > left and norm[right - 1].isspace():
        right -= 1
    if left >= right:
        return
    seg_norm = norm[left:right]
    orig_start, orig_end = mapping.map_range_to_raw(left, right)
    raw_excerpt = mapping.raw_text[orig_start:orig_end]
    segments.append(
        ClauseSegment(
            segment_index=len(segments),
            normalized_text=seg_norm,
            raw_excerpt=raw_excerpt,
            orig_start=orig_start,
            orig_end=orig_end,
            lot_codes=extract_lot_codes(seg_norm),
            boq_codes=extract_boq_codes(seg_norm),
        )
    )


def resolve_dialog_query(
    current_query: str,
    history: list[str] | tuple[str, ...] = (),
    explicit_lot_code: str | None = None,
) -> ResolvedBidQuery:
    """结合历史评标追问补全省略的标段、清单编码与业务主题。"""
    current_mapping = build_origin_mapping(current_query)
    norm_current = current_mapping.normalized_text
    turns = tuple(
        DialogTurn(turn_index=i, utterance=build_origin_mapping(msg).normalized_text)
        for i, msg in enumerate(history)
        if msg and msg.strip()
    )

    cur_lots = extract_lot_codes(norm_current)
    cur_boqs = extract_boq_codes(norm_current)
    cur_topics = extract_topics(norm_current)

    resolved_lot = cur_lots[0] if cur_lots else None
    resolved_boqs = list(cur_boqs)
    resolved_topics = list(cur_topics)
    inherited_turn: int | None = None
    coref_applied = False

    needs_lot = resolved_lot is None and (
        any(p in norm_current for p in LOT_PRONOUNS) or bool(turns)
    )
    needs_boq = not resolved_boqs and (
        any(p in norm_current for p in BOQ_PRONOUNS) or any(p in norm_current for p in TOPIC_PRONOUNS)
    )
    needs_topic = not resolved_topics and any(p in norm_current for p in TOPIC_PRONOUNS)

    for turn in reversed(turns):
        if needs_lot and resolved_lot is None:
            hist_lots = extract_lot_codes(turn.utterance)
            if hist_lots:
                resolved_lot = hist_lots[0]
                inherited_turn = turn.turn_index
                coref_applied = True
        if needs_boq and not resolved_boqs:
            hist_boqs = extract_boq_codes(turn.utterance)
            if hist_boqs:
                resolved_boqs.extend(hist_boqs)
                if inherited_turn is None:
                    inherited_turn = turn.turn_index
                coref_applied = True
        if needs_topic and not resolved_topics:
            hist_topics = extract_topics(turn.utterance)
            if hist_topics:
                resolved_topics.extend(hist_topics)
                if inherited_turn is None:
                    inherited_turn = turn.turn_index
                coref_applied = True

    if resolved_lot is None and explicit_lot_code:
        resolved_lot = explicit_lot_code.strip().upper()

    resolved_text = norm_current
    if norm_current:
        prefixes: list[str] = []
        if resolved_lot and resolved_lot not in norm_current.upper():
            prefixes.append(f"标段{resolved_lot}")
        for boq in resolved_boqs:
            if boq not in norm_current:
                prefixes.append(f"清单{boq}")
        for topic in resolved_topics:
            if topic not in norm_current and coref_applied:
                prefixes.append(topic)
        if prefixes:
            resolved_text = " ".join(prefixes) + " " + norm_current
            coref_applied = True

    tokens = tokenize_engineering_text(resolved_text) if resolved_text else ()
    return ResolvedBidQuery(
        raw_query=current_query,
        normalized_query=norm_current,
        resolved_query=resolved_text,
        detected_lot_code=resolved_lot,
        detected_boq_codes=tuple(dict.fromkeys(resolved_boqs)),
        detected_topics=tuple(dict.fromkeys(resolved_topics)),
        coreference_applied=coref_applied,
        inherited_from_turn=inherited_turn,
        query_tokens=tokens,
        mapping=current_mapping,
        history_turns=turns,
    )
