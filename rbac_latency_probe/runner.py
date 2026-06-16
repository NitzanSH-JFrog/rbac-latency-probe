"""Sequential and concurrent driver loops for one (model, transport) pairing.

The transport is opaque to this module — anything with a
`.predict(model_id, payload, parse_fs) -> CallResult` works.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Protocol

from .config import ModelCfg
from .transports import CallResult


class _TransportLike(Protocol):
    def predict(self, model_id: str, payload: dict, parse_fs: bool) -> CallResult: ...


def run_sequential(
    transport: _TransportLike, model: ModelCfg, payload_fn: Callable[[], dict], n: int
) -> list[CallResult]:
    parse_fs = model.role == "feature_store"
    out: list[CallResult] = []
    for _ in range(n):
        out.append(transport.predict(model.model_id, payload_fn(), parse_fs))
    return out


def run_concurrent(
    transport: _TransportLike,
    model: ModelCfg,
    payload_fn: Callable[[], dict],
    n: int,
    concurrency: int,
) -> list[CallResult]:
    parse_fs = model.role == "feature_store"
    payloads = [payload_fn() for _ in range(n)]
    out: list[CallResult] = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(transport.predict, model.model_id, p, parse_fs) for p in payloads]
        for f in as_completed(futures):
            out.append(f.result())
    return out
