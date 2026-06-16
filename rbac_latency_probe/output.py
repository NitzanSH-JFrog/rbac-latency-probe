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
    "{model:<14} {transport:<5} {load:<11} {role:<14} "
    "{count:>4} {p50:>9} {p95:>9} {p99:>9} {mean:>9} {max:>9} {err:>4} {compute:>9} {miss:>6}"
)
_RUN_HEADER = _RUN_ROW.format(
    model="model",
    transport="trans",
    load="load",
    role="role",
    count="n",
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
        problematic = s.errors > 0 or (s.fs_miss_pct is not None and s.fs_miss_pct > 5)
        line = _RUN_ROW.format(
            model=s.model[:14],
            transport=s.transport[:5],
            load=s.load_profile[:11],
            role=s.role[:14],
            count=s.count,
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
    "{model:<14} {transport:<5} {load:<11} "
    "{p50_base:>10} {p50_against:>11} {dp50:>9} "
    "{p95_base:>10} {p95_against:>11} {dp95:>9}"
)
_CMP_HEADER = _CMP_ROW.format(
    model="model",
    transport="trans",
    load="load",
    p50_base="p50 base",
    p50_against="p50 against",
    dp50="Δp50",
    p95_base="p95 base",
    p95_against="p95 against",
    dp95="Δp95",
)


def _delta(a: float, b: float) -> str:
    d = a - b
    sign = "+" if d >= 0 else ""
    return f"{sign}{d:.1f} ms"


def render_comparison(base_tag: str, against_tag: str) -> None:
    base = load_summary(base_tag)
    against = load_summary(against_tag)

    by_key_base = {(g["model"], g["transport"], g["load_profile"]): g for g in base["groups"]}
    by_key_against = {(g["model"], g["transport"], g["load_profile"]): g for g in against["groups"]}

    console.print()
    console.print(
        f"[bold]Comparison[/bold]: [cyan]{against_tag}[/cyan] vs [cyan]{base_tag}[/cyan]   "
        f"(delta = against − base)"
    )
    base_meta = base.get("meta", {})
    against_meta = against.get("meta", {})
    console.print(
        f"[dim]base   : rbac={base_meta.get('rbac')}  cloud={base_meta.get('cloud')}  "
        f"cluster={base_meta.get('cluster')}[/dim]"
    )
    console.print(
        f"[dim]against: rbac={against_meta.get('rbac')}  cloud={against_meta.get('cloud')}  "
        f"cluster={against_meta.get('cluster')}[/dim]"
    )
    console.print(f"[bold]{_CMP_HEADER}[/bold]")
    console.print("-" * len(_CMP_HEADER))

    for key in sorted(set(by_key_base) | set(by_key_against)):
        b = by_key_base.get(key)
        a = by_key_against.get(key)
        if b is None or a is None:
            continue
        model, transport, load = key
        line = _CMP_ROW.format(
            model=model[:14],
            transport=transport[:5],
            load=load[:11],
            p50_base=_fmt_ms(b["p50"]),
            p50_against=_fmt_ms(a["p50"]),
            dp50=_delta(a["p50"], b["p50"]),
            p95_base=_fmt_ms(b["p95"]),
            p95_against=_fmt_ms(a["p95"]),
            dp95=_delta(a["p95"], b["p95"]),
        )
        console.print(line)
