from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from scipy import stats

from abm_analysis.statistics.multi_asset import asset_series_id
from abm_analysis.statistics.robustness import (
    _aggregate_metric,
    build_robustness_strata,
    build_seed_robustness_summary,
    student_t_critical_value,
)
from abm_analysis.statistics.robustness_tests import (
    STATIONARY,
    UNIT_ROOT,
    build_cross_seed_distribution_tests,
    build_stationarity_table,
    summarise_pairwise_ks,
    summarise_stationarity,
)
from abm_analysis.statistics.robustness_verdicts import (
    COV_BORDERLINE_THRESHOLD,
    COV_PASS_THRESHOLD,
    MINIMUM_SEEDS_FOR_VERDICTS,
    STRONG_REJECTION_P_VALUE,
    VerdictThresholds,
    build_robustness_verdicts,
    verdict_rows_for_display,
)
from abm_analysis.statistics.seed_convergence import (
    build_seed_convergence_table,
    final_relative_ci_half_widths,
)
from abm_analysis.statistics.stratified_robustness import build_stratified_robustness


def _same_distribution_series(count: int = 3, length: int = 300) -> dict[str, pd.Series]:
    rng = np.random.default_rng(20260708)
    return {
        f"run_{index}": pd.Series(rng.normal(0.0, 0.01, size=length))
        for index in range(count)
    }


def test_a_single_run_has_no_dispersion_to_report_which_is_not_zero_dispersion() -> None:
    """One run is not a perfectly stable result: its spread is undefined, so it is NaN."""

    summary = _aggregate_metric("max_drawdown", pd.Series([0.12]))

    assert summary["max_drawdown_count"] == 1
    assert summary["max_drawdown_mean"] == pytest.approx(0.12)
    assert summary["max_drawdown_median"] == pytest.approx(0.12)
    assert summary["max_drawdown_min"] == pytest.approx(0.12)
    assert summary["max_drawdown_max"] == pytest.approx(0.12)
    for undefined in ("std", "coefficient_of_variation", "ci95_lower", "ci95_upper"):
        assert np.isnan(summary[f"max_drawdown_{undefined}"]), undefined


def test_two_runs_have_a_sample_standard_deviation_and_an_interval() -> None:
    values = pd.Series([0.10, 0.20])

    summary = _aggregate_metric("max_drawdown", values)

    sample_std = float(np.std(values, ddof=1))
    assert summary["max_drawdown_std"] == pytest.approx(sample_std)
    assert summary["max_drawdown_coefficient_of_variation"] == pytest.approx(sample_std / 0.15)
    assert summary["max_drawdown_ci95_lower"] < 0.15 < summary["max_drawdown_ci95_upper"]


def test_confidence_intervals_use_the_student_t_critical_value() -> None:
    """With few seeds the normal 1.96 would understate the interval (Law, 2015)."""

    values = pd.Series([0.10, 0.20])

    summary = _aggregate_metric("max_drawdown", values)

    # t_{0.975, 1} = 12.706: two replications leave one degree of freedom.
    expected_half_width = 12.7062047 * float(np.std(values, ddof=1)) / np.sqrt(2)
    assert summary["max_drawdown_ci95_upper"] - 0.15 == pytest.approx(expected_half_width)
    assert student_t_critical_value(5) == pytest.approx(2.7764451)
    assert student_t_critical_value(10) == pytest.approx(2.2621572)
    assert np.isnan(student_t_critical_value(1))


def test_cross_seed_distribution_tests_complete_for_same_distribution() -> None:
    tests = build_cross_seed_distribution_tests(_same_distribution_series())

    assert set(tests["test_name"]) == {
        "anderson_darling_ksample",
        "kruskal_wallis",
        "levene_brown_forsythe",
    }
    assert set(tests["status"]) == {"completed"}
    assert tests["statistic"].apply(np.isfinite).all()
    assert tests["p_value"].apply(np.isfinite).all()
    assert (tests["sample_count"] == 3).all()
    # Same-distribution draws with a fixed generator seed must not reject.
    assert not tests["rejects_null"].any()


def test_anderson_darling_capped_p_value_is_displayed_as_bound() -> None:
    tests = build_cross_seed_distribution_tests(_same_distribution_series())
    ad_row = tests[tests["test_name"] == "anderson_darling_ksample"].iloc[0]

    # SciPy caps AD k-sample p-values to [0.001, 0.25]; identically
    # distributed samples land on the upper cap, which must be shown as a
    # bound rather than an exact probability.
    assert bool(ad_row["asymptotic_p_value_is_capped"])
    assert ad_row["asymptotic_p_value_display"] == ">= 0.25"


def test_distribution_tests_judge_the_block_permutation_p_value() -> None:
    """The verdict reads ``p_value``; the independence-based value stays beside it."""

    tests = build_cross_seed_distribution_tests(_same_distribution_series())

    assert set(tests["p_value_method"]) == {"block_permutation"}
    assert (tests["block_length"] >= 1).all()
    assert (tests["permutation_count"] == 199).all()
    assert tests["asymptotic_p_value"].apply(np.isfinite).all()
    # Monte Carlo p-values live on the grid (1 + m) / (B + 1).
    grid_positions = tests["p_value"] * 200 - 1
    assert np.allclose(grid_positions, np.round(grid_positions))


def test_a_location_shift_across_seeds_is_rejected() -> None:
    rng = np.random.default_rng(7)
    shifted = {
        "run_a": pd.Series(rng.normal(0.0, 0.01, size=400)),
        "run_b": pd.Series(rng.normal(0.0, 0.01, size=400)),
        "run_c": pd.Series(rng.normal(0.01, 0.01, size=400)),
    }

    tests = build_cross_seed_distribution_tests(shifted).set_index("test_name")

    assert tests.loc["kruskal_wallis", "p_value"] <= 0.01
    assert tests.loc["anderson_darling_ksample", "p_value"] <= 0.01
    assert bool(tests.loc["kruskal_wallis", "p_value_is_capped"])
    assert tests.loc["kruskal_wallis", "p_value_display"] == "<= 0.005"


def test_cross_seed_distribution_tests_flag_degenerate_samples() -> None:
    constant_series = {
        "run_a": pd.Series(np.zeros(120)),
        "run_b": pd.Series(np.zeros(120)),
    }

    tests = build_cross_seed_distribution_tests(constant_series)

    assert set(tests["status"]) == {"degenerate_samples"}
    assert tests["p_value"].isna().all()
    assert tests["asymptotic_p_value"].isna().all()


def test_cross_seed_distribution_tests_require_two_usable_series() -> None:
    rng = np.random.default_rng(1)
    single = {"run_a": pd.Series(rng.normal(size=200))}
    short_pair = {
        "run_a": pd.Series(rng.normal(size=200)),
        "run_b": pd.Series(rng.normal(size=10)),
    }

    assert build_cross_seed_distribution_tests(single).empty
    assert build_cross_seed_distribution_tests(short_pair).empty


def test_summarise_pairwise_ks_computes_share_and_means() -> None:
    pairwise = pd.DataFrame(
        {
            "ks_statistic": [0.1, 0.2, 0.3],
            "ks_p_value": [0.50, 0.01, 0.20],
        }
    )

    summary = summarise_pairwise_ks(pairwise)

    assert summary["pair_count"] == 3
    assert summary["mean_ks_statistic"] == pytest.approx(0.2)
    assert summary["median_ks_statistic"] == pytest.approx(0.2)
    assert summary["insignificant_share"] == pytest.approx(2.0 / 3.0)


def test_summarise_pairwise_ks_prefers_block_permutation_p_values() -> None:
    pairwise = pd.DataFrame(
        {
            "ks_statistic": [0.1, 0.2, 0.3],
            "ks_p_value": [0.01, 0.01, 0.01],
            "ks_block_permutation_p_value": [0.50, 0.30, 0.01],
        }
    )

    summary = summarise_pairwise_ks(pairwise)

    assert summary["insignificant_share"] == pytest.approx(2.0 / 3.0)
    assert summary["p_value_method"] == "block_permutation"


def test_summarise_pairwise_ks_handles_missing_results() -> None:
    summary = summarise_pairwise_ks(pd.DataFrame())

    assert summary["pair_count"] == 0
    assert np.isnan(summary["insignificant_share"])


def test_stationarity_is_confirmed_by_adf_and_kpss_for_white_noise() -> None:
    rng = np.random.default_rng(20260708)
    series_by_run = {
        "run_a": pd.Series(rng.normal(0.0, 0.01, size=400)),
        "run_b": pd.Series(rng.normal(0.0, 0.01, size=400)),
    }

    table = build_stationarity_table(series_by_run, {"run_a": 55, "run_b": 66})
    summary = summarise_stationarity(table)

    assert set(table["status"]) == {"completed"}
    assert table["rejects_unit_root"].all()
    assert not table["rejects_stationarity"].any()
    assert set(table["stationarity_conclusion"]) == {STATIONARY}
    assert list(table["seed"]) == [55, 66]
    assert summary["tested_seed_count"] == 2
    assert summary["adf_rejection_rate"] == pytest.approx(1.0)
    assert summary["kpss_non_rejection_rate"] == pytest.approx(1.0)
    assert summary["confirmed_stationary_rate"] == pytest.approx(1.0)


def test_a_random_walk_is_classified_as_a_unit_root() -> None:
    """KPSS rejects level stationarity where ADF cannot reject the unit root."""

    rng = np.random.default_rng(11)
    table = build_stationarity_table(
        {"run_a": pd.Series(np.cumsum(rng.normal(0.0, 0.01, size=600)))}
    )

    row = table.iloc[0]
    assert row["stationarity_conclusion"] == UNIT_ROOT
    assert bool(row["rejects_stationarity"])
    # The statistic lies beyond the KPSS table, so the p-value is a bound.
    assert bool(row["kpss_p_value_is_bounded"])
    assert summarise_stationarity(table)["confirmed_stationary_rate"] == pytest.approx(0.0)


def test_stationarity_reports_insufficient_observations_for_short_series() -> None:
    table = build_stationarity_table(
        {"run_a": pd.Series(np.random.default_rng(2).normal(size=20))}
    )

    assert table.iloc[0]["status"] == "insufficient_observations"
    assert np.isnan(table.iloc[0]["adf_p_value"])
    assert np.isnan(table.iloc[0]["kpss_p_value"])
    assert np.isnan(summarise_stationarity(table)["confirmed_stationary_rate"])


def test_seed_convergence_matches_manual_running_statistics() -> None:
    runs_index = pd.DataFrame(
        {
            "run_id": ["run_b", "run_a", "run_c"],
            "seed": [66, 55, 77],
            "max_drawdown": [0.2, 0.1, 0.3],
        }
    )

    table = build_seed_convergence_table(runs_index, pd.DataFrame(), metrics=("max_drawdown",))

    # Rows must accumulate in ascending seed order (55, 66, 77), not in the
    # frame's original order.
    assert list(table["newest_seed"]) == [55, 66, 77]
    assert list(table["seed_count"]) == [1, 2, 3]
    assert table.iloc[0]["running_mean"] == pytest.approx(0.1)
    assert np.isnan(table.iloc[0]["running_std"])
    assert np.isnan(table.iloc[0]["ci95_half_width"])
    assert table.iloc[1]["running_mean"] == pytest.approx(0.15)
    assert table.iloc[1]["running_std"] == pytest.approx(np.std([0.1, 0.2], ddof=1))
    assert table.iloc[2]["running_mean"] == pytest.approx(0.2)
    # Student-t with two degrees of freedom, the same interval as the summary.
    expected_half_width = (
        stats.t.ppf(0.975, df=2) * np.std([0.1, 0.2, 0.3], ddof=1) / np.sqrt(3)
    )
    assert table.iloc[2]["ci95_half_width"] == pytest.approx(expected_half_width)
    assert table.iloc[2]["relative_ci95_half_width"] == pytest.approx(expected_half_width / 0.2)

    final_widths = final_relative_ci_half_widths(table)
    assert final_widths["max_drawdown"] == pytest.approx(expected_half_width / 0.2)


def test_seed_convergence_requires_seed_column() -> None:
    runs_index = pd.DataFrame({"run_id": ["run_a"], "max_drawdown": [0.1]})

    assert build_seed_convergence_table(runs_index, pd.DataFrame()).empty


def _verdict_inputs(
    *,
    cov_value: float,
    success_rate: float,
    insignificant_share: float,
    rejection_rate: float,
) -> dict[str, object]:
    seed_summary = pd.DataFrame(
        [
            {
                "condition_id": "all_runs",
                "log_return_std_dev_coefficient_of_variation": cov_value,
                "excess_kurtosis_coefficient_of_variation": cov_value,
                "max_drawdown_coefficient_of_variation": cov_value,
                "total_traded_volume_coefficient_of_variation": cov_value,
                "fat_tail_success_rate": success_rate,
                "volatility_clustering_success_rate": success_rate,
                "weak_autocorrelation_success_rate": success_rate,
            }
        ]
    )
    distribution_tests = pd.DataFrame(
        [
            {
                "test_name": "kruskal_wallis",
                "null_hypothesis": "equal locations",
                "statistic": 1.0,
                "p_value": 0.60,
                "p_value_display": "0.6000",
                "status": "completed",
            }
        ]
    )
    ks_summary = {"pair_count": 10, "insignificant_share": insignificant_share}
    stationarity_summary = {
        "tested_seed_count": 10,
        "adf_rejection_rate": 1.0,
        "kpss_non_rejection_rate": rejection_rate,
        "confirmed_stationary_rate": rejection_rate,
    }
    convergence = pd.DataFrame(
        {
            "metric": ["log_return_std_dev", "excess_kurtosis", "max_drawdown"],
            "seed_count": [10, 10, 10],
            "relative_ci95_half_width": [0.05, 0.05, 0.05],
        }
    )
    return {
        "seed_summary": seed_summary,
        "distribution_tests": distribution_tests,
        "ks_summary": ks_summary,
        "stationarity_summary": stationarity_summary,
        "convergence_table": convergence,
    }


def test_verdicts_pass_borderline_and_fail_map_to_thresholds() -> None:
    passing = build_robustness_verdicts(
        **_verdict_inputs(
            cov_value=0.05,
            success_rate=0.9,
            insignificant_share=0.9,
            rejection_rate=1.0,
        ),
        seed_count=10,
    )
    assert set(passing["verdict"]) == {"pass"}

    borderline = build_robustness_verdicts(
        **_verdict_inputs(
            cov_value=0.2,
            success_rate=0.7,
            insignificant_share=0.6,
            rejection_rate=0.8,
        ),
        seed_count=10,
    )
    cov_rows = borderline[borderline["category"] == "metric_stability"]
    assert set(cov_rows["verdict"]) == {"borderline"}

    failing = build_robustness_verdicts(
        **_verdict_inputs(
            cov_value=0.5,
            success_rate=0.3,
            insignificant_share=0.2,
            rejection_rate=0.4,
        ),
        seed_count=10,
    )
    assert set(failing[failing["category"] == "metric_stability"]["verdict"]) == {"fail"}
    assert set(
        failing[failing["category"] == "stylised_fact_reproducibility"]["verdict"]
    ) == {"fail"}


def test_build_robustness_verdicts_accepts_custom_thresholds() -> None:
    inputs = _verdict_inputs(
        cov_value=0.05,
        success_rate=0.9,
        insignificant_share=0.9,
        rejection_rate=1.0,
    )

    default_verdicts = build_robustness_verdicts(**inputs, seed_count=10)
    explicit_default_verdicts = build_robustness_verdicts(
        **inputs,
        seed_count=10,
        thresholds=VerdictThresholds(),
    )
    pd.testing.assert_frame_equal(default_verdicts, explicit_default_verdicts)
    assert set(default_verdicts["verdict"]) == {"pass"}

    strict = build_robustness_verdicts(
        **inputs,
        seed_count=10,
        thresholds=VerdictThresholds(
            cov_pass=0.01,
            cov_borderline=0.02,
            success_rate_pass=0.95,
            success_rate_borderline=0.85,
        ),
    )
    assert set(strict[strict["category"] == "metric_stability"]["verdict"]) == {"fail"}
    assert set(
        strict[strict["category"] == "stylised_fact_reproducibility"]["verdict"]
    ) == {"borderline"}
    # Configured thresholds must self-document in the decision-rule text.
    cov_descriptions = strict[strict["category"] == "metric_stability"][
        "threshold_description"
    ]
    assert all("0.01" in description for description in cov_descriptions)
    # ...and in the structured rule, which is what the dashboard prints.
    strict_cov = strict[strict["category"] == "metric_stability"]
    assert set(strict_cov["pass_threshold"]) == {0.01}
    assert set(strict_cov["borderline_threshold"]) == {0.02}
    # Untouched criteria keep their default verdicts.
    assert set(strict[strict["category"] == "stationarity"]["verdict"]) == {"pass"}

    raised_minimum = build_robustness_verdicts(
        **inputs,
        seed_count=10,
        thresholds=VerdictThresholds(minimum_seeds_for_verdicts=12),
    )
    assert set(raised_minimum["verdict"]) == {"not_available"}


def test_verdicts_judge_one_stratum_per_call() -> None:
    """Pooling strata in one call would mix markets in the distribution tests."""

    inputs = _verdict_inputs(
        cov_value=0.05,
        success_rate=0.9,
        insignificant_share=0.9,
        rejection_rate=1.0,
    )
    inputs["seed_summary"] = pd.concat([inputs["seed_summary"]] * 2, ignore_index=True)

    with pytest.raises(ValueError, match="one stratum"):
        build_robustness_verdicts(**inputs, seed_count=10)


def test_stationarity_verdict_judges_the_joint_adf_kpss_rate() -> None:
    verdicts = build_robustness_verdicts(
        **_verdict_inputs(
            cov_value=0.05,
            success_rate=0.9,
            insignificant_share=0.9,
            rejection_rate=0.8,
        ),
        seed_count=10,
    )

    row = verdicts[verdicts["category"] == "stationarity"].iloc[0]
    assert row["criterion"] == "Log-return stationarity across seeds (ADF + KPSS)"
    assert row["metric_value"] == pytest.approx(0.8)
    assert row["verdict"] == "borderline"
    assert "KPSS accepts stationarity for 80%" in row["metric_display"]


def test_verdicts_are_not_available_below_minimum_seed_count() -> None:
    verdicts = build_robustness_verdicts(
        **_verdict_inputs(
            cov_value=0.05,
            success_rate=0.9,
            insignificant_share=0.9,
            rejection_rate=1.0,
        ),
        seed_count=MINIMUM_SEEDS_FOR_VERDICTS - 1,
    )

    assert set(verdicts["verdict"]) == {"not_available"}


def test_verdicts_tolerate_missing_inputs() -> None:
    verdicts = build_robustness_verdicts(
        pd.DataFrame(),
        pd.DataFrame(),
        {},
        {},
        pd.DataFrame(),
        seed_count=10,
    )

    assert not verdicts.empty
    assert set(verdicts["verdict"]) == {"not_available"}


def test_verdict_rows_carry_the_rule_as_numbers() -> None:
    """The cut-offs must be readable without parsing the prose description."""

    verdicts = build_robustness_verdicts(
        **_verdict_inputs(
            cov_value=0.15,
            success_rate=0.7,
            insignificant_share=0.9,
            rejection_rate=1.0,
        ),
        seed_count=10,
    )

    structured = {
        "statistic",
        "value_format",
        "comparison",
        "pass_threshold",
        "borderline_threshold",
        "sample_size",
        "sample_unit",
    }
    assert structured <= set(verdicts.columns)
    assert set(verdicts["comparison"]) == {"<=", ">="}
    assert set(verdicts["value_format"]) <= {"ratio", "share", "p_value"}
    assert (verdicts["statistic"] != "").all()

    cov_rows = verdicts[verdicts["category"] == "metric_stability"]
    assert set(cov_rows["comparison"]) == {"<="}
    assert set(cov_rows["pass_threshold"]) == {COV_PASS_THRESHOLD}
    assert set(cov_rows["borderline_threshold"]) == {COV_BORDERLINE_THRESHOLD}
    assert set(cov_rows["verdict"]) == {"borderline"}

    k_sample = verdicts[verdicts["criterion"].str.startswith("Cross-seed equality")]
    assert set(k_sample["value_format"]) == {"p_value"}
    assert set(k_sample["borderline_threshold"]) == {STRONG_REJECTION_P_VALUE}

    ks_share = verdicts[verdicts["criterion"].str.contains("pairwise K-S")].iloc[0]
    assert ks_share["sample_size"] == 10
    assert ks_share["sample_unit"] == "pairs"

    # The structured rule must reproduce the verdict the prose rule reached.
    for _, row in verdicts.iterrows():
        value = row["metric_value"]
        if pd.isna(value):
            assert row["verdict"] == "not_available"
            continue
        if row["comparison"] == "<=":
            expected = (
                "pass"
                if value <= row["pass_threshold"]
                else "borderline"
                if value <= row["borderline_threshold"]
                else "fail"
            )
        else:
            expected = (
                "pass"
                if value >= row["pass_threshold"]
                else "borderline"
                if value >= row["borderline_threshold"]
                else "fail"
            )
        assert row["verdict"] == expected, row["criterion"]


def test_verdict_rows_for_display_match_evidence_schema() -> None:
    verdicts = build_robustness_verdicts(
        **_verdict_inputs(
            cov_value=0.05,
            success_rate=0.9,
            insignificant_share=0.9,
            rejection_rate=1.0,
        ),
        seed_count=10,
    )

    cards = verdict_rows_for_display(verdicts)

    assert len(cards) == len(verdicts)
    for card in cards:
        assert set(card) == {
            "fact",
            "verdict",
            "tone",
            "hypothesis",
            "quantitative_evidence",
            "interpretation",
        }
        assert card["verdict"] == "Pass"
        assert card["tone"] == "teal"


def _two_asset_cohort(
    *,
    alpha_seeds: tuple[int, ...] = (1, 2, 3, 4, 5, 6),
    beta_seeds: tuple[int, ...] = (1, 2, 3, 4, 5, 6),
    length: int = 400,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series]]:
    """Build a replicated two-market experiment whose markets differ in volatility.

    Within a market every seed draws from one distribution; between markets the
    volatility triples. A correct cross-seed test must therefore accept within
    each market and would reject if the two markets were pooled.
    """

    rng = np.random.default_rng(20261009)
    seeds = sorted(set(alpha_seeds) | set(beta_seeds))
    runs_index = pd.DataFrame(
        {
            "run_id": [f"run_{seed}" for seed in seeds],
            "seed": seeds,
            "experiment_name": "pytest_two_assets",
        }
    )
    diagnostics: list[dict[str, object]] = []
    return_series: dict[str, pd.Series] = {}
    for asset, scale, asset_seeds in (("alpha", 0.01, alpha_seeds), ("beta", 0.03, beta_seeds)):
        for seed in asset_seeds:
            run_id = f"run_{seed}"
            returns = rng.normal(0.0, scale, size=length)
            return_series[asset_series_id(run_id, asset)] = pd.Series(returns)
            diagnostics.append(
                {
                    "run_id": run_id,
                    "asset": asset,
                    "mean_log_return": float(returns.mean()),
                    "log_return_std_dev": float(returns.std(ddof=1)),
                    "excess_kurtosis": float(stats.kurtosis(returns)),
                    "max_drawdown": float(rng.uniform(0.10, 0.12)),
                    "total_traded_volume": float(rng.uniform(1000.0, 1050.0)),
                    "fat_tail_conclusion": "consistent with fat-tailed returns",
                }
            )
    return runs_index, pd.DataFrame(diagnostics), return_series


def test_strata_share_the_summary_condition_ids() -> None:
    runs_index, diagnostics, _ = _two_asset_cohort()

    strata = build_robustness_strata(runs_index, diagnostics)
    summary = build_seed_robustness_summary(runs_index, diagnostics)

    assert [stratum.condition_id for stratum in strata] == summary["condition_id"].tolist()
    assert [stratum.asset for stratum in strata] == summary["asset"].tolist()
    assert [stratum.asset for stratum in strata] == ["alpha", "beta"]
    assert all(stratum.seed_count == 6 for stratum in strata)


def test_stratified_tests_never_pool_two_markets() -> None:
    """Pooling alpha and beta would reject equal dispersion; within a market it must not."""

    runs_index, diagnostics, return_series = _two_asset_cohort()

    stratified = build_stratified_robustness(runs_index, diagnostics, return_series)
    pooled = build_cross_seed_distribution_tests(return_series).set_index("test_name")

    assert pooled.loc["levene_brown_forsythe", "p_value"] <= 0.01
    tests = stratified.distribution_tests
    assert set(tests["asset"]) == {"alpha", "beta"}
    assert (tests.groupby("asset").size() == 3).all()
    dispersion = tests[tests["test_name"] == "levene_brown_forsythe"]
    assert (dispersion["p_value"] > 0.05).all()
    assert (dispersion["sample_count"] == 6).all()

    # Pairwise K-S stays within a market: six seeds give fifteen pairs each.
    pairwise = stratified.pairwise_ks
    assert (pairwise.groupby("asset").size() == 15).all()
    assert pairwise["ks_block_permutation_p_value"].between(0.0, 1.0).all()
    assert {"condition_id", "asset"} <= set(stratified.stationarity.columns)
    assert {"condition_id", "asset"} <= set(stratified.seed_convergence.columns)


def test_stratified_verdicts_are_labelled_with_their_stratum() -> None:
    runs_index, diagnostics, return_series = _two_asset_cohort()

    verdicts = build_stratified_robustness(runs_index, diagnostics, return_series).verdicts

    for condition_id, asset in (("condition_1", "alpha"), ("condition_2", "beta")):
        rows = verdicts[verdicts["condition_id"] == condition_id]
        assert set(rows["asset"]) == {asset}
        prefix = f"Condition {condition_id.removeprefix('condition_')}: "
        assert rows["criterion"].str.startswith(prefix).all()
    # Every criterion, including the distribution and stationarity tests, is
    # evaluated once per stratum rather than once for the whole cohort.
    per_stratum = verdicts.groupby("condition_id").size()
    assert per_stratum.nunique() == 1
    assert set(verdicts[verdicts["category"] == "stationarity"]["condition_id"]) == {
        "condition_1",
        "condition_2",
    }


def test_each_stratum_is_gated_by_its_own_seed_count() -> None:
    """Beta has four seeds, below the verdict minimum; alpha's six still count."""

    runs_index, diagnostics, return_series = _two_asset_cohort(beta_seeds=(1, 2, 3, 4))

    verdicts = build_stratified_robustness(runs_index, diagnostics, return_series).verdicts

    beta = verdicts[verdicts["asset"] == "beta"]
    alpha = verdicts[verdicts["asset"] == "alpha"]
    assert set(beta["verdict"]) == {"not_available"}
    assert (alpha["verdict"] != "not_available").any()


def test_a_stratum_result_does_not_depend_on_the_other_strata() -> None:
    """The permutation generator is fresh per stratum, so adding beta leaves alpha alone."""

    runs_index, diagnostics, return_series = _two_asset_cohort()
    alpha_only_diagnostics = diagnostics[diagnostics["asset"] == "alpha"]
    alpha_only_series = {
        key: series for key, series in return_series.items() if key.endswith("alpha")
    }

    both = build_stratified_robustness(runs_index, diagnostics, return_series)
    alpha_only = build_stratified_robustness(
        runs_index,
        alpha_only_diagnostics,
        alpha_only_series,
    )

    both_alpha = both.distribution_tests[both.distribution_tests["asset"] == "alpha"]
    assert both_alpha["p_value"].tolist() == alpha_only.distribution_tests["p_value"].tolist()
