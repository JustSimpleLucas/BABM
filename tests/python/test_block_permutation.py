"""Tests for the block-permutation null of the cross-seed distribution tests."""

from __future__ import annotations

import warnings

import numpy as np
import pytest
from scipy import stats

from abm_analysis.statistics.block_permutation import (
    ANDERSON_DARLING_TEST,
    BROWN_FORSYTHE_TEST,
    KRUSKAL_WALLIS_TEST,
    BLOCKS_PER_SERIES,
    _PooledSamples,
    block_permutation_null,
    monte_carlo_p_value,
    select_block_length,
)


def _samples(*, tied: bool, sizes: tuple[int, ...] = (300, 280, 310)) -> list[np.ndarray]:
    rng = np.random.default_rng(3)
    samples = [rng.standard_t(4, size=size) for size in sizes]
    if tied:
        # Simulated prices move on a tick grid, so tied returns are the norm.
        samples = [np.round(values, 1) for values in samples]
    return samples


def _labellings(pooled: _PooledSamples, count: int) -> list[np.ndarray]:
    rng = np.random.default_rng(11)
    return [pooled.labels] + [pooled.permuted_labels(rng) for _ in range(count - 1)]


def _groups(pooled: _PooledSamples, labels: np.ndarray) -> list[np.ndarray]:
    return np.split(pooled.values[np.argsort(labels, kind="stable")], pooled.group_boundaries)


def _garch_returns(rng: np.random.Generator, length: int) -> np.ndarray:
    """GARCH(1,1) returns with persistence 0.98, a strongly clustered series."""

    omega, alpha, beta = 2.0e-6, 0.10, 0.88
    variance = omega / (1.0 - alpha - beta)
    returns = np.empty(length)
    for step in range(length):
        returns[step] = np.sqrt(variance) * rng.standard_normal()
        variance = omega + alpha * returns[step] ** 2 + beta * variance
    return returns


@pytest.mark.parametrize("tied", [False, True])
def test_internal_anderson_darling_is_scipys_statistic_before_standardisation(tied: bool) -> None:
    """SciPy reports ``(A2akN - (k - 1)) / sigma``; ``sigma`` depends only on sizes."""

    pooled = _PooledSamples(_samples(tied=tied), block_length=7)
    ours: list[float] = []
    scipy_values: list[float] = []
    for labels in _labellings(pooled, 4):
        ours.append(
            pooled.statistics(labels, pooled.counts_by_distinct_value(labels))[
                ANDERSON_DARLING_TEST
            ]
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            scipy_values.append(stats.anderson_ksamp(_groups(pooled, labels)).statistic)

    slope, intercept = np.polyfit(ours, scipy_values, 1)
    assert np.allclose(np.polyval([slope, intercept], ours), scipy_values, atol=1e-12)
    # The fitted line crosses zero at A2akN = k - 1, SciPy's centring constant.
    assert -intercept / slope == pytest.approx(pooled.sample_count - 1)


@pytest.mark.parametrize("tied", [False, True])
def test_internal_kruskal_wallis_orders_labellings_as_scipy_does(tied: bool) -> None:
    pooled = _PooledSamples(_samples(tied=tied), block_length=7)
    ours: list[float] = []
    scipy_values: list[float] = []
    for labels in _labellings(pooled, 5):
        counts = pooled.counts_by_distinct_value(labels)
        ours.append(pooled.statistics(labels, counts)[KRUSKAL_WALLIS_TEST])
        scipy_values.append(stats.kruskal(*_groups(pooled, labels)).statistic)

    slope, intercept = np.polyfit(ours, scipy_values, 1)
    assert slope > 0
    assert np.allclose(np.polyval([slope, intercept], ours), scipy_values, atol=1e-9)


@pytest.mark.parametrize("tied", [False, True])
def test_internal_brown_forsythe_and_ks_equal_scipy(tied: bool) -> None:
    pooled = _PooledSamples(_samples(tied=tied), block_length=7)
    for labels in _labellings(pooled, 3):
        counts = pooled.counts_by_distinct_value(labels)
        groups = _groups(pooled, labels)
        assert pooled.statistics(labels, counts)[BROWN_FORSYTHE_TEST] == pytest.approx(
            stats.levene(*groups, center="median").statistic
        )
        assert pooled.ks_statistic(counts, 0, 1) == pytest.approx(
            stats.ks_2samp(groups[0], groups[1]).statistic,
            abs=1e-12,
        )


def test_permutation_keeps_sizes_values_and_trailing_blocks() -> None:
    samples = _samples(tied=False)
    pooled = _PooledSamples(samples, block_length=7)
    rng = np.random.default_rng(5)

    for _ in range(5):
        labels = pooled.permuted_labels(rng)
        assert np.array_equal(np.bincount(labels), pooled.sizes)
        assert np.array_equal(np.sort(np.concatenate(_groups(pooled, labels))), np.sort(pooled.values))
        # The trailing n mod b returns of each series stay with their seed.
        assert np.array_equal(labels[~pooled.movable], pooled.labels[~pooled.movable])
        # A whole block moves together.
        block_ids = pooled.block_of_position[pooled.movable]
        moved = labels[pooled.movable]
        for block in np.unique(block_ids)[:20]:
            assert np.unique(moved[block_ids == block]).size == 1


def test_null_is_deterministic_and_reports_its_settings() -> None:
    samples = _samples(tied=True)

    first = block_permutation_null(samples, block_length=5, permutation_count=49)
    second = block_permutation_null(samples, block_length=5, permutation_count=49)

    assert first.block_length == 5
    assert first.permutation_count == 49
    assert first.minimum_p_value == pytest.approx(1.0 / 50.0)
    for name in first.null:
        assert np.array_equal(first.null[name], second.null[name])
        assert first.p_value(name) == second.p_value(name)
    assert np.array_equal(first.ks_pair_null, second.ks_pair_null)


def test_block_length_one_is_an_ordinary_permutation_test() -> None:
    rng = np.random.default_rng(13)
    same = [rng.normal(size=200) for _ in range(4)]

    null = block_permutation_null(same, block_length=1, permutation_count=99)

    assert null.block_length == 1
    for name in (ANDERSON_DARLING_TEST, KRUSKAL_WALLIS_TEST, BROWN_FORSYTHE_TEST):
        assert null.p_value(name) > 0.05


def test_differences_between_seeds_are_detected() -> None:
    rng = np.random.default_rng(17)
    base = [rng.normal(0.0, 1.0, size=400) for _ in range(3)]

    shifted = block_permutation_null([*base, rng.normal(0.5, 1.0, size=400)])
    scaled = block_permutation_null([*base, rng.normal(0.0, 2.0, size=400)])

    assert shifted.p_value(KRUSKAL_WALLIS_TEST) <= 0.01
    assert shifted.p_value(ANDERSON_DARLING_TEST) <= 0.01
    assert scaled.p_value(BROWN_FORSYTHE_TEST) <= 0.01
    assert scaled.p_value(ANDERSON_DARLING_TEST) <= 0.01


def test_monte_carlo_p_value_counts_the_observation_and_ties() -> None:
    null = np.array([0.1, 0.2, 0.3, 0.4])

    assert monte_carlo_p_value(0.5, null) == pytest.approx(1.0 / 5.0)
    assert monte_carlo_p_value(0.3, null) == pytest.approx(3.0 / 5.0)
    assert monte_carlo_p_value(0.0, null) == pytest.approx(1.0)
    assert np.isnan(monte_carlo_p_value(np.nan, null))


def test_constant_samples_leave_the_null_empty() -> None:
    null = block_permutation_null([np.zeros(100), np.zeros(100)])

    assert np.isnan(null.p_value(ANDERSON_DARLING_TEST))
    assert null.ks_pair_null.size == 0


def test_block_length_cuts_the_shortest_series_into_ten_blocks() -> None:
    """Batch means: ten long blocks per seed, set by the shortest series."""

    rng = np.random.default_rng(23)
    samples = [rng.standard_normal(2000), rng.standard_normal(1950)]

    assert BLOCKS_PER_SERIES == 10
    assert select_block_length(samples) == 195
    assert select_block_length([rng.standard_normal(60)]) == 6
    assert select_block_length([rng.standard_normal(7)]) == 1
    assert select_block_length([np.array([])]) == 1


def test_default_null_permutes_ten_blocks_per_seed() -> None:
    rng = np.random.default_rng(29)
    clustered = [_garch_returns(rng, 500) for _ in range(3)]

    null = block_permutation_null(clustered, permutation_count=19)

    assert null.block_length == 50
