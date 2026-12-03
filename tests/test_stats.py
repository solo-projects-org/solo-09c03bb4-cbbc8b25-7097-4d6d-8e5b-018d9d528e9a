"""Exact p-value core tests: known cases, brute-force sign enumeration,
equality inclusion and zero-unit handling."""

import itertools
import random

import pytest

from app.stats import (
    TailAccumulator, count_nonpositive_subsets, exact_upper_tail,
)


def brute_sign_tail(deltas):
    """Independent reference: enumerate every sign assignment eps in +/-1."""
    d = list(deltas)
    observed = sum(d)
    hits = 0
    for signs in itertools.product((1, -1), repeat=len(d)):
        d_star = sum(e * v for e, v in zip(signs, d))
        if d_star >= observed:  # equality included
            hits += 1
    return hits, 2 ** len(d)


@pytest.mark.parametrize(
    "deltas,expected_tail",
    [
        ([1, 1], 1),          # only the all-keep assignment reaches D=2
        ([1, -1], 3),         # ties at D=0 are counted
        ([-1, -1], 4),        # observed D=-2 is the minimum -> all 4 qualify
        ([0, 0], 4),          # every assignment yields D=0 -> all 4
        ([5], 1),             # single positive unit: p = 1/2
        ([-5], 2),            # single negative unit: both assignments >= D=-5
    ],
)
def test_known_cases(deltas, expected_tail):
    res = exact_upper_tail(deltas)
    assert res.tail_count == expected_tail
    assert res.total_count == 2 ** len(deltas)
    ref_tail, ref_total = brute_sign_tail(deltas)
    assert res.tail_count == ref_tail
    assert res.total_count == ref_total


def test_single_negative_unit_p_is_one():
    # d = -5: observed D = -5. Swapping gives +5 >= -5, keeping gives -5 >= -5.
    res = exact_upper_tail([-5])
    assert res.p_float == 1.0
    assert res.significant_at(0.05) is False


def test_all_zero_units_p_is_one():
    res = exact_upper_tail([0, 0, 0, 0])
    assert res.tail_count == res.total_count == 16
    assert res.p == 1


@pytest.mark.parametrize("seed", range(120))
def test_dp_matches_brute_force_random(seed):
    rng = random.Random(seed)
    n = rng.randint(1, 9)
    deltas = [rng.randint(-6, 6) for _ in range(n)]
    res = exact_upper_tail(deltas)
    ref_tail, ref_total = brute_sign_tail(deltas)
    assert res.tail_count == ref_tail, (deltas, res.tail_count, ref_tail)
    assert res.total_count == ref_total


def test_subset_counter_direct():
    # d=[1,1]: subsets Q with sum(Q) <= 0 -> only the empty subset.
    assert count_nonpositive_subsets([1, 1]) == (1, 4)
    # Zero folding: [1, 0] -> core [1] tail 1, times 2^1 zero choices = 2;
    # total 2^2 = 4; p stays 1/2.
    assert count_nonpositive_subsets([1, 0]) == (2, 4)


def test_p_is_exact_fraction_and_alpha_comparison():
    res = exact_upper_tail([1] * 10)  # D=10, only empty flipped subset qualifies
    assert res.tail_count == 1
    assert res.total_count == 1024
    assert res.p.numerator == 1 and res.p.denominator == 1024
    assert res.significant_at(0.05) is True
    # Boundary style check at a deliberately loose alpha.
    assert res.significant_at(0.0009) is False


# ---------------------------------------------------------------------------
# Incremental accumulator: single-unit replacements stay exact
# ---------------------------------------------------------------------------

def _assert_same(acc, values):
    res = acc.result()
    ref = exact_upper_tail(values)
    assert (res.observed, res.tail_count, res.total_count) == (
        ref.observed, ref.tail_count, ref.total_count), values
    assert res.p == ref.p


@pytest.mark.parametrize("seed", range(60))
def test_incremental_replace_matches_full(seed):
    rng = random.Random(seed + 500)
    values = [rng.randint(-6, 6) for _ in range(rng.randint(1, 9))]
    acc = TailAccumulator.from_values(values)
    _assert_same(acc, values)
    current = list(values)
    for _ in range(8):
        old = rng.choice(current)
        new = rng.randint(-6, 6)
        current[current.index(old)] = new
        acc.replace(old, new)
        _assert_same(acc, current)


@pytest.mark.parametrize("seed", range(40))
def test_incremental_add_remove_matches_full(seed):
    rng = random.Random(seed + 900)
    values = [rng.randint(-6, 6) for _ in range(rng.randint(0, 6))]
    acc = TailAccumulator.from_values(values)
    current = list(values)
    _assert_same(acc, current)
    for _ in range(8):
        if rng.random() < 0.5 or not current:
            v = rng.randint(-6, 6)
            acc.add(v)
            current.append(v)
        else:
            v = rng.choice(current)
            acc.remove(v)
            current.remove(v)
        _assert_same(acc, current)


def test_zero_unit_replacement_keeps_unit_count():
    # 3 units: replacing 0 -> 2 -> 0 must not shrink the 2**3 denominator.
    acc = TailAccumulator.from_values([-1, 0, 1])
    acc.replace(0, 2)
    res = acc.result()
    assert res.n_units == 3
    assert res.total_count == 8
    ref = exact_upper_tail([-1, 2, 1])
    assert (res.tail_count, res.total_count, res.observed) == (
        ref.tail_count, ref.total_count, ref.observed)
    acc.replace(2, 0)
    _assert_same(acc, [-1, 0, 1])


def test_incremental_op_count_is_span_bounded():
    values = [1] * 10 + [-1] * 10
    acc = TailAccumulator.from_values(values)
    acc.replace(1, 50)
    assert acc.last_ops <= 2 * acc.span + 2
    # A replacement inside a large multiset still costs O(span), not O(n^2).
    big = [1] * 300 + [-2] * 300
    acc = TailAccumulator.from_values(big)
    before_ops = acc.total_ops
    acc.replace(1, -3)
    assert acc.last_ops <= 2 * acc.span + 2
    assert acc.total_ops - before_ops == acc.last_ops
