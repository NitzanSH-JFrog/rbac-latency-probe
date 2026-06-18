"""Console rendering for the per-run results table and the comparison delta table.

We render plain fixed-width text rather than `rich.Table`, because rich's
auto-sizing truncates columns when the terminal is narrow. The console is
configured with `soft_wrap=True` so long lines aren't broken into multiples.
"""

from __future__ import annotations

from .metrics import GroupSummary
from .paths import console
from .persistence import RunMeta, load_summary


def _fmt_ms(v: float | None) -> str:
    if v is None or (isinstance(v, float) and (v != v)):  # NaN
        return "—"
    return f"{v:.1f} ms"


_RUN_ROW = (
    "{model:<14} {transport:<5} {load:<11} {tok:<12} {role:<14} "
    "{count:>4} {success:>4} {success_pct:>6} "
    "{p50:>9} {p95:>9} {p99:>9} {mean:>9} {max:>9} {err:>4} {compute:>9} {miss:>6}"
)
_RUN_HEADER = _RUN_ROW.format(
    model="model",
    transport="trans",
    load="load",
    tok="tokens",
    role="role",
    count="n",
    success="ok",
    success_pct="ok%",
    p50="p50",
    p95="p95",
    p99="p99",
    mean="mean",
    max="max",
    err="err",
    compute="compute",
    miss="miss%",
)


def render_run_table(meta: RunMeta, summaries: list[GroupSummary]) -> None:
    console.print()
    console.print(
        f"[bold]Run: {meta.tag}[/bold]   "
        f"RBAC: [cyan]{meta.rbac}[/cyan]   Cloud: [cyan]{meta.cloud}[/cyan]   "
        f"Cluster: [cyan]{meta.cluster}[/cyan]"
    )
    console.print(f"[bold]{_RUN_HEADER}[/bold]")
    console.print("-" * len(_RUN_HEADER))

    for s in summaries:
        # Latency stats are over `s.success` requests only; `n` is attempted.
        # Percentiles are unaffected by errors but the row is colored red to flag drops.
        problematic = (
            s.success_pct < 99.0
            or (s.fs_miss_pct is not None and s.fs_miss_pct > 5)
        )
        line = _RUN_ROW.format(
            model=s.model[:14],
            transport=s.transport[:5],
            load=s.load_profile[:11],
            tok=s.token_variant[:12],
            role=s.role[:14],
            count=s.count,
            success=s.success,
            success_pct=f"{s.success_pct:.1f}%",
            p50=_fmt_ms(s.p50),
            p95=_fmt_ms(s.p95),
            p99=_fmt_ms(s.p99),
            mean=_fmt_ms(s.mean),
            max=_fmt_ms(s.max),
            err=s.errors,
            compute=_fmt_ms(s.median_compute_ms),
            miss=(f"{s.fs_miss_pct:.1f}%" if s.fs_miss_pct is not None else "—"),
        )
        console.print(f"[red]{line}[/red]" if problematic else line)


_CMP_ROW = (
    "{model:<14} {transport:<5} {load:<11} {tok:<12} "
    "{p50_base:>22} {p50_against:>22} {dp50:>11} "
    "{p95_base:>22} {p95_against:>22} {dp95:>11}"
)
# How wide we let a tag get before truncating it inside a column header.
# 18 chars + "p50 " prefix = 22 chars total = matches the column width.
_TAG_WIDTH = 18


def _delta(a: float, b: float) -> tuple[str, float]:
    """Return (formatted_string, raw_diff). Caller decides how to color."""
    d = a - b
    sign = "+" if d >= 0 else ""
    return f"{sign}{d:.1f} ms", d


def _delta_markup(a: float, b: float) -> str:
    """Format `a - b` with rich color: red when positive (against is slower),
    green when negative (against is faster), neutral otherwise."""
    text, d = _delta(a, b)
    if d > 0.05:
        return f"[red]{text}[/red]"
    if d < -0.05:
        return f"[green]{text}[/green]"
    return text


def _trunc_tag(tag: str) -> str:
    if len(tag) <= _TAG_WIDTH:
        return tag
    return tag[: _TAG_WIDTH - 1] + "…"


def _cmp_key(g: dict) -> tuple[str, str, str, str]:
    """Grouping key for a summary group. `token_variant` defaults to 'direct'
    so summaries written before the token-matrix feature still align."""
    return (g["model"], g["transport"], g["load_profile"], g.get("token_variant", "direct"))


def render_comparison(base_tag: str, against_tag: str) -> None:
    base = load_summary(base_tag)
    against = load_summary(against_tag)

    by_key_base = {_cmp_key(g): g for g in base["groups"]}
    by_key_against = {_cmp_key(g): g for g in against["groups"]}

    base_short = _trunc_tag(base_tag)
    against_short = _trunc_tag(against_tag)

    header = _CMP_ROW.format(
        model="model",
        transport="trans",
        load="load",
        tok="tokens",
        p50_base=f"p50 {base_short}",
        p50_against=f"p50 {against_short}",
        dp50="Δp50",
        p95_base=f"p95 {base_short}",
        p95_against=f"p95 {against_short}",
        dp95="Δp95",
    )

    console.print()
    console.print(
        f"[bold]Comparison[/bold]: [cyan]{against_tag}[/cyan]  vs  [cyan]{base_tag}[/cyan]"
    )
    console.print(
        f"Δ = [cyan]{against_tag}[/cyan] - [cyan]{base_tag}[/cyan]    "
        f"[dim](positive = {against_tag} is slower)[/dim]"
    )
    base_meta = base.get("meta", {})
    against_meta = against.get("meta", {})
    console.print(
        f"[dim]{base_tag:<{max(len(base_tag), len(against_tag))}} : "
        f"rbac={base_meta.get('rbac')}  cloud={base_meta.get('cloud')}  "
        f"cluster={base_meta.get('cluster')}[/dim]"
    )
    console.print(
        f"[dim]{against_tag:<{max(len(base_tag), len(against_tag))}} : "
        f"rbac={against_meta.get('rbac')}  cloud={against_meta.get('cloud')}  "
        f"cluster={against_meta.get('cluster')}[/dim]"
    )
    console.print(f"[bold]{header}[/bold]")
    # Render width is the formatted header without rich markup; using len() is safe
    # because we don't put markup in the header itself.
    console.print("-" * len(header))

    for key in sorted(set(by_key_base) | set(by_key_against)):
        b = by_key_base.get(key)
        a = by_key_against.get(key)
        if b is None or a is None:
            continue
        model, transport, load, tok = key
        # Use plain delta text in the format string, then wrap with rich markup
        # via console.print (rich strips markup before measuring widths, so the
        # column alignment is preserved).
        dp50_plain, _ = _delta(a["p50"], b["p50"])
        dp95_plain, _ = _delta(a["p95"], b["p95"])
        line = _CMP_ROW.format(
            model=model[:14],
            transport=transport[:5],
            load=load[:11],
            tok=tok[:12],
            p50_base=_fmt_ms(b["p50"]),
            p50_against=_fmt_ms(a["p50"]),
            dp50=dp50_plain,
            p95_base=_fmt_ms(b["p95"]),
            p95_against=_fmt_ms(a["p95"]),
            dp95=dp95_plain,
        )
        # Re-color the Δ tokens in the already-formatted line. We replace the
        # last occurrence of each plain token with its markup wrapper, which is
        # safe because the tokens are unique within a row (they include sign +
        # decimal + ' ms').
        line = line.replace(dp50_plain, _delta_markup(a["p50"], b["p50"]), 1)
        line = line.replace(dp95_plain, _delta_markup(a["p95"], b["p95"]), 1)
        console.print(line)
