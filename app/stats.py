"""Exact one-sided permutation p-values for the paired bag-breakage review.

Statistic
---------
For every valid paired day (same pair, same date, both sides reported) let

    delta = broken_control - broken_test

and let the review statistic be ``D = sum(delta)`` (control total minus test
total over the same batch of valid records for both algorithms).

Two exchange schemes are required:

1. ``whole_pair`` (整对交换): the test/control assignment was chosen once per
   line pair, so the exchange unit is the whole pair.  For pair ``p`` the unit
   contribution is ``d_p = sum_over_days delta`` and there are ``2**P``
   assignments.

2. ``within_pair_day`` (对内每天独立交换): each complete pair-day is an
   independent exchange unit with contribution ``delta``; there are
   ``2**N`` assignments (N = complete pair-days, at most 40*30 = 1200).

Exact upper tail with equality included
----------------------------------------
For exchange unit ``i`` with observed contribution ``d_i``, swapping its
labels flips the contribution to ``-d_i``.  Let ``Q`` be the set of swapped
units.  Then

    D* = D - 2 * sum_{i in Q} d_i

and the one-sided upper tail requested by the task (``D* >= D_observed``,
equality counted) is equivalent to

    sum_{i in Q} d_i <= 0.

We count such subsets with an exact integer subset-sum DP
(``dp[s]`` = number of subsets with sum ``s``).  This is O(n * R) where
``R`` is the integer sum range (at most about 120_000 here), never an
enumeration of the ``2**n`` combinations.  Counts are arbitrary-precision
Python ints, so the reported p-value is an exact rational count ratio.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Sequence

ALPHA = 0.05


@dataclass(frozen=True)
class ExactTailResult:
    """Result of an exact sign-exchange one-sided tail calculation."""

    observed: int
    """Observed statistic D = sum of the unit contributions."""

    n_units: int
    """Number of exchange units (including zero-contribution units)."""

    n_nonzero: int
    """Number of units with a non-zero contribution."""

    tail_count: int
    """Number of exchange assignments with D* >= D_observed (equality included)."""

    total_count: int
    """Total number of exchange assignments, 2**n_units."""

    p: Fraction
    """Exact p-value as tail_count / total_count."""

    p_float: float
    """Decimal approximation of ``p``."""

    @property
    def p_decimal(self) -> str:
        """Six-decimal rendering for display."""
        return f"{self.p_float:.6f}"

    def significant_at(self, alpha: float = ALPHA) -> bool:
        """Exact comparison ``p <= alpha`` via ``Fraction``."""
        return self.p <= Fraction(str(alpha))


def count_nonpositive_subsets(values: Sequence[int]) -> tuple[int, int]:
    """Count subsets ``Q`` with ``sum(v for v in Q) <= 0``.

    Returns ``(tail_subset_count, total_subset_count)`` where
    ``total_subset_count == 2 ** len(values)``.

    Zero-valued items do not change the condition: they are removed from the
    DP core and their ``2**z`` choices are folded back into the numerator.
    """
    n = len(values)
    zero_count = sum(1 for v in values if v == 0)
    nonzero = [v for v in values if v != 0]

    # Global sum bounds of the DP array (subset sums of the processed items
    # always stay within [lo, hi]).
    lo = sum(v for v in nonzero if v < 0)
    hi = sum(v for v in nonzero if v > 0)
    offset = -lo  # index of sum 0

    size = hi - lo + 1
    dp = [0] * size
    dp[offset] = 1  # empty subset -> sum 0

    reach_lo = 0
    reach_hi = 0
    for d in nonzero:
        if d > 0:
            # Descending target/source order keeps each item used at most once.
            for s in range(reach_hi, reach_lo - 1, -1):
                ways = dp[s + offset]
                if ways:
                    dp[s + d + offset] += ways
        else:  # d < 0: ascending order for the same 0/1 guarantee
            for s in range(reach_lo, reach_hi + 1):
                ways = dp[s + offset]
                if ways:
                    dp[s + d + offset] += ways
        if d < 0:
            reach_lo += d
        else:
            reach_hi += d

    # Sums <= 0 occupy indices [0, offset].
    core_tail = sum(dp[: offset + 1])
    tail_count = core_tail << zero_count
    total_count = 1 << n
    return tail_count, total_count


def exact_upper_tail(deltas: Iterable[int]) -> ExactTailResult:
    """Compute the exact one-sided upper-tail p-value for exchange deltas.

    ``deltas[i]`` is the observed control-minus-test contribution of exchange
    unit ``i`` (a pair total for the whole-pair scheme, or a single paired-day
    difference for the daily scheme).  The observed statistic is their sum.
    """
    values = list(deltas)
    observed = sum(values)
    tail_count, total_count = count_nonpositive_subsets(values)
    p = Fraction(tail_count, total_count)
    return ExactTailResult(
        observed=observed,
        n_units=len(values),
        n_nonzero=sum(1 for v in values if v != 0),
        tail_count=tail_count,
        total_count=total_count,
        p=p,
        p_float=float(p),
    )
