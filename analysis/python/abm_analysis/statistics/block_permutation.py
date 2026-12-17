"""Block-permutation null distributions for cross-seed distribution tests.

The k-sample tests in :mod:`abm_analysis.statistics.robustness_tests`
(Anderson-Darling, Kruskal-Wallis, Brown-Forsythe) and the pairwise
Kolmogorov-Smirnov test derive their p-values under the assumption that every
observation is independent. Simulated log returns are not: volatility
clustering makes absolute returns persistent, and the order book of this model
produces negative lag-1 autocorrelation in raw returns. Dependence changes the
sampling variance of the empirical distribution function, so the asymptotic
p-values are mis-sized; for financial returns they over-reject (Chicheportiche
& Bouchaud, 2011, J. Stat. Mech. P09003). A seed-robustness verdict built on
them would flag a robust model as unstable simply because its returns cluster.

This module calibrates the same statistics against a block-permutation null.
Each seed's series is cut into non-overlapping blocks of ``b`` consecutive
returns (Carlstein, 1986, Ann. Statist. 14), the blocks of all seeds are pooled
and dealt back to the seeds at random, and the statistic is recomputed. Under
the null hypothesis that every seed is a replication of one stationary
data-generating process, blocks are exchangeable across seeds, while the
dependence inside each block is preserved, so the permutation distribution
reflects the clustering the asymptotic tables ignore (Kuensch, 1989, Ann.
Statist. 17; Kirch, 2007, J. Stat. Plan. Inference 137). The approximation is
only as good as the block length: dependence longer than ``b`` is broken at
block boundaries. Each series is therefore cut into a fixed, small number of
long blocks, the batch-means design of simulation output analysis (Schmeiser,
1982, Operations Research 30; Law, 2015, sec. 9.5.3), rather than into the
shorter blocks of a data-driven rule such as Politis & White (2004). In a
Monte Carlo check of 200 cohorts with GARCH(1,1) returns of persistence 0.97
(10 seeds, 2000 returns each; nominal level 5%), Politis-White blocks (about
75 returns) left the Anderson-Darling and Brown-Forsythe tests rejecting a
true null in about 28% of cohorts; ten blocks per series (200 returns) gave
7.5-10%, against 86-99% for the asymptotic p-values, with Kruskal-Wallis
and the pairwise K-S share at or below 5.5%. Persistent volatility still
leaves some excess rejection in those two tests, so their rejections are
screening evidence to be inspected, not proof that seeds differ.

Every rank statistic is a function of which seed owns each position of the
pooled, sorted sample. A permutation changes only that ownership, never the
pooled order, so Anderson-Darling, Kruskal-Wallis and Kolmogorov-Smirnov are
recomputed from relabelled positions rather than re-sorted from scratch.
Brown-Forsythe depends on the group medians, which do change, and is
recomputed with :func:`scipy.stats.levene` itself.
"""

from __future__ import annotations

import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np
from scipy import stats


ANDERSON_DARLING_TEST = "anderson_darling_ksample"
KRUSKAL_WALLIS_TEST = "kruskal_wallis"
BROWN_FORSYTHE_TEST = "levene_brown_forsythe"
K_SAMPLE_TESTS = (ANDERSON_DARLING_TEST, KRUSKAL_WALLIS_TEST, BROWN_FORSYTHE_TEST)

# Number of permutations. Davison & Hinkley (1997, "Bootstrap Methods and their
# Application", sec. 4.2.5) recommend 99 to 999 Monte Carlo replicates for
# tests at conventional levels. 199 is the smallest common choice whose
# minimum attainable p-value, 1 / (199 + 1) = 0.005, lies below the 0.01
# strong-rejection cut-off of the verdict layer, so a "fail" stays reachable.
# The Monte Carlo standard error of a p-value near 0.05 is about 0.015.
DEFAULT_PERMUTATION_COUNT = 199

# Fixed generator seed. Every call draws its permutations from a fresh
# generator with this seed, so the same series always yield the same p-values:
# the CSV export, the dashboard and the calibration ranking agree exactly, and
# one stratum's p-values never depend on which other strata were evaluated.
BLOCK_PERMUTATION_SEED = 20261009

# Number of full blocks each series is cut into when no block length is given.
# Schmeiser (1982) recommends 10 to 30 batches for batch-means analysis of
# simulation output; the lower end gives the longest blocks, which the size
# check in the module docstring showed is what volatility persistence needs,
# while 10 blocks per seed still leave many distinct permutations.
BLOCKS_PER_SERIES = 10

# Statistics are compared with this absolute slack so that a permuted value
# equal to the observed one in exact arithmetic is counted as "at least as
# extreme" despite floating-point rounding.
_STATISTIC_TOLERANCE = 1.0e-10


@dataclass(frozen=True)
class BlockPermutationNull:
    """Observed statistics and their block-permutation null distributions.

    The statistics stored here are the *raw* forms the permutation compares:
    the Scholz-Stephens midrank sum ``A2akN`` for Anderson-Darling, the rank-sum
    term ``sum_i R_i^2 / n_i`` for Kruskal-Wallis, and the Brown-Forsythe ``W``.
    Sample sizes are preserved exactly by every permutation, so each raw form
    is an increasing function of the statistic SciPy reports, and the
    permutation p-value is the same for either form.

    Attributes:
        block_length: Length ``b`` of the permuted blocks.
        permutation_count: Number of permutations ``B``.
        observed: Raw observed statistic per k-sample test name.
        null: Raw permuted statistics per k-sample test name, length ``B``.
        ks_pair_null: Two-sample K-S ``D`` of one random seed pair per
            permutation. Under the null every pair of equally long
            replications shares one distribution of ``D``, so this single
            pooled null calibrates every pair of the pairwise table.
    """

    block_length: int
    permutation_count: int
    observed: dict[str, float] = field(default_factory=dict)
    null: dict[str, np.ndarray] = field(default_factory=dict)
    ks_pair_null: np.ndarray = field(default_factory=lambda: np.array([], dtype=float))

    @property
    def minimum_p_value(self) -> float:
        """Return the smallest p-value the permutation count can produce."""

        return 1.0 / (self.permutation_count + 1)

    def p_value(self, test_name: str) -> float:
        """Return the block-permutation p-value of one k-sample test."""

        observed = self.observed.get(test_name, np.nan)
        null = self.null.get(test_name, np.array([], dtype=float))
        return monte_carlo_p_value(observed, null)

    def ks_p_value(self, ks_statistic: float) -> float:
        """Return the block-permutation p-value of one pairwise K-S statistic."""

        return monte_carlo_p_value(ks_statistic, self.ks_pair_null)


def monte_carlo_p_value(observed: float, null: np.ndarray) -> float:
    """Return the Monte Carlo p-value ``(1 + #{T* >= T}) / (B + 1)``.

    The observed statistic is counted as one draw from the null, so the
    p-value is never zero and the test has exact size under exchangeability
    (Davison & Hinkley, 1997, eq. 4.11; Phipson & Smyth, 2010, Stat. Appl.
    Genet. Mol. Biol. 9). Large statistics are evidence against the null for
    every test here.
    """

    finite_null = np.asarray(null, dtype=float)
    finite_null = finite_null[np.isfinite(finite_null)]
    if not np.isfinite(observed) or finite_null.size == 0:
        return np.nan
    exceedances = int(np.count_nonzero(finite_null >= observed - _STATISTIC_TOLERANCE))
    return (1.0 + exceedances) / (finite_null.size + 1.0)


def select_block_length(samples: Sequence[np.ndarray]) -> int:
    """Choose the permutation block length: ``BLOCKS_PER_SERIES`` blocks per series.

    The length is set by the shortest series, so every series contributes at
    least ``BLOCKS_PER_SERIES`` full blocks. It is the batch size of the
    batch-means method (Schmeiser, 1982) and at least as long as the
    Politis-White estimate whenever that estimate leaves ten blocks per series.

    Args:
        samples: Finite log-return series, one per seed.

    Returns:
        A block length of at least 1.
    """

    lengths = [len(values) for values in samples if len(values) > 0]
    if not lengths:
        return 1
    return max(1, min(lengths) // BLOCKS_PER_SERIES)


def block_permutation_null(
    samples: Sequence[np.ndarray],
    *,
    block_length: int | None = None,
    permutation_count: int = DEFAULT_PERMUTATION_COUNT,
    seed: int = BLOCK_PERMUTATION_SEED,
) -> BlockPermutationNull:
    """Compute block-permutation null distributions for the cross-seed tests.

    Args:
        samples: Finite log-return series, one per seed, in a fixed order.
            At least two non-empty series are required.
        block_length: Block length ``b``; chosen by
            :func:`select_block_length` when ``None``.
        permutation_count: Number of permutations ``B``.
        seed: Seed of the permutation generator.

    Returns:
        The observed raw statistics and their permuted counterparts.

    Assumptions:
        Under the null hypothesis the seeds are independent replications of
        one stationary process, so whole blocks are exchangeable across seeds.
        The trailing ``n_i mod b`` returns of each series stay with their own
        seed, which keeps every sample size fixed.
    """

    arrays = [np.asarray(values, dtype=float) for values in samples]
    if len(arrays) < 2 or any(values.size == 0 for values in arrays):
        raise ValueError("Block permutation needs at least two non-empty samples.")
    if permutation_count < 1:
        raise ValueError("permutation_count must be at least 1.")

    resolved_block_length = (
        select_block_length(arrays) if block_length is None else int(block_length)
    )
    if resolved_block_length < 1:
        raise ValueError("block_length must be at least 1.")

    pooled = _PooledSamples(arrays, resolved_block_length)
    if pooled.distinct_value_count < 2:
        # Constant data leave every statistic undefined; there is nothing to
        # calibrate, and the callers report the tests as degenerate.
        return BlockPermutationNull(resolved_block_length, permutation_count)

    observed = pooled.statistics(pooled.labels, pooled.counts_by_distinct_value(pooled.labels))
    null = {name: np.empty(permutation_count, dtype=float) for name in K_SAMPLE_TESTS}
    ks_pair_null = np.empty(permutation_count, dtype=float)

    generator = np.random.default_rng(seed)
    for draw in range(permutation_count):
        labels = pooled.permuted_labels(generator)
        counts = pooled.counts_by_distinct_value(labels)
        for name, value in pooled.statistics(labels, counts).items():
            null[name][draw] = value
        first, second = generator.choice(len(arrays), size=2, replace=False)
        ks_pair_null[draw] = pooled.ks_statistic(counts, int(first), int(second))

    return BlockPermutationNull(
        block_length=resolved_block_length,
        permutation_count=permutation_count,
        observed=observed,
        null=null,
        ks_pair_null=ks_pair_null,
    )


class _PooledSamples:
    """The pooled sample, its fixed sort order, and its block structure."""

    def __init__(self, samples: list[np.ndarray], block_length: int) -> None:
        self.sizes = np.array([values.size for values in samples], dtype=np.int64)
        self.sample_count = len(samples)
        self.values = np.concatenate(samples)
        self.total = int(self.values.size)
        self.labels = np.repeat(np.arange(self.sample_count), self.sizes)

        # The sorted order and the tie structure never change under
        # permutation, so they are computed once.
        self.order = np.argsort(self.values, kind="stable")
        _, self.value_index, self.multiplicity = np.unique(
            self.values[self.order],
            return_inverse=True,
            return_counts=True,
        )
        self.distinct_value_count = int(self.multiplicity.size)
        self.midranks = stats.rankdata(self.values)
        self.group_boundaries = np.cumsum(self.sizes)[:-1]

        # Global block id of every pooled position; -1 marks the trailing
        # partial block of a series, which is never moved.
        self.block_of_position = np.full(self.total, -1, dtype=np.int64)
        blocks_per_sample = self.sizes // block_length
        start = 0
        first_block = 0
        for size, block_count in zip(self.sizes, blocks_per_sample, strict=True):
            covered = int(block_count) * block_length
            self.block_of_position[start : start + covered] = first_block + (
                np.arange(covered) // block_length
            )
            start += int(size)
            first_block += int(block_count)
        self.slot_owner = np.repeat(np.arange(self.sample_count), blocks_per_sample)
        self.movable = self.block_of_position >= 0

    def permuted_labels(self, generator: np.random.Generator) -> np.ndarray:
        """Deal the pooled full blocks back to the seeds at random."""

        labels = self.labels.copy()
        if self.slot_owner.size == 0:
            return labels
        new_owner = np.empty(self.slot_owner.size, dtype=np.int64)
        new_owner[generator.permutation(self.slot_owner.size)] = self.slot_owner
        labels[self.movable] = new_owner[self.block_of_position[self.movable]]
        return labels

    def statistics(self, labels: np.ndarray, counts: np.ndarray) -> dict[str, float]:
        """Return the raw k-sample statistics for one labelling.

        ``counts`` must be :meth:`counts_by_distinct_value` of ``labels``; it
        is passed in so one permutation tabulates the labels only once.
        """

        return {
            ANDERSON_DARLING_TEST: self._anderson_darling(counts),
            KRUSKAL_WALLIS_TEST: self._kruskal_wallis(labels),
            BROWN_FORSYTHE_TEST: self._brown_forsythe(labels),
        }

    def ks_statistic(self, counts: np.ndarray, first: int, second: int) -> float:
        """Return the two-sample K-S ``D`` between two labelled samples.

        The empirical distribution functions only jump at pooled values, so
        the supremum over the pooled distinct values equals the supremum over
        the two samples' own values, which is what SciPy computes.
        """

        first_cdf = np.cumsum(counts[first]) / self.sizes[first]
        second_cdf = np.cumsum(counts[second]) / self.sizes[second]
        return float(np.max(np.abs(first_cdf - second_cdf)))

    def counts_by_distinct_value(self, labels: np.ndarray) -> np.ndarray:
        """Return ``f_ij``: how often sample ``i`` takes distinct value ``j``."""

        labels_sorted = labels[self.order]
        flat = labels_sorted * self.distinct_value_count + self.value_index
        return np.bincount(
            flat,
            minlength=self.sample_count * self.distinct_value_count,
        ).reshape(self.sample_count, self.distinct_value_count)

    def _anderson_darling(self, counts: np.ndarray) -> float:
        """Scholz & Stephens (1987, JASA 82) midrank statistic ``A2akN``.

        The midrank form is required because simulated prices move on a tick
        grid, so tied log returns (zero returns above all) are common. This is
        the quantity SciPy's ``anderson_ksamp`` standardises before reporting.
        """

        total = float(self.total)
        multiplicity = self.multiplicity.astype(float)
        below_midpoint = np.cumsum(multiplicity) - multiplicity / 2.0
        denominator = below_midpoint * (total - below_midpoint) - total * multiplicity / 4.0
        statistic = 0.0
        for sample in range(self.sample_count):
            sample_counts = counts[sample].astype(float)
            sample_midpoint = np.cumsum(sample_counts) - sample_counts / 2.0
            inner = (
                multiplicity
                / total
                * (total * sample_midpoint - below_midpoint * self.sizes[sample]) ** 2
                / denominator
            )
            statistic += float(inner.sum()) / float(self.sizes[sample])
        return statistic * (total - 1.0) / total

    def _kruskal_wallis(self, labels: np.ndarray) -> float:
        """Return ``sum_i R_i^2 / n_i``, which ``H`` is increasing in.

        With ``N`` and the tie pattern fixed, ``H = 12 / (N (N + 1)) * S
        - 3 (N + 1)`` divided by the constant tie correction, so ``S`` orders
        permutations exactly as ``H`` does.
        """

        rank_sums = np.bincount(labels, weights=self.midranks, minlength=self.sample_count)
        return float(np.sum(rank_sums**2 / self.sizes))

    def _brown_forsythe(self, labels: np.ndarray) -> float:
        # Every permutation keeps each seed's sample size, so sorting the
        # positions by label and splitting at the original boundaries
        # regroups the values. A 16-bit key lets NumPy use radix sort.
        sort_key = labels.astype(np.int16) if self.sample_count < 2**15 else labels
        grouped = self.values[np.argsort(sort_key, kind="stable")]
        groups = np.split(grouped, self.group_boundaries)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            statistic, _ = stats.levene(*groups, center="median")
        return float(statistic)
