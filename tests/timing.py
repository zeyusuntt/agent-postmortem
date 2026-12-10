"""Speed checks that read the same on a runner of any speed.

A wall-clock budget on a shared CI runner is noise (inbox E47; 0.6.3: the JSON pass read 11.35 s
against a fixed 10 s, and timing it at two sizes then showed it was not linear past a nesting
depth). A claim about how cost grows is checked as a ratio instead: the same work timed at two
sizes, in interleaved pairs, so both of a pair run under the same load.
"""

from __future__ import annotations

import gc
import statistics
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")

# Four times the input: a linear pass takes about 4 times as long, a quadratic one 16 times.
LINEAR_GROWTH_BOUND = 8.0


def median_growth(run: Callable[[T], object], small: T, large: T, pairs: int = 5) -> float:
    """The median over `pairs` interleaved pairs of the time `run(large)` takes over the time
    `run(small)` takes, with the garbage collector off while timing."""
    ratios = []
    collecting = gc.isenabled()
    gc.disable()
    try:
        for _ in range(pairs):
            start = time.perf_counter()
            run(small)
            first = time.perf_counter() - start
            start = time.perf_counter()
            run(large)
            ratios.append((time.perf_counter() - start) / first)
    finally:
        if collecting:
            gc.enable()
    return statistics.median(ratios)
