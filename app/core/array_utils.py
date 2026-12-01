from __future__ import annotations

from typing import Any

import numpy as np


def sort_arrays_by_q(q: Any, *arrays: Any) -> tuple[np.ndarray, ...]:
    q_array = np.asarray(q, dtype=float)
    order = np.argsort(q_array, kind="mergesort")
    sorted_arrays: list[np.ndarray] = [q_array[order]]
    for array in arrays:
        sorted_arrays.append(np.asarray(array, dtype=float)[order])
    return tuple(sorted_arrays)


def finite_q_bounds(curve_or_q: Any) -> tuple[float, float] | None:
    """Return ``(q_min, q_max)`` over finite q values, or ``None`` if none exist."""
    raw_q = getattr(curve_or_q, "q", curve_or_q)
    q_array = np.asarray(raw_q, dtype=float)
    finite = q_array[np.isfinite(q_array)]
    if finite.size == 0:
        return None
    return float(np.min(finite)), float(np.max(finite))
