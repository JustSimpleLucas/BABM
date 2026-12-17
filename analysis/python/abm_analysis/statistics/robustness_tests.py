"""Cross-seed inferential tests for seed-robustness analysis.

The seed-robustness report asks one central question: do replicated runs that
differ only in the random seed produce statistically indistinguishable market
behaviour? The tests in this module address that question from three angles:

- distribution equality across seeds (Anderson-Darling k-sample,
  Kruskal-Wallis for location, Brown-Forsythe for dispersion),
- a summary of the pairwise two-sample Kolmogorov-Smirnov table already
  computed by :mod:`abm_analysis.statistics.diagnostics`,
- per-seed stationarity of log returns, judged by the Augmented Dickey-Fuller
  and KPSS tests together.

The distribution tests assume independent observations, which clustered
returns violate, so their p-values are calibrated by block permutation (see
:mod:`abm_analysis.statistics.block_permutation`); the asymptotic p-values are
kept beside them for comparison. All tests are diagnostic evidence, not
proofs: under the null hypothesis that every seed draws from the same
data-generating process, occasional rejections at the 5% level are expected,
and the pairwise K-S statistics share samples so the tests are not
independent. The report prose carries these caveats.
"""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd
from scipy import stats
from statsmodels.tools.sm_exceptions import InterpolationWarning
from statsmodels.tsa.stattools import adfuller, kpss

from abm_analysis.statistics.block_permutation import (
    ANDERSON_DARLING_TEST,
    BLOCK_PERMUTATION_SEED,
    BROWN_FORSYTHE_TEST,
    DEFAULT_PERMUTATION_COUNT,
    KRUSKAL_WALLIS_TEST,
    BlockPermutationNull,
    block_permutation_null,
)
from abm_analysis.statistics.diagnostics import SIGNIFICANCE_LEVEL


# Minimum finite log-return observations per series before a test is run.
# This matches the floor used by ``diagnose_return_series`` so that the same
# runs are either included in or excluded from every statistical layer.
MINIMUM_OBSERVATIONS_PER_SERIES = 50

# SciPy caps the Anderson-Darling k-sample p-value to this interval because
# the reference tables in Scholz & Stephens (1987) only cover interior
# significance levels. Capped values must be displayed as bounds, not as
# exact probabilities.
ANDERSON_DARLING_P_VALUE_FLOOR = 0.001
ANDERSON_DARLING_P_VALUE_CAP = 0.25

# statsmodels interpolates KPSS p-values from the critical-value table of
# Kwiatkowski et al. (1992, Table 1), which spans 1% to 10%. Outside that range
# the reported value is the table edge, a bound rather than a probability. The
# 5% decision is never affected because 0.05 lies inside the table.
KPSS_P_VALUE_FLOOR = 0.01
KPSS_P_VALUE_CAP = 0.10

# Per-seed stationarity conclusions from the ADF and KPSS decisions together
# (confirmatory analysis; Maddala & Kim, 1998, "Unit Roots, Cointegration, and
# Structural Change", sec. 4.5). The two tests have opposite null hypotheses,
# so only agreement is conclusive.
STATIONARY = "stationary"
UNIT_ROOT = "unit_root"
CONFLICTING = "conflicting"
INCONCLUSIVE = "inconclusive"

# How the ``p_value`` of a distribution test was obtained.
BLOCK_PERMUTATION_METHOD = "block_permutation"


def summarise_pairwise_ks(
    pairwise_ks: pd.DataFrame,
    *,
    significance_level: float = SIGNIFICANCE_LEVEL,
) -> dict[str, object]:
    """Summarise the pairwise K-S table into cross-seed stability metrics.

    Under the null hypothesis that all seeds share one return distribution,
    roughly ``1 - significance_level`` of the pairwise tests should fail to
    reject. The ``insignificant_share`` therefore acts as a distributional
    stability score across seeds. The pairs are not independent (each run
    appears in many pairs), so the share is a descriptive summary rather than
    an exact test.

    The block-permutation p-values of
    :func:`add_block_permutation_ks_p_values` are used when the table carries
    them, because the asymptotic K-S p-value assumes independent returns;
    ``p_value_method`` records which p-value the share is based on.
    """

    summary: dict[str, object] = {
        "pair_count": 0,
        "mean_ks_statistic": np.nan,
        "median_ks_statistic": np.nan,
        "insignificant_share": np.nan,
        "p_value_method": "",
    }
    if pairwise_ks.empty or "ks_statistic" not in pairwise_ks.columns:
        return summary

    p_value_column = "ks_p_value"
    method = "asymptotic"
    if (
        "ks_block_permutation_p_value" in pairwise_ks.columns
        and pd.to_numeric(pairwise_ks["ks_block_permutation_p_value"], errors="coerce")
        .notna()
        .any()
    ):
        p_value_column = "ks_block_permutation_p_value"
        method = BLOCK_PERMUTATION_METHOD

    statistics = pd.to_numeric(pairwise_ks["ks_statistic"], errors="coerce")
    p_values = pd.to_numeric(pairwise_ks.get(p_value_column), errors="coerce")
    finite_mask = statistics.notna() & p_values.notna()
    if not finite_mask.any():
        return summary

    statistics = statistics[finite_mask]
    p_values = p_values[finite_mask]
    summary["pair_count"] = int(len(statistics))
    summary["mean_ks_statistic"] = float(statistics.mean())
    summary["median_ks_statistic"] = float(statistics.median())
    summary["insignificant_share"] = float((p_values > significance_level).mean())
    summary["p_value_method"] = method
    return summary


def add_block_permutation_ks_p_values(
    pairwise_ks: pd.DataFrame,
    permutation_null: BlockPermutationNull | None,
) -> pd.DataFrame:
    """Attach a dependence-robust p-value to every pairwise K-S statistic.

    Each pair's observed ``D`` is compared with the pooled block-permutation
    null of ``D`` (one random seed pair per permutation). Under the null
    hypothesis, every pair of equally long replications shares that null
    distribution, so one pooled null serves the whole table; replications of
    one configuration have the same number of steps, which makes this exact
    up to the occasional dropped non-finite return.
    """

    result = pairwise_ks.copy()
    if result.empty:
        return result
    if permutation_null is None or permutation_null.ks_pair_null.size == 0:
        result["ks_block_permutation_p_value"] = np.nan
        return result
    statistics = pd.to_numeric(result["ks_statistic"], errors="coerce")
    result["ks_block_permutation_p_value"] = [
        permutation_null.ks_p_value(float(value)) if pd.notna(value) else np.nan
        for value in statistics
    ]
    return result


def build_cross_seed_permutation_null(
    return_series_by_run: dict[str, pd.Series],
    *,
    block_length: int | None = None,
    permutation_count: int = DEFAULT_PERMUTATION_COUNT,
    seed: int = BLOCK_PERMUTATION_SEED,
) -> BlockPermutationNull | None:
    """Compute the block-permutation null for the usable series of one stratum.

    The usable series and their order are exactly those of
    :func:`build_cross_seed_distribution_tests`, so the returned null can be
    handed to it and to :func:`add_block_permutation_ks_p_values` without
    being computed twice. Returns ``None`` when fewer than two series are
    usable.
    """

    ordered_samples = _usable_ordered_samples(return_series_by_run)
    if len(ordered_samples) < 2:
        return None
    return block_permutation_null(
        ordered_samples,
        block_length=block_length,
        permutation_count=permutation_count,
        seed=seed,
    )


def build_cross_seed_distribution_tests(
    return_series_by_run: dict[str, pd.Series],
    *,
    significance_level: float = SIGNIFICANCE_LEVEL,
    permutation_null: BlockPermutationNull | None = None,
    block_length: int | None = None,
    permutation_count: int = DEFAULT_PERMUTATION_COUNT,
    seed: int = BLOCK_PERMUTATION_SEED,
) -> pd.DataFrame:
    """Test whether log-return distributions are equal across seeds.

    Three complementary k-sample tests are reported so a rejection can be
    attributed to a specific distributional feature:

    - Anderson-Darling k-sample: sensitive to any distributional difference,
      with extra weight in the tails (Scholz & Stephens, 1987).
    - Kruskal-Wallis: rank-based test of equal location, robust to the
      heavy tails expected in simulated returns.
    - Brown-Forsythe (Levene with median centring): equality of dispersion,
      chosen over mean-centred Levene because return distributions are
      leptokurtic (Brown & Forsythe, 1974).

    ``p_value`` is the block-permutation p-value, which allows for the serial
    dependence of returns; the verdict layer judges it. SciPy's asymptotic
    p-value, valid only for independent observations, is kept as
    ``asymptotic_p_value`` so the effect of the correction stays visible.

    Args:
        return_series_by_run: Log-return series keyed by run, one per seed.
        significance_level: Level of the ``rejects_null`` decision.
        permutation_null: A null already computed by
            :func:`build_cross_seed_permutation_null` for the same series;
            computed here when ``None``.
        block_length: Block length when the null is computed here; ``None``
            cuts each series into ten blocks (see
            :func:`abm_analysis.statistics.block_permutation.select_block_length`).
        permutation_count: Permutations when the null is computed here.
        seed: Permutation seed when the null is computed here.

    Returns:
        One row per test, or an empty frame when fewer than two usable series
        exist; a run is usable when it has at least
        ``MINIMUM_OBSERVATIONS_PER_SERIES`` finite log returns.
    """

    ordered_samples = _usable_ordered_samples(return_series_by_run)
    if len(ordered_samples) < 2:
        return pd.DataFrame()

    null = (
        permutation_null
        if permutation_null is not None
        else block_permutation_null(
            ordered_samples,
            block_length=block_length,
            permutation_count=permutation_count,
            seed=seed,
        )
    )
    shared_fields = {
        "sample_count": len(ordered_samples),
        "min_observations": int(min(len(values) for values in ordered_samples)),
        "max_observations": int(max(len(values) for values in ordered_samples)),
        "significance_level": significance_level,
        "p_value_method": BLOCK_PERMUTATION_METHOD,
        "block_length": null.block_length,
        "permutation_count": null.permutation_count,
    }

    rows = [
        _anderson_darling_row(ordered_samples, shared_fields),
        _kruskal_wallis_row(ordered_samples, shared_fields),
        _brown_forsythe_row(ordered_samples, shared_fields),
    ]
    return pd.DataFrame(
        [_apply_permutation_p_value(row, null, significance_level) for row in rows]
    )


def build_stationarity_table(
    return_series_by_run: dict[str, pd.Series],
    seed_by_run: dict[str, object] | None = None,
    *,
    regression: str = "c",
    autolag: str = "AIC",
    kpss_regression: str = "c",
    significance_level: float = SIGNIFICANCE_LEVEL,
) -> pd.DataFrame:
    """Test each seed's log returns for stationarity with ADF and KPSS.

    Stationary log returns are a prerequisite for the moment-based robustness
    metrics (means, variances, kurtosis) to be well defined, so the table
    verifies stationarity seed by seed. The Augmented Dickey-Fuller test
    (Dickey & Fuller, 1979) has a unit root as its null and rejects it almost
    by construction for returns, so on its own it says little. The KPSS test
    (Kwiatkowski, Phillips, Schmidt & Shin, 1992, J. Econometrics 54) reverses
    the hypotheses: its null is level stationarity, with the long-run variance
    estimated by a Bartlett kernel and the data-dependent bandwidth of Hobijn,
    Franses & Ooms (2004, Statistica Neerlandica 58). A seed counts as
    ``stationary`` only when ADF rejects a unit root *and* KPSS does not
    reject stationarity.

    Returns:
        One row per run with both tests' statistics, p-values and decisions,
        the joint ``stationarity_conclusion``, and a ``status``.
    """

    rows: list[dict[str, object]] = []
    for run_id in sorted(return_series_by_run):
        values = _finite_values(return_series_by_run[run_id])
        row: dict[str, object] = {
            "run_id": run_id,
            "seed": (seed_by_run or {}).get(run_id, pd.NA),
            "n_observations": int(len(values)),
            "status": "completed",
        }
        if len(values) < MINIMUM_OBSERVATIONS_PER_SERIES:
            row.update(_missing_stationarity_fields("insufficient_observations"))
            rows.append(row)
            continue
        if np.std(values) <= 0:
            row.update(_missing_stationarity_fields("degenerate_series"))
            rows.append(row)
            continue

        adf_statistic, adf_p_value, used_lag, _, critical_values, _ = adfuller(
            values,
            regression=regression,
            autolag=autolag,
        )
        with warnings.catch_warnings():
            # Raised when the statistic falls outside the tabulated range;
            # the bound is recorded in ``kpss_p_value_is_bounded`` instead.
            warnings.simplefilter("ignore", InterpolationWarning)
            kpss_statistic, kpss_p_value, kpss_lags, _ = kpss(
                values,
                regression=kpss_regression,
                nlags="auto",
            )
        rejects_unit_root = bool(float(adf_p_value) < significance_level)
        rejects_stationarity = bool(float(kpss_p_value) < significance_level)
        row.update(
            {
                "adf_statistic": float(adf_statistic),
                "adf_p_value": float(adf_p_value),
                "used_lag": int(used_lag),
                "adf_critical_value_5pct": float(critical_values.get("5%", np.nan)),
                "rejects_unit_root": rejects_unit_root,
                "kpss_statistic": float(kpss_statistic),
                "kpss_p_value": float(kpss_p_value),
                "kpss_p_value_is_bounded": bool(
                    float(kpss_p_value) <= KPSS_P_VALUE_FLOOR
                    or float(kpss_p_value) >= KPSS_P_VALUE_CAP
                ),
                "kpss_lags": int(kpss_lags),
                "rejects_stationarity": rejects_stationarity,
                "stationarity_conclusion": _stationarity_conclusion(
                    rejects_unit_root,
                    rejects_stationarity,
                ),
            }
        )
        rows.append(row)
    return pd.DataFrame(rows)


def summarise_stationarity(
    stationarity_table: pd.DataFrame,
    *,
    significance_level: float = SIGNIFICANCE_LEVEL,
) -> dict[str, float]:
    """Summarise per-seed stationarity outcomes into cross-seed rates.

    Returns:
        ``tested_seed_count``; ``adf_rejection_rate`` (share rejecting a unit
        root); ``kpss_non_rejection_rate`` (share not rejecting stationarity);
        ``confirmed_stationary_rate`` (share where both agree on stationarity),
        which the verdict judges; and the ``significance_level`` used.
    """

    summary: dict[str, float] = {
        "tested_seed_count": 0,
        "adf_rejection_rate": np.nan,
        "kpss_non_rejection_rate": np.nan,
        "confirmed_stationary_rate": np.nan,
        "significance_level": significance_level,
    }
    if stationarity_table.empty or "stationarity_conclusion" not in stationarity_table.columns:
        return summary

    completed = stationarity_table[stationarity_table["status"] == "completed"]
    if completed.empty:
        return summary

    summary["tested_seed_count"] = int(len(completed))
    summary["adf_rejection_rate"] = float(completed["rejects_unit_root"].astype(bool).mean())
    summary["kpss_non_rejection_rate"] = float(
        (~completed["rejects_stationarity"].astype(bool)).mean()
    )
    summary["confirmed_stationary_rate"] = float(
        (completed["stationarity_conclusion"] == STATIONARY).mean()
    )
    return summary


def _stationarity_conclusion(rejects_unit_root: bool, rejects_stationarity: bool) -> str:
    if rejects_unit_root and not rejects_stationarity:
        return STATIONARY
    if not rejects_unit_root and rejects_stationarity:
        return UNIT_ROOT
    if rejects_unit_root and rejects_stationarity:
        # Both nulls rejected: typical of long memory, structural breaks or
        # strong conditional heteroskedasticity rather than of a unit root.
        return CONFLICTING
    return INCONCLUSIVE


def _missing_stationarity_fields(status: str) -> dict[str, object]:
    return {
        "adf_statistic": np.nan,
        "adf_p_value": np.nan,
        "used_lag": np.nan,
        "adf_critical_value_5pct": np.nan,
        "rejects_unit_root": pd.NA,
        "kpss_statistic": np.nan,
        "kpss_p_value": np.nan,
        "kpss_p_value_is_bounded": pd.NA,
        "kpss_lags": np.nan,
        "rejects_stationarity": pd.NA,
        "stationarity_conclusion": "",
        "status": status,
    }


def _anderson_darling_row(
    samples: list[np.ndarray],
    shared_fields: dict[str, object],
) -> dict[str, object]:
    row: dict[str, object] = {
        "test_name": ANDERSON_DARLING_TEST,
        "null_hypothesis": "All seeds draw log returns from the same distribution.",
        **shared_fields,
    }
    try:
        with warnings.catch_warnings():
            # SciPy warns when it caps the p-value to its tabulated range;
            # the capping is detected numerically below instead.
            warnings.simplefilter("ignore")
            result = stats.anderson_ksamp(samples)
    except ValueError as exc:
        return _degenerate_test_row(row, exc)

    p_value = float(result.significance_level)
    is_capped = (
        p_value <= ANDERSON_DARLING_P_VALUE_FLOOR
        or p_value >= ANDERSON_DARLING_P_VALUE_CAP
    )
    row.update(
        {
            "statistic": float(result.statistic),
            "asymptotic_p_value": p_value,
            "asymptotic_p_value_display": _format_capped_p_value(p_value, is_capped),
            "asymptotic_p_value_is_capped": is_capped,
            "status": "completed",
        }
    )
    return row


def _kruskal_wallis_row(
    samples: list[np.ndarray],
    shared_fields: dict[str, object],
) -> dict[str, object]:
    row: dict[str, object] = {
        "test_name": KRUSKAL_WALLIS_TEST,
        "null_hypothesis": "All seeds share the same log-return location (median).",
        **shared_fields,
    }
    try:
        with warnings.catch_warnings():
            # Constant samples make SciPy divide by zero before it returns a
            # NaN statistic; degeneracy is detected from that NaN instead.
            warnings.simplefilter("ignore", RuntimeWarning)
            statistic, p_value = stats.kruskal(*samples)
    except ValueError as exc:
        return _degenerate_test_row(row, exc)
    return _completed_test_row(row, float(statistic), float(p_value))


def _brown_forsythe_row(
    samples: list[np.ndarray],
    shared_fields: dict[str, object],
) -> dict[str, object]:
    row: dict[str, object] = {
        "test_name": BROWN_FORSYTHE_TEST,
        "null_hypothesis": "All seeds share the same log-return dispersion (variance).",
        **shared_fields,
    }
    try:
        with warnings.catch_warnings():
            # Same NaN-based degeneracy detection as the Kruskal-Wallis row.
            warnings.simplefilter("ignore", RuntimeWarning)
            statistic, p_value = stats.levene(*samples, center="median")
    except ValueError as exc:
        return _degenerate_test_row(row, exc)
    return _completed_test_row(row, float(statistic), float(p_value))


def _completed_test_row(
    row: dict[str, object],
    statistic: float,
    p_value: float,
) -> dict[str, object]:
    # SciPy signals some degenerate inputs (for example constant samples in
    # Levene's test) with NaN statistics instead of raising, so the same
    # degenerate status must be applied here as in the except branches.
    if not (np.isfinite(statistic) and np.isfinite(p_value)):
        return _degenerate_test_row(
            row,
            ValueError("Test statistic is undefined for the provided samples."),
        )
    row.update(
        {
            "statistic": statistic,
            "asymptotic_p_value": p_value,
            "asymptotic_p_value_display": _format_p_value(p_value),
            "asymptotic_p_value_is_capped": False,
            "status": "completed",
        }
    )
    return row


def _apply_permutation_p_value(
    row: dict[str, object],
    null: BlockPermutationNull,
    significance_level: float,
) -> dict[str, object]:
    """Set the judged ``p_value`` of a test row from the permutation null."""

    p_value = null.p_value(str(row["test_name"])) if row["status"] == "completed" else np.nan
    if not np.isfinite(p_value):
        row.update(
            {
                "p_value": np.nan,
                "p_value_display": "not available",
                "p_value_is_capped": False,
                "rejects_null": pd.NA,
            }
        )
        return row
    # The smallest attainable value means no permutation was as extreme as
    # the data, so the true p-value is only bounded above by it.
    is_capped = p_value <= null.minimum_p_value * (1.0 + 1.0e-9)
    row.update(
        {
            "p_value": p_value,
            "p_value_display": (
                f"<= {null.minimum_p_value:.3g}" if is_capped else _format_p_value(p_value)
            ),
            "p_value_is_capped": is_capped,
            "rejects_null": bool(p_value < significance_level),
        }
    )
    return row


def _degenerate_test_row(row: dict[str, object], exc: Exception) -> dict[str, object]:
    # SciPy raises ValueError when samples are constant or otherwise leave the
    # test statistic undefined; this is a data property, not an analysis bug.
    row.update(
        {
            "statistic": np.nan,
            "asymptotic_p_value": np.nan,
            "asymptotic_p_value_display": "not available",
            "asymptotic_p_value_is_capped": False,
            "status": "degenerate_samples",
            "status_message": str(exc),
        }
    )
    return row


def _format_capped_p_value(p_value: float, is_capped: bool) -> str:
    if not is_capped:
        return _format_p_value(p_value)
    if p_value <= ANDERSON_DARLING_P_VALUE_FLOOR:
        return f"<= {ANDERSON_DARLING_P_VALUE_FLOOR:g}"
    return f">= {ANDERSON_DARLING_P_VALUE_CAP:g}"


def _format_p_value(p_value: float) -> str:
    if not np.isfinite(p_value):
        return "not available"
    if p_value != 0 and abs(p_value) < 0.001:
        return f"{p_value:.3e}"
    return f"{p_value:.4f}"


def _usable_ordered_samples(return_series_by_run: dict[str, pd.Series]) -> list[np.ndarray]:
    """Return the finite series long enough to test, ordered by run id."""

    samples = {
        run_id: _finite_values(series)
        for run_id, series in return_series_by_run.items()
    }
    return [
        samples[run_id]
        for run_id in sorted(samples)
        if len(samples[run_id]) >= MINIMUM_OBSERVATIONS_PER_SERIES
    ]


def _finite_values(series: pd.Series) -> np.ndarray:
    values = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    return values[np.isfinite(values)]
