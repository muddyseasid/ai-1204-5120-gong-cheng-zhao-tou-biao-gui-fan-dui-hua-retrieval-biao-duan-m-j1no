"""M1 造价师多轮评标追问指代补全、标段/清单项切分与原文字符级 Offset 映射子包。"""

from .contracts import (
    ClauseSegment,
    DialogTurn,
    NormalizedTextMapping,
    ResolvedBidQuery,
)
from .service import BidDialogNormalizerService

__all__ = [
    "BidDialogNormalizerService",
    "ClauseSegment",
    "DialogTurn",
    "NormalizedTextMapping",
    "ResolvedBidQuery",
]
