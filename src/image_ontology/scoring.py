"""Per-trait scoring: three numbers, origin precision and silver labels.

``pairs`` are (truth, prediction). Truth is a value or ``NOT_DETERMINABLE``. A prediction is a value,
``NOT_VISIBLE``, ``FAILED`` or ``REFUSED``.
"""
from __future__ import annotations

from dataclasses import dataclass

NOT_DETERMINABLE = "<not determinable>"
NOT_VISIBLE = "<not visible>"
FAILED = "<failed>"
REFUSED = "<refused>"
_NON_VALUES = {NOT_VISIBLE, FAILED, REFUSED, NOT_DETERMINABLE}


@dataclass(frozen=True)
class TraitScore:
    n: int
    determinable: int
    not_determinable: int
    overall: float | None
    not_determinable_recognition: float | None
    correct_when_determinable: float | None


def _share(hits: int, total: int) -> float | None:
    return hits / total if total else None


def score_trait(pairs) -> TraitScore:
    pairs = list(pairs)
    det = [(t, p) for t, p in pairs if t != NOT_DETERMINABLE]
    nd = [(t, p) for t, p in pairs if t == NOT_DETERMINABLE]
    det_right = sum(1 for t, p in det if p == t)
    nd_right = sum(1 for _, p in nd if p == NOT_VISIBLE)
    return TraitScore(
        n=len(pairs),
        determinable=len(det),
        not_determinable=len(nd),
        overall=_share(det_right + nd_right, len(pairs)),
        not_determinable_recognition=_share(nd_right, len(nd)),
        correct_when_determinable=_share(det_right, len(det)),
    )


@dataclass(frozen=True)
class PrecisionScore:
    predicted: int
    correct: int
    precision: float | None


def _norm(value: str) -> str:
    return " ".join(str(value).split()).casefold()


def score_precision(pairs) -> PrecisionScore:
    """Of predictions that name a value, the share matching the truth. ``None`` predictions are not counted."""
    named = [(t, p) for t, p in pairs if p is not None and p not in _NON_VALUES]
    correct = sum(1 for t, p in named if t is not None and _norm(t) == _norm(p))
    return PrecisionScore(predicted=len(named), correct=correct, precision=_share(correct, len(named)))


def silver_label(a, b):
    """Both silver models answered not visible: not determinable. Both gave the same value: that value."""
    if a == NOT_VISIBLE and b == NOT_VISIBLE:
        return NOT_DETERMINABLE
    if a in _NON_VALUES or b in _NON_VALUES or a is None or b is None:
        return None
    return a if a == b else None
