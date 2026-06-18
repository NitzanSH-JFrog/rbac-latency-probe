"""Writing per-run artifacts under results/<tag>/ and reading them back.

  - raw.jsonl    : one JSON object per request (re-analyzable later).
  - summary.json : per-group aggregations + run metadata.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path

from .config import ModelCfg
from .metrics import GroupSummary
from .paths import RESULTS_DIR
from .transports import CallResult


@dataclass
class RunMeta:
    tag: str
    rbac: str
    cloud: str
    cluster: str
    started_at: str


def result_to_record(
    meta: RunMeta,
    model: ModelCfg,
    transport_name: str,
    load_profile: str,
    r: CallResult,
    token_variant: str = "direct",
) -> dict:
    # rtt_ms can be NaN on errored requests (json.dumps writes it as `NaN`,
    # which is not strictly RFC 8259 but Python json round-trips it fine).
    return {
        "tag": meta.tag,
        "rbac": meta.rbac,
        "cloud": meta.cloud,
        "cluster": meta.cluster,
        "model": model.name,
        "model_id": model.model_id,
        "role": model.role,
        "transport": transport_name,
        "load_profile": load_profile,
        "token_variant": token_variant,
        "started_at_ms": r.started_at_ms,
        "rtt_ms": r.rtt_ms,
        "http_status": r.http_status,
        "compute_ms": r.compute_ms,
        "non_null_values": r.non_null_values,
        "feature_count": r.feature_count,
        "error": r.error,
    }


def write_run(meta: RunMeta, summaries: list[GroupSummary], records: list[dict]) -> Path:
    out_dir = RESULTS_DIR / meta.tag
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_path = out_dir / "raw.jsonl"
    with raw_path.open("w") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")

    summary_path = out_dir / "summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "meta": dataclasses.asdict(meta),
                "groups": [dataclasses.asdict(s) for s in summaries],
            },
            indent=2,
        )
    )
    return out_dir


def load_summary(tag: str) -> dict:
    p = RESULTS_DIR / tag / "summary.json"
    if not p.exists():
        raise SystemExit(f"no summary at {p}; run `rbac_latency_probe.py run --tag {tag}` first")
    return json.loads(p.read_text())
