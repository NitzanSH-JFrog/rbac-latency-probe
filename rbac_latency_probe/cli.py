"""RBAC × Feature-Store latency probe — CLI entry point.

Three subcommands:
  - discover : validate that a single user_id is online in the feature store
               and write it to keys/online_keys.txt for later runs to pick up.
  - run      : run the timing benchmark (concurrent by default, sequential
               opt-in) for the selected models and persist results under
               results/<tag>/.
  - compare  : print a delta table between two prior runs by tag.

The script never toggles RBAC; the user does that manually and tags the run
via --rbac on|off.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from .config import Config, Defaults, ModelCfg, load_config
from .keys import write_lines
from .metrics import summarize
from .output import render_comparison, render_run_table
from .paths import KEYS_DIR, PROBE_DIR, console
from .payloads import make_payload_factory, render_payload
from .persistence import RunMeta, result_to_record, write_run
from .plotting import render_comparison_lines_plot, render_comparison_plot, render_run_plots
from .runner import run_concurrent, run_sequential
from .tokens import (
    decode_jwt_claims,
    parse_tokens_arg,
    precheck_token_requirements,
    resolve_token,
    scope_claim,
    token_fingerprint,
    validation_variant,
)
from .transports import CallResult, RestTransport


_ONLINE_KEYS_PATH = KEYS_DIR / "online_keys.txt"


# ---------------------------------------------------------------------------
# Shared helpers: validation + key resolution
# ---------------------------------------------------------------------------


def validate_online_key(
    transport: RestTransport, model: ModelCfg, user_id: str, threshold: int = 2
) -> tuple[bool, CallResult]:
    """Send one probe and decide whether the user_id is online.

    A user_id is "online" iff the model returns a successful response with
    non_null_values >= threshold (default 2: the entity itself + at least one
    real feature, so non_null=1 means "no features were found in the online
    store" — a fast-path miss).

    Returns (ok, result). When ok=False, the caller should surface the result
    fields (error / non_null_values) to the user.
    """
    payload = render_payload(model.payload_template, user_id)
    result = transport.predict(model.model_id, payload, parse_fs=True)
    ok = (
        result.error is None
        and result.non_null_values is not None
        and result.non_null_values >= threshold
    )
    return ok, result


def _read_online_keys_first_line() -> str | None:
    if not _ONLINE_KEYS_PATH.exists():
        return None
    for line in _ONLINE_KEYS_PATH.read_text().splitlines():
        line = line.strip()
        if line:
            return line
    return None


def _resolve_fs_user_id(
    args: argparse.Namespace, transport: RestTransport, fs_models: list[ModelCfg]
) -> str | None:
    """Resolve and (when user-supplied) validate the user_id used for FS calls.

    Source precedence:
      1. --user-id on the CLI  -> validate via validate_online_key
      2. first non-empty line of keys/online_keys.txt  -> trust (already
         validated when discover wrote it)
      3. abort with a clear error
    """
    if not fs_models:
        return None  # no FS model in this run; nothing to resolve

    fs_model = fs_models[0]  # one user_id is shared across all FS models in a run

    if args.user_id:
        user_id = args.user_id
        ok, res = validate_online_key(transport, fs_model, user_id)
        if not ok:
            if res.error:
                msg = f"--user-id {user_id!r} probe errored: {res.error}"
            else:
                msg = (
                    f"--user-id {user_id!r} is NOT online "
                    f"(non_null_values={res.non_null_values}, threshold=2). "
                    f"Pick a different user_id, or run "
                    f"`python -m rbac_latency_probe discover --user-id <uuid>` "
                    f"to validate one."
                )
            raise SystemExit(msg)
        console.print(
            f"[green]Validated[/green] --user-id {user_id} "
            f"(non_null={res.non_null_values}, rtt={res.rtt_ms:.0f}ms)"
        )
        return user_id

    user_id = _read_online_keys_first_line()
    if not user_id:
        raise SystemExit(
            "No --user-id given and keys/online_keys.txt is missing or empty.\n"
            "Either pass --user-id <uuid> directly, or run "
            "`python -m rbac_latency_probe discover --user-id <uuid>` first."
        )
    console.print(
        f"[dim]Using user_id [bold]{user_id}[/bold] "
        f"(source: keys/online_keys.txt, first line)[/dim]"
    )
    return user_id


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------


def cmd_discover(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    model = cfg.models[args.model]
    if model.role != "feature_store":
        raise SystemExit(f"--model {args.model!r} is role={model.role!r}, not feature_store")

    token = os.environ.get(cfg.tenant.token_env)
    if not token:
        raise SystemExit(f"{cfg.tenant.token_env} env var is required")

    transport = RestTransport(cfg.tenant, token, cfg.defaults.request_timeout_s)
    try:
        ok, res = validate_online_key(transport, model, args.user_id, args.threshold)
    finally:
        transport.close()

    console.print()
    console.print(
        f"user_id   : [bold]{args.user_id}[/bold]\n"
        f"model     : {model.name} ({model.model_id})\n"
        f"http      : {res.http_status}\n"
        f"feature_count   : {res.feature_count}\n"
        f"non_null_values : {res.non_null_values}\n"
        f"rtt_ms    : {res.rtt_ms:.1f}\n"
        f"error     : {res.error or '—'}"
    )

    if not ok:
        console.print(
            f"\n[bold red]NOT online[/bold red] "
            f"(threshold = non_null_values >= {args.threshold}).\n"
            f"keys/online_keys.txt was NOT modified."
        )
        return 1

    write_lines(_ONLINE_KEYS_PATH, [args.user_id])
    console.print(
        f"\n[bold green]Online[/bold green]. Wrote {_ONLINE_KEYS_PATH} "
        f"(this is the user_id `run` will pick up by default)."
    )
    return 0


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def _resolve_run_params(args: argparse.Namespace, cfg: Config) -> Defaults:
    return Defaults(
        num_requests=args.num_requests or cfg.defaults.num_requests,
        warmup_requests=args.warmup if args.warmup is not None else cfg.defaults.warmup_requests,
        concurrency=args.concurrency or cfg.defaults.concurrency,
        request_timeout_s=cfg.defaults.request_timeout_s,
    )


def _expand(arg: str, both: list[str]) -> list[str]:
    return both if arg == "both" else [arg]


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    params = _resolve_run_params(args, cfg)

    # Validate token prerequisites up front (env vars + config, no network), but
    # defer minting to just before each variant runs — so a short-lived token's
    # expiry clock starts when its benchmark group starts, not at matrix start.
    variants = parse_tokens_arg(args.tokens)
    precheck_token_requirements(variants, cfg)
    console.print(f"[dim]Token variants: {', '.join(variants)}[/dim]")

    selected_models = [cfg.models[m] for m in args.models.split(",") if m]
    if not selected_models:
        raise SystemExit("--models is empty")

    loads = _expand(args.load, ["sequential", "concurrent"])

    fs_models = [m for m in selected_models if m.role == "feature_store"]
    fs_user_id: str | None = None
    if fs_models:
        # Validate with a non-scoped token if one is selected, so a scoped-token
        # permission failure doesn't masquerade as "user_id not online".
        val_token = resolve_token(
            validation_variant(variants), cfg, timeout_s=params.request_timeout_s
        )
        validation_transport = RestTransport(cfg.tenant, val_token, params.request_timeout_s)
        try:
            fs_user_id = _resolve_fs_user_id(args, validation_transport, fs_models)
        finally:
            validation_transport.close()

    meta = RunMeta(
        tag=args.tag,
        rbac=args.rbac,
        cloud=args.cloud,
        cluster=args.cluster,
        started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    )

    all_records: list[dict] = []
    summaries = []

    for variant in variants:
        # Just-in-time: mint (or read) this variant's token now, so a short-lived
        # scoped token gets its full lifetime for this variant's benchmark groups.
        bearer = resolve_token(variant, cfg, timeout_s=params.request_timeout_s)
        for model in selected_models:
            payload_fn = make_payload_factory(model, fs_user_id=fs_user_id)
            transport = RestTransport(cfg.tenant, bearer, params.request_timeout_s)

            console.print(
                f"[dim]>>> [{variant}] {model.name}: warmup={params.warmup_requests}, "
                f"n={params.num_requests}, concurrency={params.concurrency}, "
                f"loads={','.join(loads)}[/dim]"
            )

            if params.warmup_requests > 0:
                run_sequential(transport, model, payload_fn, params.warmup_requests)

            for load in loads:
                if load == "sequential":
                    results = run_sequential(transport, model, payload_fn, params.num_requests)
                else:
                    results = run_concurrent(
                        transport, model, payload_fn, params.num_requests, params.concurrency
                    )
                summaries.append(summarize(model, transport.name, load, results, variant))
                all_records.extend(
                    result_to_record(meta, model, transport.name, load, r, variant)
                    for r in results
                )

            transport.close()

    out_dir = write_run(meta, summaries, all_records)
    render_run_table(meta, summaries)
    console.print(f"\n[dim]Wrote {out_dir}/raw.jsonl and {out_dir}/summary.json[/dim]")

    plots_dir = out_dir / "plots"
    plot_paths = render_run_plots(meta, summaries, all_records, plots_dir)
    console.print(f"[dim]Wrote {len(plot_paths)} plots to {plots_dir}/[/dim]")

    if args.compare_to:
        render_comparison(args.compare_to, args.tag)
        cmp_path = render_comparison_plot(args.compare_to, args.tag, plots_dir)
        if cmp_path is not None:
            console.print(f"[dim]Wrote comparison plot to {cmp_path}[/dim]")
        cmp_lines_paths = render_comparison_lines_plot(args.compare_to, args.tag, plots_dir)
        for p in cmp_lines_paths:
            console.print(f"[dim]Wrote comparison lines plot to {p}[/dim]")

    return 0


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------


def cmd_compare(args: argparse.Namespace) -> int:
    render_comparison(args.base, args.against)
    return 0


# ---------------------------------------------------------------------------
# inspect-tokens
# ---------------------------------------------------------------------------


def cmd_inspect_tokens(args: argparse.Namespace) -> int:
    """Mint/resolve each selected token variant and print its decoded scope +
    fingerprint, so you can verify the variants are genuinely distinct and
    scoped (admin != scoped != model-read) without sending any /predict traffic.
    """
    cfg = load_config(Path(args.config))
    variants = parse_tokens_arg(args.tokens)
    precheck_token_requirements(variants, cfg)

    console.print(f"[bold]Inspecting token variants:[/bold] {', '.join(variants)}\n")
    for variant in variants:
        token = resolve_token(variant, cfg, timeout_s=cfg.defaults.request_timeout_s)
        claims = decode_jwt_claims(token)
        exp = claims.get("exp") if claims else None
        ttl = ""
        if exp:
            secs = int(exp - time.time())
            ttl = f"  (expires in ~{secs}s)" if secs > 0 else "  (EXPIRED)"
        console.print(
            f"[bold cyan]{variant}[/bold cyan]\n"
            f"  fingerprint : {token_fingerprint(token)}\n"
            f"  subject     : {claims.get('sub') if claims else '—'}\n"
            f"  expiry      : {exp}{ttl}\n"
            f"  scope       : {scope_claim(claims)}\n"
        )
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m rbac_latency_probe", description=__doc__)
    p.add_argument("--config", default=str(PROBE_DIR / "config.yaml"))
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser(
        "discover",
        help="Validate a single user_id is online and persist it to keys/online_keys.txt.",
    )
    d.add_argument("--model", required=True, help="Name of an FS-extracting model from config.")
    d.add_argument("--user-id", required=True, help="The user_id to validate.")
    d.add_argument(
        "--threshold",
        type=int,
        default=2,
        help="Minimum non_null_values to count as 'online' (default: 2).",
    )
    d.set_defaults(func=cmd_discover)

    r = sub.add_parser("run", help="Run the timing benchmark.")
    r.add_argument("--models", required=True, help="Comma-separated model names from config.")
    r.add_argument("--rbac", required=True, choices=["on", "off"])
    r.add_argument("--cloud", required=True, choices=["azure", "aws", "gcp"])
    r.add_argument("--cluster", required=True)
    r.add_argument("--tag", required=True)
    r.add_argument(
        "--user-id",
        default=None,
        help=(
            "user_id to send to feature_store models. If omitted, falls back to "
            "the first line of keys/online_keys.txt. When provided, it is "
            "validated against the model (same logic as `discover`) before the "
            "benchmark starts."
        ),
    )
    r.add_argument("--num-requests", type=int, default=None)
    r.add_argument("--warmup", type=int, default=None)
    r.add_argument("--concurrency", type=int, default=None)
    r.add_argument(
        "--load",
        choices=["sequential", "concurrent", "both"],
        default="concurrent",
        help="Load profile (default: concurrent).",
    )
    r.add_argument(
        "--tokens",
        default="direct",
        help=(
            "Comma-separated bearer-token variants to sweep (each becomes a row "
            "dimension): direct (JFROG_TOKEN, default), admin (JFROG_ADMIN_TOKEN "
            "as-is), scoped-short / scoped-long (minted from the admin token, "
            "60s / 18000s expiry). Alias 'matrix' = admin,scoped-short,scoped-long."
        ),
    )
    r.add_argument(
        "--compare-to",
        default=None,
        help="If set, print a delta vs this prior tag at the end.",
    )
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("compare", help="Print a delta table between two prior runs.")
    c.add_argument("--base", required=True, help="Baseline tag (e.g. rbac-off-...).")
    c.add_argument("--against", required=True, help="Tag to compare to baseline (e.g. rbac-on-...).")
    c.set_defaults(func=cmd_compare)

    it = sub.add_parser(
        "inspect-tokens",
        help="Mint/resolve token variants and print their decoded scope + fingerprint "
        "(no /predict traffic) to verify they are distinct and correctly scoped.",
    )
    it.add_argument(
        "--tokens",
        default="matrix,model-read",
        help="Comma-separated variants to inspect (default: matrix,model-read).",
    )
    it.set_defaults(func=cmd_inspect_tokens)

    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
