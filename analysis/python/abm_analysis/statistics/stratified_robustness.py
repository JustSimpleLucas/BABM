"""Cross-seed robustness evaluated one (condition, asset) stratum at a time.

A cross-seed test asks whether replications of one data-generating process are
statistically alike. Pooling runs from two experimental conditions, or the two
markets of a multi-asset run, would turn that question into a comparison
*between* processes: a k-sample test would reject because alpha and beta
differ, and a coefficient of variation would measure the contrast between
conditions rather than the spread within one. Every table here is therefore
computed inside one :class:`~abm_analysis.statistics.robustness.RobustnessStratum`
and only concatenated afterwards, with ``condition_id`` and ``asset`` columns
naming the stratum of each row.

This is the single implementation behind the CSV export
(``abm_analysis.exports.seed_robustness``), the dashboard cohort panel and the
calibration robustness ranking, so the three cannot disagree.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from abm_analysis.statistics.diagnostics import build_pairwise_ks_table
from abm_analysis.statistics.multi_asset import asset_series_id
from abm_analysis.statistics.robustness import (
    RobustnessStratum,
    build_robustness_strata,
    build_seed_robustness_summary,
)
from abm_analysis.statistics.robustness_tests import (
    add_block_permutation_ks_p_values,
    build_cross_seed_distribution_tests,
    build_cross_seed_permutation_null,
    build_stationarity_table,
    summarise_pairwise_ks,
    summarise_stationarity,
)
from abm_analysis.statistics.robustness_verdicts import (
    VerdictThresholds,
    build_robustness_verdicts,
    verdict_scope_prefix,
)
from abm_analysis.statistics.seed_convergence import build_seed_convergence_table


# Columns naming the stratum of every row of a stratified table.
STRATUM_COLUMNS = ("condition_id", "asset")


@dataclass(frozen=True)
class StratifiedRobustness:
    """Every cross-seed table of an experiment, one block of rows per stratum.

    Attributes:
        strata: The (condition, asset) strata, in ``condition_id`` order.
        seed_robustness: ``build_seed_robustness_summary``; one row per stratum.
        pairwise_ks: Pairwise K-S tests within each stratum, with the
            block-permutation p-value beside the asymptotic one.
        distribution_tests: k-sample tests within each stratum.
        stationarity: Per-seed ADF and KPSS results within each stratum.
        seed_convergence: Running ensemble statistics within each stratum.
        verdicts: Pass/borderline/fail per criterion and stratum.
    """

    strata: list[RobustnessStratum]
    seed_robustness: pd.DataFrame
    pairwise_ks: pd.DataFrame
    distribution_tests: pd.DataFrame
    stationarity: pd.DataFrame
    seed_convergence: pd.DataFrame
    verdicts: pd.DataFrame


def build_stratified_robustness(
    runs_index: pd.DataFrame,
    diagnostics: pd.DataFrame,
    return_series: dict[str, pd.Series],
    *,
    thresholds: VerdictThresholds | None = None,
) -> StratifiedRobustness:
    """Compute every cross-seed table separately for each stratum.

    Args:
        runs_index: One row per run with ``run_id``, ``seed`` and the
            condition columns of ``robustness.CONDITION_COLUMNS``.
        diagnostics: Stylised-fact diagnostics, per asset where the runs
            have several markets.
        return_series: Log-return series keyed by ``asset_series_id(run_id,
            asset)`` for per-asset runs or by ``run_id`` for single-asset
            ones, as ``diagnostics.build_return_series_by_asset`` keys them.
        thresholds: Verdict decision rules; module defaults when ``None``.

    Returns:
        The concatenated tables. When there is more than one stratum, every
        verdict criterion is prefixed ``Condition N:`` with the stratum's
        ``condition_id``, so a verdict can be traced to its summary row.
    """

    summary = build_seed_robustness_summary(runs_index, diagnostics)
    strata = build_robustness_strata(runs_index, diagnostics)
    labelled = len(strata) > 1

    pairwise_frames: list[pd.DataFrame] = []
    test_frames: list[pd.DataFrame] = []
    stationarity_frames: list[pd.DataFrame] = []
    convergence_frames: list[pd.DataFrame] = []
    verdict_frames: list[pd.DataFrame] = []
    for index, stratum in enumerate(strata, start=1):
        series_by_run = _stratum_return_series(stratum, return_series)
        permutation_null = build_cross_seed_permutation_null(series_by_run)

        pairwise_ks = add_block_permutation_ks_p_values(
            build_pairwise_ks_table(series_by_run),
            permutation_null,
        )
        distribution_tests = build_cross_seed_distribution_tests(
            series_by_run,
            permutation_null=permutation_null,
        )
        stationarity = build_stationarity_table(series_by_run, stratum.seed_by_run())
        # ``stratum.runs`` already holds the merged run and diagnostic metrics
        # of this stratum, so no second diagnostics frame is joined.
        convergence = build_seed_convergence_table(stratum.runs, pd.DataFrame())
        stratum_summary = summary[summary["condition_id"] == stratum.condition_id]
        verdicts = build_robustness_verdicts(
            stratum_summary,
            distribution_tests,
            summarise_pairwise_ks(pairwise_ks),
            summarise_stationarity(stationarity),
            convergence,
            seed_count=stratum.seed_count,
            thresholds=thresholds,
        )
        if labelled and not verdicts.empty:
            prefix = verdict_scope_prefix(stratum.condition_id, index)
            verdicts["criterion"] = prefix + ": " + verdicts["criterion"].astype(str)

        pairwise_frames.append(_with_stratum(pairwise_ks, stratum))
        test_frames.append(_with_stratum(distribution_tests, stratum))
        stationarity_frames.append(_with_stratum(stationarity, stratum))
        convergence_frames.append(_with_stratum(convergence, stratum))
        verdict_frames.append(_with_stratum(verdicts, stratum))

    return StratifiedRobustness(
        strata=strata,
        seed_robustness=summary,
        pairwise_ks=_concatenate(pairwise_frames),
        distribution_tests=_concatenate(test_frames),
        stationarity=_concatenate(stationarity_frames),
        seed_convergence=_concatenate(convergence_frames),
        verdicts=_concatenate(verdict_frames),
    )


def _stratum_return_series(
    stratum: RobustnessStratum,
    return_series: dict[str, pd.Series],
) -> dict[str, pd.Series]:
    """Collect one stratum's return series, keyed by run id.

    A per-asset series is keyed ``asset_series_id(run_id, asset)``; a run
    archived before the multi-asset extension is keyed by its run id alone.
    Calibration indices may substitute their own ``run_id`` for the archive
    folder name, so the folder name in ``run_directory`` is tried as well.
    """

    series_by_run: dict[str, pd.Series] = {}
    directories = (
        stratum.runs["run_directory"].astype(str).tolist()
        if "run_directory" in stratum.runs.columns
        else [""] * len(stratum.runs)
    )
    for run_id, directory in zip(stratum.run_ids, directories, strict=True):
        for name in dict.fromkeys(name for name in (run_id, directory) if name):
            key = asset_series_id(name, stratum.asset) if stratum.asset else name
            if key in return_series:
                series_by_run[run_id] = return_series[key]
                break
            if name in return_series:
                series_by_run[run_id] = return_series[name]
                break
    return series_by_run


def _with_stratum(frame: pd.DataFrame, stratum: RobustnessStratum) -> pd.DataFrame:
    if frame.empty:
        return frame
    labelled = frame.drop(columns=[column for column in STRATUM_COLUMNS if column in frame])
    labelled.insert(0, "asset", stratum.asset)
    labelled.insert(0, "condition_id", stratum.condition_id)
    return labelled


def _concatenate(frames: list[pd.DataFrame]) -> pd.DataFrame:
    non_empty = [frame for frame in frames if not frame.empty]
    if not non_empty:
        return pd.DataFrame()
    return pd.concat(non_empty, ignore_index=True)
