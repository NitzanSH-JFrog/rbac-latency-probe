"""Aggregating per-call results into per-group summaries (P50/P95/etc)."""

from __future__ import annotations

import statistics
from dataclasses import dataclass

import numpy as np

from .config import ModelCfg
from .transports import CallResult


@dataclass
class GroupSummary:
    model: str
    role: str
    transport: str
    load_profile: str
    token_variant: str  # which bearer-token variant produced these calls (see tokens.py)
    count: int  # attempted requests (= success + errors); kept for backward compat
    success: int  # error-free requests; latency stats below are computed only over these
    errors: int
    success_pct: float
    p50: float
    p90: float
    p95: float
    p99: float
    max: float
    mean: float
    stdev: float
    median_compute_ms: float | None = None
    fs_miss_pct: float | None = None  # % of FS requests with non_null_values <= 1


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    return float(np.percentile(values, p))


def summarize(
    model: ModelCfg,
    transport_name: str,
    load_profile: str,
    results: list[CallResult],
    token_variant: str = "direct",
) -> GroupSummary:
    # Failed requests are excluded from latency stats: their rtt_ms is NaN by
    # construction (see transports.py) and they aren't real service latency anyway.
    rtts = [r.rtt_ms for r in results if r.error is None]
    errors = sum(1 for r in results if r.error is not None)
    attempted = len(results)
    success = attempted - errors
    success_pct = (100.0 * success / attempted) if attempted else 0.0

    median_compute = None
    miss_pct = None
    if model.role == "feature_store":
        compute = [r.compute_ms for r in results if r.compute_ms is not None]
        if compute:
            median_compute = float(statistics.median(compute))
        nnv = [r.non_null_values for r in results if r.non_null_values is not None]
        if nnv:
            miss_pct = 100.0 * sum(1 for v in nnv if v <= 1) / len(nnv)

    return GroupSummary(
        model=model.name,
        role=model.role,
        transport=transport_name,
        load_profile=load_profile,
        token_variant=token_variant,
        count=attempted,
        success=success,
        errors=errors,
        success_pct=success_pct,
        p50=_percentile(rtts, 50),
        p90=_percentile(rtts, 90),
        p95=_percentile(rtts, 95),
        p99=_percentile(rtts, 99),
        max=max(rtts) if rtts else float("nan"),
        mean=float(statistics.mean(rtts)) if rtts else float("nan"),
        stdev=float(statistics.stdev(rtts)) if len(rtts) > 1 else 0.0,
        median_compute_ms=median_compute,
        fs_miss_pct=miss_pct,
    )
