from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from abm_analysis.archive.data import discover_run_directories
from abm_analysis.statistics.diagnostics import (
    VERDICT_NOT_SUPPORTED,
    VERDICT_PARTIAL,
    VERDICT_SUPPORTED,
    VERDICT_TOKENS,
    VERDICT_UNAVAILABLE,
    _interpret_autocorrelation,
    _interpret_fat_tails,
    _interpret_volatility_clustering,
    build_pairwise_ks_table,
    build_return_series_by_run,
    diagnose_return_series,
    run_stylised_fact_diagnostics,
)
from abm_analysis.statistics.robustness import build_seed_robustness_summary
from abm_analysis.statistics.stress import annotate_stress_regimes

from abm_test_helpers import make_synthetic_experiment


def test_stylised_fact_diagnostics_emit_required_columns(tmp_path: Path) -> None:
    experiment_dir = make_synthetic_experiment(tmp_path)
    run_dir = discover_run_directories(experiment_dir)[0]

    diagnostics = run_stylised_fact_diagnostics(run_dir)

    required_columns = {
        "run_id",
        "observation_count",
        "jarque_bera_p_value",
        "minimum_ljung_box_p_value",
        "minimum_arch_lm_p_value",
        "garch_available",
        "autocorrelation_conclusion",
        "autocorrelation_verdict",
        "fat_tail_conclusion",
        "fat_tail_verdict",
        "volatility_clustering_conclusion",
        "volatility_clustering_verdict",
    }
    assert required_columns.issubset(diagnostics)
    assert diagnostics["diagnostic_status"] == "completed"
    assert np.isfinite(diagnostics["jarque_bera_p_value"])
    assert np.isfinite(diagnostics["minimum_ljung_box_p_value"])
    assert np.isfinite(diagnostics["minimum_arch_lm_p_value"])
    for verdict_column in (
        "autocorrelation_verdict",
        "fat_tail_verdict",
        "volatility_clustering_verdict",
    ):
        assert diagnostics[verdict_column] in VERDICT_TOKENS


# --------------------------------------------------------------------------
# Verdict tokens
#
# The dashboard colours a stylised-fact card from the verdict token, so the token
# is pinned here for every branch of every interpretation. The sentences are
# pinned too where other code reads them: calibration scoring matches the
# "Consistent with ..." prefix.
# --------------------------------------------------------------------------

SIGNIFICANCE = 0.05


@pytest.mark.parametrize(
    ("excess_kurtosis", "jarque_bera_p_value", "conclusion", "verdict"),
    [
        (1.4, 0.001, "Consistent with fat-tailed returns", VERDICT_SUPPORTED),
        (
            0.4,
            0.40,
            "Positive excess kurtosis, but normality is not rejected",
            VERDICT_PARTIAL,
        ),
        (
            -0.7,
            0.001,
            "Normality is rejected, but returns are not fat-tailed (excess kurtosis ≤ 0)",
            VERDICT_NOT_SUPPORTED,
        ),
        (-0.1, 0.40, "Fat-tail evidence is weak or mixed", VERDICT_NOT_SUPPORTED),
    ],
)
def test_fat_tail_verdict_follows_the_sign_of_excess_kurtosis(
    excess_kurtosis: float, jarque_bera_p_value: float, conclusion: str, verdict: str
) -> None:
    interpretation = _interpret_fat_tails(excess_kurtosis, jarque_bera_p_value, SIGNIFICANCE)

    assert interpretation.conclusion == conclusion
    assert interpretation.verdict == verdict


def test_rejecting_normality_with_negative_excess_kurtosis_is_not_credited_as_fat_tails() -> None:
    """The case that read "fat-tail evidence is mixed", in amber, although the tails were thin."""

    interpretation = _interpret_fat_tails(-0.7192, 1.0e-6, SIGNIFICANCE)

    assert interpretation.verdict == VERDICT_NOT_SUPPORTED
    assert "not fat-tailed" in interpretation.conclusion
    assert "mixed" not in interpretation.conclusion


def test_autocorrelation_verdict_covers_each_outcome() -> None:
    absent = _interpret_autocorrelation(0.40, SIGNIFICANCE)
    present = _interpret_autocorrelation(0.001, SIGNIFICANCE)
    missing = _interpret_autocorrelation(np.nan, SIGNIFICANCE)

    assert absent == ("Consistent with absence of autocorrelation", VERDICT_SUPPORTED)
    assert present == ("Evidence of return autocorrelation", VERDICT_NOT_SUPPORTED)
    assert missing.verdict == VERDICT_UNAVAILABLE


@pytest.mark.parametrize(
    ("arch_p_value", "garch_available", "alpha", "beta", "conclusion", "verdict"),
    [
        (0.001, True, 0.10, 0.80, "Consistent with volatility clustering", VERDICT_SUPPORTED),
        (
            0.001,
            False,
            np.nan,
            np.nan,
            "ARCH evidence supports volatility clustering",
            VERDICT_PARTIAL,
        ),
        (
            0.40,
            True,
            0.10,
            0.80,
            "GARCH persistence exists, but ARCH evidence is weak",
            VERDICT_PARTIAL,
        ),
        (0.40, False, np.nan, np.nan, "Volatility-clustering evidence is weak", VERDICT_NOT_SUPPORTED),
    ],
)
def test_volatility_clustering_verdict_needs_both_arch_and_garch_for_full_support(
    arch_p_value: float,
    garch_available: bool,
    alpha: float,
    beta: float,
    conclusion: str,
    verdict: str,
) -> None:
    interpretation = _interpret_volatility_clustering(
        arch_p_value, garch_available, alpha, beta, SIGNIFICANCE
    )

    assert interpretation.conclusion == conclusion
    assert interpretation.verdict == verdict


def test_uniform_returns_are_reported_as_thin_tailed_not_mixed() -> None:
    """Uniform returns have excess kurtosis of -1.2, and 2,000 of them reject normality."""

    returns = pd.Series(np.random.default_rng(7).uniform(-0.03, 0.03, 2000))

    result = diagnose_return_series("uniform", returns)

    assert result["excess_kurtosis"] < 0
    assert result["jarque_bera_p_value"] < SIGNIFICANCE
    assert result["fat_tail_verdict"] == VERDICT_NOT_SUPPORTED
    assert "not fat-tailed" in result["fat_tail_conclusion"]


def test_student_t_returns_are_reported_as_fat_tailed() -> None:
    """A Student-t with five degrees of freedom has excess kurtosis of 6."""

    returns = pd.Series(np.random.default_rng(7).standard_t(5, 4000) * 0.01)

    result = diagnose_return_series("student_t", returns)

    assert result["fat_tail_verdict"] == VERDICT_SUPPORTED
    assert result["fat_tail_conclusion"] == "Consistent with fat-tailed returns"
    for verdict_column in (
        "autocorrelation_verdict",
        "fat_tail_verdict",
        "volatility_clustering_verdict",
    ):
        assert result[verdict_column] in VERDICT_TOKENS


def test_a_series_too_short_to_diagnose_carries_no_verdict() -> None:
    """Without a verdict the dashboard reports the fact as unavailable, never as a guess."""

    result = diagnose_return_series("short", pd.Series(np.linspace(-0.01, 0.01, 20)))

    assert result["diagnostic_status"] == "insufficient_observations"
    assert "fat_tail_verdict" not in result


def test_pairwise_ks_table_compares_return_distributions(tmp_path: Path) -> None:
    experiment_dir = make_synthetic_experiment(tmp_path)
    run_dirs = discover_run_directories(experiment_dir)
    returns_by_run = build_return_series_by_run(run_dirs)

    pairwise = build_pairwise_ks_table(returns_by_run)

    assert len(pairwise) == 1
    assert pairwise.iloc[0]["status"] == "completed"
    assert 0 <= pairwise.iloc[0]["ks_statistic"] <= 1
    assert 0 <= pairwise.iloc[0]["ks_p_value"] <= 1


def test_stress_regime_detection_flags_volatility_spikes_and_drawdowns() -> None:
    low_volatility = np.full(45, 0.001)
    stress_shocks = np.array([0.06, -0.08, 0.07, -0.12, 0.03, -0.06, 0.04, -0.05, 0.02, -0.04])
    recovery = np.full(45, 0.001)
    returns = np.r_[low_volatility, stress_shocks, recovery]
    prices = 100.0 * np.exp(np.cumsum(returns))
    data = pd.DataFrame({"market_price": prices})

    annotated = annotate_stress_regimes(data, price_column="market_price")

    assert "rolling_volatility" in annotated.columns
    assert "drawdown" in annotated.columns
    assert annotated["stress_regime"].any()
    assert annotated.loc[45:55, "stress_regime"].mean() > 0


def test_seed_robustness_groups_replicates_by_condition_not_seed() -> None:
    runs_index = pd.DataFrame(
        [
            {
                "run_id": "run_seed_1",
                "seed": 1,
                "time_steps": 100,
                "num_fundamentalists": 20,
                "num_chartists": 30,
                "num_noise_traders": 5,
                "num_buy_and_hold_agents": 2,
                "buy_hold_target_risky_weight": 0.60,
                "control_prospect_theory_enabled": 1,
                "control_prospect_heterogeneity_enabled": 1,
                "social_enabled": 1,
                "short_selling_enabled": 1,
                "max_drawdown": 0.10,
            },
            {
                "run_id": "run_seed_2",
                "seed": 2,
                "time_steps": 100,
                "num_fundamentalists": 20,
                "num_chartists": 30,
                "num_noise_traders": 5,
                "num_buy_and_hold_agents": 2,
                "buy_hold_target_risky_weight": 0.60,
                "control_prospect_theory_enabled": 1,
                "control_prospect_heterogeneity_enabled": 1,
                "social_enabled": 1,
                "short_selling_enabled": 1,
                "max_drawdown": 0.20,
            },
        ]
    )
    diagnostics = pd.DataFrame(
        [
            {
                "run_id": "run_seed_1",
                "log_return_std_dev": 0.01,
                "excess_kurtosis": 1.0,
                "fat_tail_conclusion": "Consistent with fat-tailed returns",
                "volatility_clustering_conclusion": "Consistent with volatility clustering",
                "autocorrelation_conclusion": "Consistent with absence of autocorrelation",
            },
            {
                "run_id": "run_seed_2",
                "log_return_std_dev": 0.03,
                "excess_kurtosis": 3.0,
                "fat_tail_conclusion": "Consistent with fat-tailed returns",
                "volatility_clustering_conclusion": "Consistent with volatility clustering",
                "autocorrelation_conclusion": "Evidence of return autocorrelation",
            },
        ]
    )

    summary = build_seed_robustness_summary(runs_index, diagnostics)

    assert len(summary) == 1
    assert summary.iloc[0]["run_count"] == 2
    assert summary.iloc[0]["seed_count"] == 2
    # Tables and chart axes use the short identifier; the full key=value
    # listing survives in condition_description for CSV reproducibility.
    assert summary.iloc[0]["condition_id"] == "condition_1"
    assert "num_fundamentalists=20" in summary.iloc[0]["condition_description"]
    assert summary.iloc[0]["log_return_std_dev_mean"] == pytest.approx(0.02)
    assert summary.iloc[0]["fat_tail_success_rate"] == pytest.approx(1.0)
    assert summary.iloc[0]["weak_autocorrelation_success_rate"] == pytest.approx(0.5)
