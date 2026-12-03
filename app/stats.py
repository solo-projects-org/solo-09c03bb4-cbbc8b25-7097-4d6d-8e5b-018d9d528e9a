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
(``ways[s]`` = number of subsets with sum ``s``).  Zero-valued units are
folded out analytically: a zero unit doubles both the tail count and the
total (``2**z`` factor), so it is never material to the DP.

Incremental DP for report corrections
-------------------------------------
A single report correction (or one supplemented / deleted count) changes at
most one exchange unit per scheme (one daily delta, and one pair delta).  The
full DP is kept as a coefficient array over the reachable sum range; a
changed unit is *removed* by running the 0/1 recurrence in reverse and then
the new unit is *added* forward.  The work per change is proportional to the
number of reachable sums (the width of the value distribution), not to
``2**n`` and not to a full rebuild over every unit.  Removal is only
possible because the stored coefficients are the exact subset counts; where
a value repeats, the recurrence order is irrelevant for the final array,
so repeated removal is still exact.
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


# ---------------------------------------------------------------------------
# Exact subset-sum core (stateless helpers, used for full builds and tests)
# ---------------------------------------------------------------------------

def _prepare(values: Sequence[int]) -> tuple[int, int, int, list[int]]:
    nonzero = [int(v) for v in values if v != 0]
    lo = sum(v for v in nonzero if v < 0)
    hi = sum(v for v in nonzero if v > 0)
    return lo, hi, -lo, nonzero


def count_nonpositive_subsets(values: Sequence[int]) -> tuple[int, int]:
    """Count subsets ``Q`` with ``sum(v for v in Q) <= 0``.

    Returns ``(tail_subset_count, total_subset_count)`` where
    ``total_subset_count == 2 ** len(values)``.
    """
    n = len(values)
    zero_count = n - sum(1 for v in values if v != 0)
    lo, hi, offset, nonzero = _prepare(values)
    dp = [0] * (hi - lo + 1)
    dp[offset] = 1
    reach_lo = reach_hi = 0
    for d in nonzero:
        if d > 0:
            for s in range(reach_hi, reach_lo - 1, -1):
                ways = dp[s + offset]
                if ways:
                    dp[s + d + offset] += ways
        else:
            for s in range(reach_lo, reach_hi + 1):
                ways = dp[s + offset]
                if ways:
                    dp[s + d + offset] += ways
        if d < 0:
            reach_lo += d
        else:
            reach_hi += d
    core_tail = sum(dp[: offset + 1])
    return core_tail << zero_count, 1 << n


def exact_upper_tail(deltas: Iterable[int]) -> ExactTailResult:
    """Compute the exact one-sided upper-tail p-value for exchange deltas.

    ``deltas[i]`` is the observed control-minus-test contribution of exchange
    unit ``i`` (a pair total for the whole-pair scheme, or a single paired-day
    difference for the daily scheme).  The observed statistic is their sum.
    """
    values = [int(v) for v in deltas]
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


# ---------------------------------------------------------------------------
# Incremental exact tail state
# ---------------------------------------------------------------------------

class _IncrementalTail:
    """Maintain exact non-positive-subset counts across single-unit changes.

    The ``ways`` array holds the number of subsets of the *current* non-zero
    unit multiset for each reachable sum.  ``lo`` / ``hi`` are the exact
    minimum / maximum reachable sums, so the array width is the value span of
    the current distribution.  Adding or removing one unit touches exactly
    that span (one walk of the coefficient array), never the ``2**n``
    assignments.

    Zero-valued units are kept out of the array entirely: they cannot change
    any subset sum, and their ``2**z`` choices are folded into the numerator
    and denominator when a result is read.  They still count as units in the
    denominator.
    """

    __slots__ = ("ways", "lo", "hi", "offset", "values", "zero_count",
                 "ops", "last_ops", "last_span_before", "last_span_after")

    def __init__(self) -> None:
        self.ways: list[int] = [1]
        self.lo = 0
        self.hi = 0
        self.offset = 0
        self.values: list[int] = []          # non-zero unit contributions
        self.zero_count = 0
        self.ops = 0                          # DP array-cell operations
        self.last_ops = 0
        self.last_span_before = 1
        self.last_span_after = 1

    @property
    def span(self) -> int:
        """Width of the reachable sum window (``hi - lo + 1``)."""
        return self.hi - self.lo + 1

    @classmethod
    def build(cls, values: Sequence[int]) -> "_IncrementalTail":
        state = cls()
        nonzero = [int(v) for v in values if v != 0]
        state.zero_count = len(values) - len(nonzero)
        if not nonzero:
            return state
        state.lo = sum(v for v in nonzero if v < 0)
        state.hi = sum(v for v in nonzero if v > 0)
        state.offset = -state.lo
        ways = [0] * (state.hi - state.lo + 1)
        ways[state.offset] = 1
        reach_lo = reach_hi = 0
        off = state.offset
        ops = 0
        for d in nonzero:
            if d > 0:
                for s in range(reach_hi, reach_lo - 1, -1):
                    w = ways[s + off]
                    if w:
                        ways[s + d + off] += w
                    ops += 1
                reach_hi += d
            else:
                for s in range(reach_lo, reach_hi + 1):
                    w = ways[s + off]
                    if w:
                        ways[s + d + off] += w
                    ops += 1
                reach_lo += d
        state.ways = ways
        state.values = nonzero
        state.ops = ops
        state.last_span_before = state.last_span_after = state.span
        return state

    # -- primitives -------------------------------------------------------
    def _begin(self) -> tuple[int, int]:
        before = self.span
        self.last_span_before = before
        self.last_ops = 0
        return self.lo, self.hi

    def _add(self, d: int) -> None:
        """Add one unit with value ``d`` (0/1 semantics, in place)."""
        if d == 0:
            self.zero_count += 1
            self.last_ops = 0
            self.last_span_before = self.last_span_after = self.span
            return
        old_lo, old_hi = self._begin()
        new_lo = old_lo + min(0, d)
        new_hi = old_hi + max(0, d)
        if new_lo < old_lo or new_hi > old_hi:
            new_off = -new_lo
            old_off = self.offset
            new_size = new_hi - new_lo + 1
            new_ways = [0] * new_size
            new_ways[new_off + old_lo: new_off + old_lo + len(self.ways)] = self.ways
            self.ways = new_ways
            self.offset = new_off
        off = self.offset
        ops = 0
        if d > 0:
            # Descending keeps each item usable at most once.
            for s in range(old_hi, old_lo - 1, -1):
                w = self.ways[s + off]
                if w:
                    self.ways[s + d + off] += w
                ops += 1
        else:
            for s in range(old_lo, old_hi + 1):
                w = self.ways[s + off]
                if w:
                    self.ways[s + d + off] += w
                ops += 1
        self.lo = new_lo
        self.hi = new_hi
        self.values.append(d)
        self.last_ops = ops
        self.last_span_after = self.span
        self.ops += ops

    def _remove(self, d: int) -> None:
        """Remove one occurrence of unit value ``d`` by inverting the 0/1
        subset recurrence over the current coefficient array.

        With ``A = B * (1 + x^d)`` (``A[s] = B[s] + B[s-d]``), recover
        ``B[s] = A[s] - B[s-d]``.  The direction is the opposite of the
        forward pass: ascending for ``d > 0``, descending for ``d < 0``,
        reading only already-recovered cells.
        """
        if d == 0:
            self.zero_count -= 1
            self.last_ops = 0
            self.last_span_before = self.last_span_after = self.span
            return
        old_lo, old_hi = self._begin()
        old_off = self.offset
        new_lo = old_lo - min(0, d)
        new_hi = old_hi - max(0, d)
        ways = self.ways
        off = old_off
        ops = 0
        if d > 0:
            for s in range(new_lo, new_hi + 1):
                src = s - d
                if src >= new_lo:
                    w = ways[src + off]
                    if w:
                        ways[s + off] -= w
                ops += 1
        else:
            for s in range(new_hi, new_lo - 1, -1):
                src = s - d
                if src <= new_hi:
                    w = ways[src + off]
                    if w:
                        ways[s + off] -= w
                ops += 1
        self.lo = new_lo
        self.hi = new_hi
        self.values.remove(d)
        self.last_ops = ops
        if not self.values:
            self.ways = [1]
            self.lo = self.hi = self.offset = 0
        else:
            new_off = -new_lo
            start = new_lo + off          # index of the new window's lowest sum
            self.ways = ways[start: start + (new_hi - new_lo + 1)]
            self.offset = new_off
        self.last_span_after = self.span
        self.ops += ops

    def retract(self, d: int) -> None:
        """Reverse one add for a unit value ``d`` (same as ``_remove``)."""
        self._remove(d)
    def replace(self, old: int, new: int) -> None:
        """Replace one unit contribution ``old`` with ``new``.

        The exchange unit itself stays in the denominator; only its
        contribution changes.  A zero value moves the unit in or out of the
        ``zero_count`` bucket (and its ``2**z`` factor) without touching the
        coefficient array at all.

        The two walks are each bounded by the span of the distribution on
        that side of the change, so the operation count grows linearly with
        the before/after value spans, independent of the number of units.
        """
        old = int(old)
        new = int(new)
        if old == new:
            self.last_ops = 0
            self.last_span_before = self.last_span_after = self.span
            return
        span_before = self.span
        remove_ops = 0
        add_ops = 0
        if old == 0:
            self.zero_count -= 1
        else:
            self._remove(old)
            remove_ops = self.last_ops
        if new == 0:
            self.zero_count += 1
        else:
            self._add(new)
            add_ops = self.last_ops
        self.last_ops = remove_ops + add_ops
        self.last_span_before = span_before
        self.last_span_after = self.span

    # -- results ----------------------------------------------------------
    def result(self, observed: int) -> ExactTailResult:
        core_tail = sum(self.ways[: self.offset + 1])
        n_units = len(self.values) + self.zero_count
        tail_count = core_tail << self.zero_count
        total_count = 1 << n_units
        p = Fraction(tail_count, total_count)
        return ExactTailResult(
            observed=observed,
            n_units=n_units,
            n_nonzero=len(self.values),
            tail_count=tail_count,
            total_count=total_count,
            p=p,
            p_float=float(p),
        )


class TailAccumulator:
    """Exact tail p-value for a multiset of exchange units that can be
    edited one unit at a time.

    ``replace`` / ``add`` / ``remove`` update the exact subset-count DP
    incrementally; each call touches only sums reachable in the affected
    scheme's window.  ``result`` is O(window) for the final tail summation.
    """

    def __init__(self) -> None:
        self._state = _IncrementalTail()
        self._observed_delta = 0

    @classmethod
    def from_values(cls, values: Sequence[int]) -> "TailAccumulator":
        acc = cls()
        acc._state = _IncrementalTail.build(values)
        acc._observed_delta = sum(int(v) for v in values)
        return acc

    def replace(self, old: int, new: int) -> None:
        old = int(old)
        new = int(new)
        if old == new:
            return
        self._state.replace(old, new)
        self._observed_delta += new - old

    def add(self, value: int) -> None:
        value = int(value)
        self._state._add(value)
        self._observed_delta += value

    def remove(self, value: int) -> None:
        value = int(value)
        self._state._remove(value)
        self._observed_delta -= value

    def result(self) -> ExactTailResult:
        return self._state.result(self._observed_delta)

    # -- observability ----------------------------------------------------
    @property
    def span(self) -> int:
        """Current width of the reachable-sum window."""
        return self._state.span

    @property
    def last_ops(self) -> int:
        """DP array-cell operations performed by the most recent edit."""
        return self._state.last_ops

    @property
    def total_ops(self) -> int:
        """Cumulative DP array-cell operations since construction."""
        return self._state.ops

    @property
    def last_span_before(self) -> int:
        return self._state.last_span_before

    @property
    def last_span_after(self) -> int:
        return self._state.last_span_after

    @property
    def zero_count(self) -> int:
        return self._state.zero_count
