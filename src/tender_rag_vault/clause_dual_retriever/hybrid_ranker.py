"""M4 核心双路检索引擎：数值稳定归一、BM25+语义 RRF 融合与空集安全。"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from typing import Sequence

from tender_rag_vault.addendum_timeline_db.contracts import (
    TenderClauseRecord,
    VaultVersionToken,
)
from tender_rag_vault.bid_dialog_normalizer.contracts import ResolvedBidQuery
from tender_rag_vault.bid_dialog_normalizer.service import BidDialogNormalizerService

from .contracts import (
    EMPTY_REASON_AUTHORIZED_SET,
    EMPTY_REASON_NO_MATCH,
    EMPTY_REASON_QUERY,
    DualRetrievalHit,
)

# 工程造价与招投标领域语义概念通道（前 16 维固定概念投影，其余维用于词元哈希）
CONCEPT_CHANNELS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (0, ("调差", "价差", "价格波动", "主材", "信息价", "风险幅度")),
    (1, ("钢筋", "盾构", "管片", "混凝土", "钢箱梁", "钢材")),
    (2, ("保函", "履约担保", "担保", "保证金", "不可撤销", "竣工验收")),
    (3, ("底价", "标底", "控制价", "拦标价", "限价", "基准系数", "异常低价")),
    (4, ("工程量", "偏差", "漏项", "综合单价", "重新组价", "清单")),
    (5, ("暂列金额", "预留金", "补充协议", "分部分项")),
    (6, ("质保", "质保期", "质保金", "尾款", "防腐", "涂装")),
    (7, ("便道", "补贴", "临时施工", "澄清函", "废止")),
    (8, ("补遗", "修订", "最新", "有效", "调整为", "收窄")),
    (9, ("机电", "环控柜", "安装", "主设备", "单台")),
    (10, ("LOT-A", "lot-a", "标段A")),
    (11, ("LOT-B", "lot-b", "标段B")),
)


def sanitize_finite(value: float, fallback: float = 0.0) -> float:
    """剔除 NaN/Inf 非有限浮点，确保后续评分可比较。"""
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return fallback
    return float(value)


def safe_minmax_normalize(values: Sequence[float]) -> list[float]:
    """数值稳定的 Min-Max 归一化：空序列、全等零方差与极端值均不溢出且不产 NaN。"""
    if not values:
        return []
    cleaned = [sanitize_finite(v, 0.0) for v in values]
    lo = min(cleaned)
    hi = max(cleaned)
    span = hi - lo
    if not math.isfinite(span) or span <= 1e-12:
        return [0.0 for _ in cleaned]
    normalized: list[float] = []
    for val in cleaned:
        ratio = (val - lo) / span
        if not math.isfinite(ratio):
            normalized.append(0.0)
        else:
            normalized.append(max(0.0, min(1.0, ratio)))
    return normalized


def stable_softmax(scores: Sequence[float], temperature: float = 1.0) -> list[float]:
    """平移最大值后的数值稳定 Softmax，防范 exp 上溢/下溢与全零分母。"""
    if not scores:
        return []
    temp = sanitize_finite(temperature, 1.0)
    if temp <= 1e-9:
        temp = 1.0
    cleaned = [sanitize_finite(s, 0.0) for s in scores]
    peak = max(cleaned)
    exps: list[float] = []
    for val in cleaned:
        shifted = (val - peak) / temp
        if shifted < -700.0:
            exps.append(0.0)
        else:
            exps.append(math.exp(min(shifted, 0.0)))
    total = sum(exps)
    if not math.isfinite(total) or total <= 0.0:
        uniform = 1.0 / len(cleaned)
        return [uniform for _ in cleaned]
    return [val / total for val in exps]


def safe_cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """带零范数保护与有限性检查的余弦相似度计算。"""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a_sq = 0.0
    norm_b_sq = 0.0
    for a_val, b_val in zip(vec_a, vec_b):
        a = sanitize_finite(a_val, 0.0)
        b = sanitize_finite(b_val, 0.0)
        dot += a * b
        norm_a_sq += a * a
        norm_b_sq += b * b
    if norm_a_sq <= 1e-18 or norm_b_sq <= 1e-18:
        return 0.0
    denom = math.sqrt(norm_a_sq) * math.sqrt(norm_b_sq)
    if not math.isfinite(denom) or denom <= 1e-18:
        return 0.0
    cos = dot / denom
    if not math.isfinite(cos):
        return 0.0
    return max(-1.0, min(1.0, cos))


def encode_engineering_vector(
    normalized_text: str,
    tokens: Sequence[str],
    boq_code: str = "",
    dim: int = 64,
) -> tuple[float, ...]:
    """将招投标条款或追问映射为确定性领域语义单位向量（纯标准库实现）。"""
    safe_dim = max(24, int(dim))
    vec = [0.0] * safe_dim
    lowered = normalized_text.lower()

    for channel_idx, keywords in CONCEPT_CHANNELS:
        if channel_idx < safe_dim:
            hits = sum(1 for kw in keywords if kw.lower() in lowered)
            if hits > 0:
                vec[channel_idx] += 2.2 * math.log1p(hits)

    hash_offset = 16
    hash_slots = safe_dim - hash_offset
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        slot = hash_offset + (int.from_bytes(digest[:4], "big") % hash_slots)
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        weight = 1.5 if tok.isdigit() and len(tok) >= 9 else 1.0
        vec[slot] += sign * weight

    if boq_code and len(boq_code) >= 6:
        for prefix_len, w in ((6, 1.4), (9, 1.8), (len(boq_code), 2.4)):
            key = f"boq:{boq_code[:prefix_len]}"
            digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest()
            slot = hash_offset + (int.from_bytes(digest[:4], "big") % hash_slots)
            vec[slot] += w

    norm = math.sqrt(sum(x * x for x in vec))
    if not math.isfinite(norm) or norm <= 1e-12:
        return tuple(0.0 for _ in vec)
    return tuple(x / norm for x in vec)


class AuthorizedClauseIndex:
    """仅基于已授权候选集构建的 BM25 + 语义向量内存索引（不接触未授权文档）。"""

    def __init__(
        self,
        clauses: Sequence[TenderClauseRecord],
        normalizer: BidDialogNormalizerService,
        vector_dim: int = 64,
    ) -> None:
        self.clauses: tuple[TenderClauseRecord, ...] = tuple(clauses)
        self.vector_dim = max(24, int(vector_dim))
        self.doc_tokens: list[Counter[str]] = []
        self.doc_lengths: list[int] = []
        self.doc_freq: Counter[str] = Counter()
        self.doc_vectors: list[tuple[float, ...]] = []

        for clause in self.clauses:
            combined = f"{clause.lot_code} {clause.boq_code} {clause.chapter_ref} {clause.raw_text}"
            mapping = normalizer.normalize_with_origin_map(combined)
            toks = normalizer.tokenize(mapping.normalized_text)
            tf = Counter(toks)
            self.doc_tokens.append(tf)
            self.doc_lengths.append(len(toks))
            for term in tf:
                self.doc_freq[term] += 1
            self.doc_vectors.append(
                encode_engineering_vector(
                    normalized_text=mapping.normalized_text,
                    tokens=toks,
                    boq_code=clause.boq_code,
                    dim=self.vector_dim,
                )
            )

        total_len = sum(self.doc_lengths)
        self.avg_doc_len = (total_len / len(self.clauses)) if self.clauses else 0.0

    def score_bm25(self, query_tokens: Sequence[str], k1: float = 1.45, b: float = 0.72) -> list[float]:
        n_docs = len(self.clauses)
        if n_docs == 0 or not query_tokens or self.avg_doc_len <= 0.0:
            return [0.0 for _ in range(n_docs)]
        q_counts = Counter(query_tokens)
        scores: list[float] = []
        for idx in range(n_docs):
            tf_map = self.doc_tokens[idx]
            dl = self.doc_lengths[idx]
            doc_score = 0.0
            for term, q_freq in q_counts.items():
                tf = tf_map.get(term, 0)
                if tf <= 0:
                    continue
                df = self.doc_freq.get(term, 0)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = tf + k1 * (1.0 - b + b * (dl / self.avg_doc_len))
                if denom > 0.0:
                    doc_score += idf * ((tf * (k1 + 1.0)) / denom) * (1.0 + 0.1 * min(q_freq - 1, 3))
            scores.append(sanitize_finite(doc_score, 0.0))
        return scores

    def score_semantic(self, query_vec: Sequence[float]) -> list[float]:
        return [safe_cosine_similarity(query_vec, doc_vec) for doc_vec in self.doc_vectors]


def rank_with_rrf_fusion(
    index: AuthorizedClauseIndex,
    resolved_query: ResolvedBidQuery,
    version_token: VaultVersionToken,
    top_k: int | None = None,
    coexistence_conflict_ids: Sequence[str] | None = None,
) -> tuple[tuple[DualRetrievalHit, ...], str | None]:
    """执行 BM25 与语义双路 RRF 秩融合排序，含空集安全语义。

    coexistence_conflict_ids 中的条款属于同标段同清单项并行有效冲突组：排序时强制
    沉底并在命中结果上打 coexistence_conflict 标记，禁止把并存冲突判作正常高相关结果。
    """
    conflict_set = {cid for cid in (coexistence_conflict_ids or ())}
    if not index.clauses:
        return (), EMPTY_REASON_AUTHORIZED_SET
    if not resolved_query.query_tokens or not resolved_query.resolved_query.strip():
        return (), EMPTY_REASON_QUERY

    ret_cfg = version_token.policy.get("retrieval", {})
    k1 = sanitize_finite(float(ret_cfg.get("bm25_k1", 1.45)), 1.45)
    b = sanitize_finite(float(ret_cfg.get("bm25_b", 0.72)), 0.72)
    rrf_k = max(1.0, sanitize_finite(float(ret_cfg.get("rrf_k", 60.0)), 60.0))
    w_bm25 = max(0.0, sanitize_finite(float(ret_cfg.get("bm25_weight", 0.52)), 0.52))
    w_sem = max(0.0, sanitize_finite(float(ret_cfg.get("semantic_weight", 0.48)), 0.48))
    limit = int(top_k if top_k is not None else ret_cfg.get("default_top_k", 5))
    limit = max(1, limit)

    primary_boq = resolved_query.detected_boq_codes[0] if resolved_query.detected_boq_codes else ""
    query_vec = encode_engineering_vector(
        normalized_text=resolved_query.resolved_query,
        tokens=resolved_query.query_tokens,
        boq_code=primary_boq,
        dim=index.vector_dim,
    )

    bm25_raw = index.score_bm25(resolved_query.query_tokens, k1=k1, b=b)
    sem_raw = index.score_semantic(query_vec)

    if max(bm25_raw, default=0.0) <= 1e-12 and max(sem_raw, default=0.0) <= 0.05:
        return (), EMPTY_REASON_NO_MATCH

    bm25_norm = safe_minmax_normalize(bm25_raw)
    sem_norm = safe_minmax_normalize(sem_raw)

    n_docs = len(index.clauses)
    bm25_order = sorted(range(n_docs), key=lambda i: (-bm25_raw[i], index.clauses[i].clause_id))
    sem_order = sorted(range(n_docs), key=lambda i: (-sem_raw[i], index.clauses[i].clause_id))

    bm25_ranks = {doc_idx: rank for rank, doc_idx in enumerate(bm25_order, start=1)}
    sem_ranks = {doc_idx: rank for rank, doc_idx in enumerate(sem_order, start=1)}

    rrf_scores: list[float] = []
    for i in range(n_docs):
        r_b = bm25_ranks[i]
        r_s = sem_ranks[i]
        score = (w_bm25 / (rrf_k + r_b)) + (w_sem / (rrf_k + r_s))
        # 对零词汇命中且近零语义相似的噪声条款做轻微衰减，避免无关条款误排高位
        if bm25_raw[i] <= 1e-12 and sem_raw[i] <= 0.08:
            score *= 0.25
        rrf_scores.append(sanitize_finite(score, 0.0))

    probs = stable_softmax(rrf_scores, temperature=0.02)
    ranked_indices = sorted(
        range(n_docs),
        key=lambda i: (
            index.clauses[i].clause_id in conflict_set,
            -rrf_scores[i],
            -sem_raw[i],
            -bm25_raw[i],
            index.clauses[i].clause_id,
        ),
    )

    requested_boqs = set(resolved_query.detected_boq_codes)
    top_bm25 = max(bm25_raw, default=0.0)
    top_sem = max(sem_raw, default=0.0)
    hits: list[DualRetrievalHit] = []
    for i in ranked_indices:
        if len(hits) >= limit:
            break
        clause = index.clauses[i]
        if requested_boqs and clause.boq_code and clause.boq_code not in requested_boqs:
            continue
        if bm25_raw[i] <= 1e-12 and sem_raw[i] <= 0.12:
            continue
        if top_bm25 > 1.0 and bm25_raw[i] < 0.15 * top_bm25 and sem_raw[i] < 0.35 * max(top_sem, 1e-6):
            continue
        hits.append(
            DualRetrievalHit(
                clause=clause,
                bm25_score=bm25_raw[i],
                semantic_score=sem_raw[i],
                bm25_norm=bm25_norm[i],
                semantic_norm=sem_norm[i],
                bm25_rank=bm25_ranks[i],
                semantic_rank=sem_ranks[i],
                rrf_score=rrf_scores[i],
                softmax_prob=probs[i],
                coexistence_conflict=clause.clause_id in conflict_set,
            )
        )

    if not hits:
        return (), EMPTY_REASON_NO_MATCH
    return tuple(hits), None
