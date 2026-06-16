"""RBAC × Feature-Store latency probe — CLI entry point.

Three subcommands:
  - discover : probe a candidate key list (CSV) against an FS-extracting model
               and split it into online_keys.txt vs offline_only_keys.txt.
  - run      : run the timing matrix (sequential + concurrent load profiles)
               for the selected models and persist results under results/<tag>/.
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import Config, Defaults, load_config
from .keys import read_user_ids_from_csv, write_lines
from .metrics import summarize
from .output import render_comparison, render_run_table
from .paths import KEYS_DIR, PROBE_DIR, console
from .payloads import make_payload_factory, render_payload
from .persistence import RunMeta, result_to_record, write_run
from .runner import run_concurrent, run_sequential
from .transports import CallResult, RestTransport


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

    csv_path = Path(args.keys_csv)
    candidates = read_user_ids_from_csv(csv_path)
    console.print(f"Loaded [bold]{len(candidates)}[/bold] candidate user_ids from {csv_path}")

    transport = RestTransport(cfg.tenant, token, cfg.defaults.request_timeout_s)
    online: list[str] = []
    offline: list[str] = []
    errors: list[tuple[str, str]] = []

    threshold = args.threshold
    template = model.payload_template

    def _probe_one(uid: str) -> tuple[str, CallResult]:
        return uid, transport.predict(model.model_id, render_payload(template, uid), parse_fs=True)

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        for uid, res in pool.map(_probe_one, candidates):
            if res.error is not None:
                errors.append((uid, res.error))
                continue
            if res.non_null_values is not None and res.non_null_values >= threshold:
                online.append(uid)
            else:
                offline.append(uid)

    transport.close()

    total = len(candidates)
    if errors and len(errors) == total:
        console.print(
            f"\n[bold red]All {total} probe calls errored — refusing to overwrite key files.[/bold red]"
        )
        console.print("First 3 errors:")
        for uid, err in errors[:3]:
            console.print(f"  - {uid}: {err}")
        console.print(
            "\n[yellow]Common causes:[/yellow]\n"
            "  - wrong model_id in config.yaml (check the curl URL in JFrog 'Test model')\n"
            "  - expired or wrong-tenant JFROG_TOKEN\n"
            "  - tenant.base_url points at the wrong region"
        )
        return 2

    online_path = Path(args.out)
    offline_path = online_path.parent / "offline_only_keys.txt"
    write_lines(online_path, online)
    write_lines(offline_path, offline)

    console.print()
    console.print(
        f"[bold green]Online[/bold green]: {len(online)} / {total}"
        f" ({100.0 * len(online) / total:.1f}%) -> {online_path}"
    )
    console.print(
        f"[bold yellow]Offline-only[/bold yellow]: {len(offline)} / {total}"
        f" ({100.0 * len(offline) / total:.1f}%) -> {offline_path}"
    )
    if errors:
        console.print(f"[bold red]Errors[/bold red]: {len(errors)} (first 3 shown)")
        for uid, err in errors[:3]:
            console.print(f"  - {uid}: {err}")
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

    token = os.environ.get(cfg.tenant.token_env)
    if not token:
        raise SystemExit(f"{cfg.tenant.token_env} env var is required")

    selected_models = [cfg.models[m] for m in args.models.split(",") if m]
    if not selected_models:
        raise SystemExit("--models is empty")

    loads = _expand(args.load, ["sequential", "concurrent"])

    meta = RunMeta(
        tag=args.tag,
        rbac=args.rbac,
        cloud=args.cloud,
        cluster=args.cluster,
        started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    )

    all_records: list[dict] = []
    summaries = []

    for model in selected_models:
        payload_fn = make_payload_factory(model)
        transport = RestTransport(cfg.tenant, token, params.request_timeout_s)

        console.print(
            f"[dim]>>> {model.name}: warmup={params.warmup_requests}, "
            f"n={params.num_requests}, concurrency={params.concurrency}[/dim]"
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
            summaries.append(summarize(model, transport.name, load, results))
            all_records.extend(
                result_to_record(meta, model, transport.name, load, r) for r in results
            )

        transport.close()

    out_dir = write_run(meta, summaries, all_records)
    render_run_table(meta, summaries)
    console.print(f"\n[dim]Wrote {out_dir}/raw.jsonl and {out_dir}/summary.json[/dim]")

    if args.compare_to:
        render_comparison(args.compare_to, args.tag)

    return 0


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------


def cmd_compare(args: argparse.Namespace) -> int:
    render_comparison(args.base, args.against)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m rbac_latency_probe", description=__doc__)
    p.add_argument("--config", default=str(PROBE_DIR / "config.yaml"))
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("discover", help="Probe candidate keys against an FS model.")
    d.add_argument("--model", required=True, help="Name of an FS-extracting model from config.")
    d.add_argument("--keys-csv", required=True, help="Path to CSV with a user_id column.")
    d.add_argument("--out", default=str(KEYS_DIR / "online_keys.txt"))
    d.add_argument("--threshold", type=int, default=2,
                   help="Minimum non_null_values to count as 'online' (default: 2).")
    d.add_argument("--concurrency", type=int, default=10)
    d.set_defaults(func=cmd_discover)

    r = sub.add_parser("run", help="Run the timing benchmark.")
    r.add_argument("--models", required=True, help="Comma-separated model names from config.")
    r.add_argument("--rbac", required=True, choices=["on", "off"])
    r.add_argument("--cloud", required=True, choices=["azure", "aws", "gcp"])
    r.add_argument("--cluster", required=True)
    r.add_argument("--tag", required=True)
    r.add_argument("--num-requests", type=int, default=None)
    r.add_argument("--warmup", type=int, default=None)
    r.add_argument("--concurrency", type=int, default=None)
    r.add_argument("--load", choices=["sequential", "concurrent", "both"], default="both")
    r.add_argument("--compare-to", default=None,
                   help="If set, print a delta vs this prior tag at the end.")
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("compare", help="Print a delta table between two prior runs.")
    c.add_argument("--base", required=True, help="Baseline tag (e.g. rbac-off-...).")
    c.add_argument("--against", required=True, help="Tag to compare to baseline (e.g. rbac-on-...).")
    c.set_defaults(func=cmd_compare)

    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
