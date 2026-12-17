"""Seed-robustness summaries for replicated ABM experiment conditions."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy import stats


# Modelling controls and population settings that define one experimental
# condition. ``run_label`` and ``seed`` are deliberately excluded: the seed is
# the replication device itself, and the replicate workflow stamps each run
# with ``run_label = seed_<n>``, so grouping by either would split replicated
# seeds into singleton conditions and make every dispersion statistic zero.
CONDITION_COLUMNS = [
    "experiment_name",
    "time_steps",
    "warmup_steps",
    "num_fundamentalists",
    "num_chartists",
    "num_noise_traders",
    "num_buy_and_hold_agents",
    "buy_hold_target_risky_weight",
    "control_prospect_theory_enabled",
    "control_prospect_theory_agent_fraction",
    "control_prospect_heterogeneity_enabled",
    "social_enabled",
    "short_selling_enabled",
    "loss_aversion",
    "prospect_scenario_count",
]

ROBUSTNESS_METRICS = [
    "mean_log_return",
    "log_return_std_dev",
    "excess_kurtosis",
    "max_drawdown",
    "total_traded_volume",
    "minimum_ljung_box_p_value",
    "minimum_arch_lm_p_value",
    "garch_persistence",
    "observation_count",
]

# Two-sided confidence level of every interval in the seed-robustness layer.
CONFIDENCE_LEVEL = 0.95


@dataclass(frozen=True, eq=False)
class RobustnessStratum:
    """One cell of a replicated experiment: a condition on one traded market.

    Cross-seed statistics are only meaningful between draws of the same
    data-generating process. Two experimental conditions are different
    processes by design, and the two markets of one multi-asset run are
    different processes too, so every cross-seed test, interval and verdict is
    evaluated inside one stratum and never across strata.

    Attributes:
        condition_id: Short identifier (``condition_1``, ...) shared with the
            row of ``build_seed_robustness_summary`` describing this stratum.
        description: Full ``key=value`` listing of the condition settings.
        asset: Traded market of this stratum, or ``""`` for runs archived
            before the multi-asset extension.
        condition_values: The grouping columns and their values.
        runs: One merged row per run of this stratum, carrying ``run_id``,
            ``seed`` where recorded, and the run's diagnostic metrics.
    """

    condition_id: str
    description: str
    asset: str
    condition_values: tuple[tuple[str, object], ...]
    runs: pd.DataFrame

    @property
    def run_ids(self) -> tuple[str, ...]:
        """Return the run identifiers of this stratum in frame order."""

        if "run_id" not in self.runs.columns:
            return ()
        return tuple(self.runs["run_id"].astype(str))

    @property
    def seed_count(self) -> int:
        """Return the number of distinct seeds, or the run count without seeds."""

        if "seed" not in self.runs.columns:
            return int(len(self.runs))
        return int(pd.to_numeric(self.runs["seed"], errors="coerce").nunique())

    def seed_by_run(self) -> dict[str, object]:
        """Map each run identifier of this stratum to its recorded seed."""

        if not {"run_id", "seed"}.issubset(self.runs.columns):
            return {}
        return dict(zip(self.runs["run_id"].astype(str), self.runs["seed"], strict=True))


@dataclass(frozen=True, eq=False)
class _ConditionGroup:
    description: str
    values: tuple[tuple[str, object], ...]
    frame: pd.DataFrame


def build_seed_robustness_summary(
    runs_index: pd.DataFrame,
    diagnostics: pd.DataFrame,
) -> pd.DataFrame:
    """Aggregate run diagnostics by experimental condition, excluding seed.

    Replication across random seeds is a core requirement for simulation-based
    research. This summary groups by modelling controls and population settings
    so a reader can distinguish parameter effects from one-off random draws.

    Each row is one :class:`RobustnessStratum`, so a two-asset experiment has
    one row per market. Each stratum is exposed twice: ``condition_id`` is a
    short identifier (``condition_1``, ``condition_2``, ...) suitable for
    tables and chart axes, while ``condition_description`` keeps the full
    ``key=value`` listing for CSV-based reproducibility. The individual
    condition columns are also emitted, so the description is never the only
    source of the settings.
    """

    rows: list[dict[str, object]] = []
    for stratum in build_robustness_strata(runs_index, diagnostics):
        group = stratum.runs
        row: dict[str, object] = {
            "condition_id": stratum.condition_id,
            "condition_description": stratum.description,
            "run_count": int(len(group)),
            "seed_count": stratum.seed_count,
        }
        row.update(dict(stratum.condition_values))

        for metric in ROBUSTNESS_METRICS:
            if metric not in group.columns:
                continue
            values = pd.to_numeric(group[metric], errors="coerce").dropna()
            if values.empty:
                continue
            row.update(_aggregate_metric(metric, values))

        row["fat_tail_success_rate"] = _success_rate(
            group,
            "fat_tail_conclusion",
            ("consistent with fat-tailed returns",),
        )
        row["volatility_clustering_success_rate"] = _success_rate(
            group,
            "volatility_clustering_conclusion",
            ("consistent with volatility clustering", "supports volatility clustering"),
        )
        row["weak_autocorrelation_success_rate"] = _success_rate(
            group,
            "autocorrelation_conclusion",
            ("absence of autocorrelation",),
        )
        rows.append(row)

    return pd.DataFrame(rows)


def build_robustness_strata(
    runs_index: pd.DataFrame,
    diagnostics: pd.DataFrame,
) -> list[RobustnessStratum]:
    """Partition replicated runs into (condition, asset) strata.

    The strata are numbered in ascending order of their full description, so
    the numbering is deterministic across reruns and identical to the
    ``condition_id`` of :func:`build_seed_robustness_summary`, which is built
    from this very partition.
    """

    if runs_index.empty or "run_id" not in runs_index.columns:
        return []
    merged = merge_run_and_diagnostic_metrics(runs_index, diagnostics)
    strata: list[RobustnessStratum] = []
    for index, group in enumerate(_condition_groups(merged), start=1):
        values = dict(group.values)
        asset_value = values.get("asset", "")
        asset = "" if _is_missing(asset_value) else str(asset_value).strip()
        strata.append(
            RobustnessStratum(
                condition_id=f"condition_{index}",
                description=group.description,
                asset=asset,
                condition_values=group.values,
                runs=group.frame.reset_index(drop=True),
            )
        )
    return strata


def merge_run_and_diagnostic_metrics(
    runs_index: pd.DataFrame,
    diagnostics: pd.DataFrame,
) -> pd.DataFrame:
    """Join run-level summary metrics with per-run diagnostic columns.

    Shared by the condition-level robustness summary and the seed-count
    convergence analysis so both views aggregate exactly the same merged
    metric values.
    """

    runs = runs_index.copy()
    if diagnostics.empty or "run_id" not in diagnostics.columns:
        return runs

    per_asset = (
        "asset" in diagnostics.columns
        and diagnostics["asset"].astype(str).str.strip().ne("").any()
    )
    if per_asset:
        # Run-level summary metrics describe the primary asset only. When the
        # diagnostics are per-asset, letting the run-level column win would
        # report the primary asset's kurtosis, drawdown, or volume on every
        # asset's row, so the per-asset value takes precedence on collision.
        runs = runs.drop(
            columns=[
                column
                for column in diagnostics.columns
                if column != "run_id" and column in runs.columns
            ]
        )

    diagnostic_columns = [
        column
        for column in diagnostics.columns
        if column == "run_id" or column not in runs.columns
    ]
    merged = runs.merge(
        diagnostics[diagnostic_columns],
        on="run_id",
        how="left",
    )
    return merged


def student_t_critical_value(sample_size: int, confidence: float = CONFIDENCE_LEVEL) -> float:
    """Return the two-sided Student-t critical value for a sample mean.

    The ensemble mean of ``n`` independent replications has a ``t`` sampling
    distribution with ``n - 1`` degrees of freedom when the per-seed metric is
    approximately normal, so the confidence interval uses ``t_{n-1, 1-a/2}``
    rather than the normal 1.96 (Law, 2015, "Simulation Modeling and
    Analysis", 5th ed., sec. 9.4.1). With the five to ten seeds typical of a
    replication batch the normal value understates the half-width by 15-40%.

    Args:
        sample_size: Number of replications behind the mean.
        confidence: Two-sided confidence level.

    Returns:
        The critical value, or ``NaN`` below two replications, where no
        spread can be estimated.
    """

    if sample_size < 2:
        return np.nan
    return float(stats.t.ppf(0.5 + confidence / 2.0, df=sample_size - 1))


def _condition_groups(merged: pd.DataFrame) -> list[_ConditionGroup]:
    """Group merged run rows by condition (and asset), sorted by description."""

    frame = merged
    group_columns = [column for column in CONDITION_COLUMNS if column in frame.columns]
    fallback_grouping = not group_columns
    if fallback_grouping:
        # Without condition metadata every run is treated as one condition.
        group_columns = ["_condition_group"]
        frame = frame.assign(_condition_group="all_runs")
    if "asset" in frame.columns and frame["asset"].astype(str).str.strip().ne("").any():
        # Per-asset diagnostics carry one row per (run, asset). Each asset is a
        # separate market with its own stylised facts, so it becomes its own
        # condition; grouping without it would count one run twice and average
        # two different markets' verdicts into a single success rate.
        group_columns = [*group_columns, "asset"]

    groups: list[_ConditionGroup] = []
    for group_key, group in frame.groupby(group_columns, dropna=False):
        group_values = group_key if isinstance(group_key, tuple) else (group_key,)
        description = (
            "all_runs"
            if fallback_grouping and "asset" not in group_columns
            else _condition_label(group.iloc[0], group_columns)
        )
        groups.append(
            _ConditionGroup(
                description=description,
                values=tuple(
                    (column, value)
                    for column, value in zip(group_columns, group_values, strict=True)
                    if column != "_condition_group"
                ),
                frame=group.drop(columns=["_condition_group"], errors="ignore"),
            )
        )
    # Sorting by the full description keeps condition numbering deterministic
    # across reruns; the short identifier is then assigned in that order.
    return sorted(groups, key=lambda group: group.description)


def _aggregate_metric(metric: str, values: pd.Series) -> dict[str, float | int]:
    """Summarise one metric across the runs of a condition.

    The sample standard deviation, its standard error, the confidence interval
    and the coefficient of variation all need at least two observations. One
    observation has *no* spread to estimate, which is not the same as zero
    spread: reporting 0 would read as a perfectly stable result, and the exported
    CSV and the dashboard would both carry it. They are therefore ``NaN`` for a
    single run, and a blank in the CSV. Location and range are defined for one
    value and are reported as usual.

    The 95% interval uses the Student-t critical value with ``count - 1``
    degrees of freedom (see :func:`student_t_critical_value`).
    """

    count = int(len(values))
    mean = float(values.mean())
    std = float(values.std(ddof=1)) if count > 1 else np.nan
    standard_error = std / math.sqrt(count) if count > 1 else np.nan
    ci_half_width = student_t_critical_value(count) * standard_error
    q25 = float(values.quantile(0.25))
    q75 = float(values.quantile(0.75))
    coefficient_of_variation = (
        std / abs(mean) if count > 1 and abs(mean) > 1.0e-12 else np.nan
    )
    return {
        f"{metric}_count": count,
        f"{metric}_mean": mean,
        f"{metric}_median": float(values.median()),
        f"{metric}_std": std,
        f"{metric}_min": float(values.min()),
        f"{metric}_max": float(values.max()),
        f"{metric}_q25": q25,
        f"{metric}_q75": q75,
        f"{metric}_iqr": q75 - q25,
        f"{metric}_coefficient_of_variation": coefficient_of_variation,
        f"{metric}_ci95_lower": mean - ci_half_width,
        f"{metric}_ci95_upper": mean + ci_half_width,
    }


def _success_rate(
    data: pd.DataFrame,
    column: str,
    success_phrases: tuple[str, ...],
) -> float:
    if column not in data.columns:
        return np.nan
    values = data[column].dropna().astype(str).str.lower()
    if values.empty:
        return np.nan
    successes = values.apply(lambda value: any(phrase in value for phrase in success_phrases))
    return float(successes.mean())


def _condition_label(row: pd.Series, group_columns: list[str]) -> str:
    parts: list[str] = []
    for column in group_columns:
        value = row.get(column, pd.NA)
        if pd.isna(value):
            continue
        parts.append(f"{column}={value}")
    return "; ".join(parts) if parts else "all_runs"


def _is_missing(value: object) -> bool:
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False
