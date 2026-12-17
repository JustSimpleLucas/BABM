"""Cross-seed robustness tables for a replicated experiment.

An experiment whose runs differ only in the random seed answers one question:
are the headline results a property of the model, or of the draw? This module
writes the machine-readable answer — eight CSV files covering the per-run
diagnostics, the k-sample and pairwise distribution tests, per-seed stationarity,
seed-count convergence, and the pass/borderline/fail verdict table. Every
traded market is diagnosed, and every cross-seed table carries ``condition_id``
and ``asset`` columns: the tests run inside one (condition, asset) stratum at a
time and never pool two markets or two conditions.

Nothing here computes a statistic of its own. Every table comes from
``abm_analysis.statistics``, the same functions the dashboard recomputes its
panels with, so a number quoted from a CSV and the same number read on screen
cannot disagree. What this module adds is the file layout and the run labelling.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd

from abm_analysis.archive.data import (
    build_runs_index_from_run_dirs,
    discover_run_directories,
)
from abm_analysis.statistics.diagnostics import (
    build_asset_stylised_fact_diagnostics,
    build_return_series_by_asset,
)
from abm_analysis.statistics.stratified_robustness import build_stratified_robustness

from .labels import add_pairwise_simulation_labels, add_simulation_labels


@dataclass(frozen=True)
class SeedRobustnessTables:
    """Paths written by one seed-robustness export."""

    output_dir: Path
    runs_index_csv_path: Path
    diagnostics_csv_path: Path
    pairwise_ks_csv_path: Path
    seed_robustness_csv_path: Path
    distribution_tests_csv_path: Path
    stationarity_csv_path: Path
    seed_convergence_csv_path: Path
    verdicts_csv_path: Path


@dataclass(frozen=True)
class SeedRobustnessFrames:
    """The computed tables of one seed-robustness pass, before they are written.

    Splitting the frames out of :func:`write_seed_robustness_tables` is what
    lets the dashboard show cross-seed evidence without a second implementation:
    the CSV export and the cohort panel are handed the *same* objects, so a
    number quoted from a file and the same number read on screen cannot drift
    apart.
    """

    runs_index: pd.DataFrame
    diagnostics: pd.DataFrame
    pairwise_ks: pd.DataFrame
    seed_robustness: pd.DataFrame
    distribution_tests: pd.DataFrame
    stationarity: pd.DataFrame
    seed_convergence: pd.DataFrame
    verdicts: pd.DataFrame
    return_series: dict[str, pd.Series]
    run_labels: dict[str, str]
    seed_count: int


def build_seed_robustness_frames(
    run_dirs: Sequence[Path],
    *,
    phase: str = "simulation",
    price_column: str = "market_price",
    manifest_dir: Path | str | None = None,
    diagnostics: pd.DataFrame | None = None,
    return_series: dict[str, pd.Series] | None = None,
) -> SeedRobustnessFrames:
    """Compute every cross-seed table for a set of runs, writing nothing.

    Each traded market is diagnosed separately, and every cross-seed table is
    computed inside one (condition, asset) stratum by
    :func:`abm_analysis.statistics.stratified_robustness.build_stratified_robustness`.

    Args:
        run_dirs: The archived runs forming the cohort. They need not share a
            parent directory.
        phase: Step phase analysed, as elsewhere in the analysis layer.
        price_column: Price column log returns are computed from for runs
            archived before the multi-asset extension. Per-asset runs use the
            simulator's own ``log_return`` column — see the caveat in
            ``README`` §5.1.
        manifest_dir: Directory whose ``experiment_manifest.csv`` supplements the
            runs index, or ``None`` when the cohort spans folders.
        diagnostics: Already-computed per-asset stylised-fact rows for exactly
            these runs. The dashboard memoises them per run — each carries a
            GARCH(1,1) fit, and a cohort re-requested with one more run
            selected would otherwise refit every run it already had. Supplying
            them is a promise that they were produced with this ``phase`` and
            ``price_column``; nothing here re-derives or checks them.
        return_series: Already-computed log-return series, keyed as
            ``build_return_series_by_asset`` keys them. Memoised by the same
            caller for the same reason.

    Returns:
        Every frame the export writes, plus the seed labelling used for them.
    """

    directories = [Path(run_dir).expanduser().resolve() for run_dir in run_dirs]
    runs_index = build_runs_index_from_run_dirs(directories, manifest_dir=manifest_dir)

    if diagnostics is None:
        diagnostics = build_asset_stylised_fact_diagnostics(
            directories,
            phase=phase,
            price_column=price_column,
        )
    if return_series is None:
        return_series = build_return_series_by_asset(
            directories,
            phase=phase,
            price_column=price_column,
        )

    stratified = build_stratified_robustness(runs_index, diagnostics, return_series)

    return SeedRobustnessFrames(
        runs_index=runs_index,
        diagnostics=diagnostics,
        pairwise_ks=stratified.pairwise_ks,
        seed_robustness=stratified.seed_robustness,
        distribution_tests=stratified.distribution_tests,
        stationarity=stratified.stationarity,
        seed_convergence=stratified.seed_convergence,
        verdicts=stratified.verdicts,
        return_series=return_series,
        run_labels=_seed_run_labels(runs_index),
        seed_count=_distinct_seed_count(runs_index),
    )


def write_seed_robustness_tables(
    experiment_dir: Path | str,
    *,
    output_dir: Path | str | None = None,
    phase: str = "simulation",
    price_column: str = "market_price",
) -> SeedRobustnessTables:
    """Compute and write the cross-seed robustness tables for an experiment.

    Works on any archived experiment folder — the output of
    ``abm_analysis replicate``, or a calibration study's ``best_runs`` — without
    re-running the simulator.
    """

    experiment_path = Path(experiment_dir).expanduser().resolve()
    run_dirs = discover_run_directories(experiment_path)
    if not run_dirs:
        raise FileNotFoundError(f"No run directories found under {experiment_path}")

    tables_dir = _robustness_output_dir(experiment_path, output_dir)
    tables_dir.mkdir(parents=True, exist_ok=True)

    frames = build_seed_robustness_frames(
        run_dirs,
        phase=phase,
        price_column=price_column,
        manifest_dir=experiment_path,
    )

    tables = SeedRobustnessTables(
        output_dir=tables_dir,
        runs_index_csv_path=tables_dir / "runs_index.csv",
        diagnostics_csv_path=tables_dir / "stylised_fact_diagnostics.csv",
        pairwise_ks_csv_path=tables_dir / "pairwise_ks_log_returns.csv",
        seed_robustness_csv_path=tables_dir / "seed_robustness_summary.csv",
        distribution_tests_csv_path=tables_dir / "cross_seed_distribution_tests.csv",
        stationarity_csv_path=tables_dir / "stationarity_by_seed.csv",
        seed_convergence_csv_path=tables_dir / "seed_convergence.csv",
        verdicts_csv_path=tables_dir / "robustness_verdicts.csv",
    )

    labels = frames.run_labels
    add_simulation_labels(frames.runs_index, labels).to_csv(
        tables.runs_index_csv_path, index=False
    )
    add_simulation_labels(frames.diagnostics, labels).to_csv(
        tables.diagnostics_csv_path, index=False
    )
    add_pairwise_simulation_labels(frames.pairwise_ks, labels).to_csv(
        tables.pairwise_ks_csv_path, index=False
    )
    frames.seed_robustness.to_csv(tables.seed_robustness_csv_path, index=False)
    frames.distribution_tests.to_csv(tables.distribution_tests_csv_path, index=False)
    add_simulation_labels(frames.stationarity, labels).to_csv(
        tables.stationarity_csv_path, index=False
    )
    frames.seed_convergence.to_csv(tables.seed_convergence_csv_path, index=False)
    frames.verdicts.to_csv(tables.verdicts_csv_path, index=False)

    return tables


def _robustness_output_dir(experiment_path: Path, output_dir: Path | str | None) -> Path:
    if output_dir is not None:
        return Path(output_dir).expanduser().resolve()
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    return experiment_path / "robustness_reports" / timestamp


def _seed_run_labels(runs_index: pd.DataFrame) -> dict[str, str]:
    """Label each run by its seed, the natural label for replicates.

    Falls back to the run identifier when the seed is unavailable so that
    labels never collapse to an empty string.
    """

    labels: dict[str, str] = {}
    if runs_index.empty or "run_id" not in runs_index.columns:
        return labels
    seeds = runs_index.get("seed")
    for position, run_id in enumerate(runs_index["run_id"].astype(str)):
        seed = seeds.iloc[position] if seeds is not None else None
        seed_number = pd.to_numeric(pd.Series([seed]), errors="coerce").iloc[0]
        if pd.isna(seed_number):
            labels[run_id] = run_id
        else:
            labels[run_id] = f"Seed {int(seed_number)}"
    return labels


def _distinct_seed_count(runs_index: pd.DataFrame) -> int:
    if runs_index.empty:
        return 0
    if "seed" not in runs_index.columns:
        return int(len(runs_index))
    return int(pd.to_numeric(runs_index["seed"], errors="coerce").nunique())
