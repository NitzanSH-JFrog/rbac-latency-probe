"""Matplotlib plots for a benchmark run, written as PNGs into results/<tag>/plots/.

  - percentiles.png       : grouped bar chart of P50/P90/P95/P99 per (model, load).
  - rtt_over_time.png     : line chart of RTT per request. X-axis is
                            elapsed-ms from each group's first request (so all
                            lines start at 0 and run lengths are comparable).
  - rtt_histogram.png     : faceted histograms (one subplot per (model, load)) with
                            log-y, designed to reveal bimodal distributions.
  - error_timeline.png    : red dots showing where in time errors occurred
                            (wall-clock — kept on absolute time so it can be
                            cross-referenced with kubectl/Coralogix logs).
                            Skipped (no file) when there are no errors.
  - comparison_vs_<base>.png        (only with --compare-to): side-by-side
                                    P50/P95 bars for the two runs.
  - comparison_lines_<model>_vs_<base>.png  (only with --compare-to): one PNG
                                    per model, overlaying base-run vs against-run
                                    RTT-over-elapsed-ms for that model only.

Failed requests (rtt_ms is NaN) are filtered out of every plot except the
error timeline and the success-rate annotations.
"""

from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # headless: don't try to open a window
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

import json

from .metrics import GroupSummary
from .paths import RESULTS_DIR
from .persistence import RunMeta, load_summary

_FIGSIZE_WIDE = (11, 4)
_FIGSIZE_TALL = (11, 7)
_DPI = 120


def _group_records(records: list[dict]) -> dict[tuple[str, str, str], list[dict]]:
    """Group records by (model, load_profile, token_variant).

    token_variant defaults to 'direct' so raw.jsonl written before the
    token-matrix feature still groups cleanly."""
    g: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for r in records:
        g[(r["model"], r["load_profile"], r.get("token_variant", "direct"))].append(r)
    return dict(sorted(g.items()))


def _glabel(model: str, load: str, tok: str, sep: str = " / ") -> str:
    """Series/subplot label for a group. Omits the token variant when it's the
    default 'direct' so legacy single-token plots stay uncluttered."""
    parts = [model, load] if tok == "direct" else [model, load, tok]
    return sep.join(parts)


def _summary_key(g: dict) -> tuple[str, str, str, str]:
    """(model, transport, load_profile, token_variant) key for a summary.json
    group. token_variant defaults to 'direct' for pre-feature summaries."""
    return (g["model"], g["transport"], g["load_profile"], g.get("token_variant", "direct"))


def _is_finite(x: object) -> bool:
    return isinstance(x, (int, float)) and not (isinstance(x, float) and math.isnan(x))


def _ok_records(records: list[dict]) -> list[dict]:
    return [r for r in records if r.get("error") is None and _is_finite(r.get("rtt_ms"))]


def _meta_subtitle(meta: RunMeta) -> str:
    return f"tag={meta.tag}  rbac={meta.rbac}  cloud={meta.cloud}  cluster={meta.cluster}"


# ---------------------------------------------------------------------------
# Plot 1: percentile bars
# ---------------------------------------------------------------------------

def _plot_percentile_bars(summaries: list[GroupSummary], meta: RunMeta, path: Path) -> None:
    if not summaries:
        return
    labels = [_glabel(s.model, s.load_profile, s.token_variant, sep="\n") for s in summaries]
    p50 = [s.p50 for s in summaries]
    p90 = [s.p90 for s in summaries]
    p95 = [s.p95 for s in summaries]
    p99 = [s.p99 for s in summaries]

    x = np.arange(len(labels))
    width = 0.2
    fig, ax = plt.subplots(figsize=_FIGSIZE_WIDE, dpi=_DPI)
    ax.bar(x - 1.5 * width, p50, width, label="P50")
    ax.bar(x - 0.5 * width, p90, width, label="P90")
    ax.bar(x + 0.5 * width, p95, width, label="P95")
    ax.bar(x + 1.5 * width, p99, width, label="P99")

    ax.set_ylabel("RTT (ms)")
    ax.set_title(f"Latency percentiles — {_meta_subtitle(meta)}")
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.legend()
    ax.grid(axis="y", alpha=0.3)

    for i, s in enumerate(summaries):
        if s.success_pct < 100.0:
            ax.annotate(
                f"{s.success_pct:.1f}% ok",
                xy=(x[i], max(p99[i], 0)),
                xytext=(0, 4),
                textcoords="offset points",
                ha="center",
                fontsize=8,
                color="firebrick",
            )

    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


# ---------------------------------------------------------------------------
# Plot 2: RTT over time
# ---------------------------------------------------------------------------

def _plot_rtt_over_time(records: list[dict], meta: RunMeta, path: Path) -> None:
    groups = _group_records(records)
    if not groups:
        return

    fig, ax = plt.subplots(figsize=_FIGSIZE_WIDE, dpi=_DPI)
    x_label = "request #"  # default if no group has timestamps

    for (model, load, tok), recs in groups.items():
        ok = _ok_records(recs)
        if not ok:
            continue
        if any(_is_finite(r.get("started_at_ms")) for r in ok):
            ok = sorted(ok, key=lambda r: r["started_at_ms"])
            t0 = ok[0]["started_at_ms"]
            x_vals = [r["started_at_ms"] - t0 for r in ok]  # ms since this group's first req
            x_label = "elapsed (ms)"
        else:
            x_vals = list(range(1, len(ok) + 1))
        y_vals = [r["rtt_ms"] for r in ok]
        ax.plot(
            x_vals, y_vals, label=_glabel(model, load, tok), linewidth=1.0, marker=".", markersize=3
        )

    ax.set_xlabel(x_label)
    ax.set_ylabel("RTT (ms)")
    ax.set_title(f"RTT over time — {_meta_subtitle(meta)}")
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


# ---------------------------------------------------------------------------
# Plot 3: histogram (faceted)
# ---------------------------------------------------------------------------

def _plot_histogram(records: list[dict], meta: RunMeta, path: Path) -> None:
    groups = _group_records(records)
    if not groups:
        return

    n = len(groups)
    cols = 2 if n > 1 else 1
    rows = (n + cols - 1) // cols
    fig, axes = plt.subplots(rows, cols, figsize=_FIGSIZE_TALL, dpi=_DPI, squeeze=False)

    for idx, ((model, load, tok), recs) in enumerate(groups.items()):
        r, c = divmod(idx, cols)
        ax = axes[r][c]
        rtts = [x["rtt_ms"] for x in _ok_records(recs)]
        if not rtts:
            ax.set_visible(False)
            continue
        ax.hist(rtts, bins=30)
        ax.set_yscale("log")
        ax.set_title(f"{_glabel(model, load, tok)}  (n={len(rtts)})", fontsize=10)
        ax.set_xlabel("RTT (ms)")
        ax.set_ylabel("count (log)")
        ax.grid(alpha=0.3)

    # Hide leftover empty subplots if n is odd.
    for idx in range(n, rows * cols):
        r, c = divmod(idx, cols)
        axes[r][c].set_visible(False)

    fig.suptitle(f"RTT distribution — {_meta_subtitle(meta)}", fontsize=11)
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(path)
    plt.close(fig)


# ---------------------------------------------------------------------------
# Plot 4: error timeline (skipped if no errors)
# ---------------------------------------------------------------------------

def _plot_error_timeline(records: list[dict], meta: RunMeta, path: Path) -> bool:
    errs = [r for r in records if r.get("error") is not None]
    if not errs:
        return False
    has_timestamps = any(_is_finite(r.get("started_at_ms")) for r in errs)

    fig, ax = plt.subplots(figsize=_FIGSIZE_WIDE, dpi=_DPI)

    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for r in errs:
        groups[(r["model"], r["load_profile"], r.get("token_variant", "direct"))].append(r)

    for y_idx, ((model, load, tok), recs) in enumerate(sorted(groups.items())):
        recs = sorted(recs, key=lambda r: r.get("started_at_ms") or 0)
        if has_timestamps:
            xs = [np.datetime64(int(r["started_at_ms"] / 1000.0), "s") for r in recs]
        else:
            xs = list(range(len(recs)))
        ys = [y_idx] * len(recs)
        ax.scatter(xs, ys, color="firebrick", marker="x", s=60)
        for x, _y, r in zip(xs, ys, recs):
            label = (r.get("error") or "").split(":")[0][:20]
            ax.annotate(
                label, xy=(x, y_idx), xytext=(3, 3), textcoords="offset points", fontsize=7
            )

    ax.set_yticks(range(len(groups)))
    ax.set_yticklabels([_glabel(m, l, t) for (m, l, t) in sorted(groups.keys())])
    ax.set_title(f"Errors timeline (n={len(errs)}) — {_meta_subtitle(meta)}")
    if has_timestamps:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M:%S"))
        fig.autofmt_xdate()
    else:
        ax.set_xlabel("error #")
    ax.grid(axis="x", alpha=0.3)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return True


# ---------------------------------------------------------------------------
# Public: render all run plots
# ---------------------------------------------------------------------------

def render_run_plots(
    meta: RunMeta,
    summaries: list[GroupSummary],
    records: list[dict],
    plots_dir: Path,
) -> list[Path]:
    plots_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    p = plots_dir / "percentiles.png"
    _plot_percentile_bars(summaries, meta, p)
    written.append(p)

    p = plots_dir / "rtt_over_time.png"
    _plot_rtt_over_time(records, meta, p)
    written.append(p)

    p = plots_dir / "rtt_histogram.png"
    _plot_histogram(records, meta, p)
    written.append(p)

    p = plots_dir / "error_timeline.png"
    if _plot_error_timeline(records, meta, p):
        written.append(p)

    return written


# ---------------------------------------------------------------------------
# Public: comparison plot (rbac-on vs rbac-off, side-by-side bars)
# ---------------------------------------------------------------------------

def render_comparison_plot(base_tag: str, against_tag: str, plots_dir: Path) -> Path | None:
    base = load_summary(base_tag)
    against = load_summary(against_tag)
    by_key_base = {_summary_key(g): g for g in base["groups"]}
    by_key_against = {_summary_key(g): g for g in against["groups"]}
    keys = sorted(set(by_key_base) & set(by_key_against))
    if not keys:
        return None

    labels = [_glabel(m, l, tok, sep="\n") for (m, _t, l, tok) in keys]
    base_p50 = [by_key_base[k]["p50"] for k in keys]
    base_p95 = [by_key_base[k]["p95"] for k in keys]
    against_p50 = [by_key_against[k]["p50"] for k in keys]
    against_p95 = [by_key_against[k]["p95"] for k in keys]

    x = np.arange(len(labels))
    width = 0.2
    fig, ax = plt.subplots(figsize=_FIGSIZE_WIDE, dpi=_DPI)
    ax.bar(x - 1.5 * width, base_p50, width, label=f"P50 / {base_tag}")
    ax.bar(x - 0.5 * width, against_p50, width, label=f"P50 / {against_tag}")
    ax.bar(x + 0.5 * width, base_p95, width, label=f"P95 / {base_tag}")
    ax.bar(x + 1.5 * width, against_p95, width, label=f"P95 / {against_tag}")

    ax.set_ylabel("RTT (ms)")
    ax.set_title(f"Comparison — {against_tag} vs {base_tag}")
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.legend(fontsize=8)
    ax.grid(axis="y", alpha=0.3)

    fig.tight_layout()
    plots_dir.mkdir(parents=True, exist_ok=True)
    out = plots_dir / f"comparison_vs_{base_tag}.png"
    fig.savefig(out)
    plt.close(fig)
    return out


# ---------------------------------------------------------------------------
# Public: comparison lines plot (overlay two runs' RTT-over-elapsed-ms)
# ---------------------------------------------------------------------------


def _load_raw(tag: str) -> list[dict]:
    p = RESULTS_DIR / tag / "raw.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


# Keep these stable so styles don't reshuffle between runs.
_LOAD_LINESTYLE = {"concurrent": "-", "sequential": "--"}


def _elapsed_xy(records: list[dict]) -> tuple[list[float], list[float]]:
    """Return (xs_elapsed_ms, ys_rtt_ms) for the OK records, sorted by start time.
    Falls back to 1..N indexing if no started_at_ms is present."""
    ok = _ok_records(records)
    if not ok:
        return [], []
    if any(_is_finite(r.get("started_at_ms")) for r in ok):
        ok = sorted(ok, key=lambda r: r["started_at_ms"])
        t0 = ok[0]["started_at_ms"]
        xs = [r["started_at_ms"] - t0 for r in ok]
    else:
        xs = list(range(1, len(ok) + 1))
    return xs, [r["rtt_ms"] for r in ok]


def render_comparison_lines_plot(
    base_tag: str, against_tag: str, plots_dir: Path
) -> list[Path]:
    """Overlay RTT-over-elapsed-ms for both runs, one chart **per model**.

    Splitting by model keeps each chart to at most ~2 lines (one per load
    profile per run), instead of stacking 4+ overlapping series on a single
    axis where nothing is readable.

    Visual encoding (per chart):
      - color: base_tag vs against_tag (matplotlib default cycle)
      - linestyle: solid for concurrent, dashed for sequential
      - no markers: with only 2 lines they add noise without disambiguating

    Output: one PNG per model that appears in either run, named
    `comparison_lines_<model>_vs_<base-tag>.png`. Returns the list of paths
    written (empty if both runs lack data).
    """
    base_records = _load_raw(base_tag)
    against_records = _load_raw(against_tag)
    if not base_records and not against_records:
        return []

    # All (model, load, token_variant) groups present in either run. We split
    # one chart per (model, token_variant) so each stays ≤2 lines (one per load
    # profile per run) — the only way the overlay is actually readable.
    base_groups = _group_records(base_records)
    against_groups = _group_records(against_records)
    pairs = sorted(
        {(m, tok) for (m, _l, tok) in base_groups}
        | {(m, tok) for (m, _l, tok) in against_groups}
    )
    if not pairs:
        return []

    cycle = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    base_color = cycle[0] if cycle else "tab:blue"
    against_color = cycle[1] if len(cycle) > 1 else "tab:orange"

    plots_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    for model, tok in pairs:
        # Per-(model, variant) groups, keyed by load profile only.
        base_by_load = {
            load: recs for (m, load, t), recs in base_groups.items() if m == model and t == tok
        }
        against_by_load = {
            load: recs for (m, load, t), recs in against_groups.items() if m == model and t == tok
        }
        loads = sorted(set(base_by_load) | set(against_by_load))
        if not loads:
            continue

        fig, ax = plt.subplots(figsize=_FIGSIZE_WIDE, dpi=_DPI)
        for load in loads:
            ls = _LOAD_LINESTYLE.get(load, "-")
            if load in base_by_load:
                xs, ys = _elapsed_xy(base_by_load[load])
                if xs:
                    ax.plot(
                        xs, ys, color=base_color, linestyle=ls, linewidth=1.0,
                        label=f"{base_tag} / {load}",
                    )
            if load in against_by_load:
                xs, ys = _elapsed_xy(against_by_load[load])
                if xs:
                    ax.plot(
                        xs, ys, color=against_color, linestyle=ls, linewidth=1.0,
                        label=f"{against_tag} / {load}",
                    )

        title_id = model if tok == "direct" else f"{model} / {tok}"
        ax.set_xlabel("elapsed (ms)")
        ax.set_ylabel("RTT (ms)")
        ax.set_title(f"RTT over time — {title_id}: {against_tag} vs {base_tag}")
        ax.legend(loc="upper left", fontsize=8)
        ax.grid(alpha=0.3)
        fig.tight_layout()

        # Keep the legacy filename for the default variant; suffix the token
        # variant otherwise so the matrix produces one PNG per (model, variant).
        suffix = f"_{tok}" if tok != "direct" else ""
        out = plots_dir / f"comparison_lines_{model}{suffix}_vs_{base_tag}.png"
        fig.savefig(out)
        plt.close(fig)
        written.append(out)

    return written
