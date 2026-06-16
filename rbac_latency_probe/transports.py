"""REST transport for hitting deployed JFrog ML models, plus the per-call result type.

`RestTransport.predict` POSTs to `/v1/<model_id>/predict` via a keep-alive
`requests.Session`, times the round-trip, and returns a `CallResult`. It never
retries — retries skew P95.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

import requests

from .config import TenantCfg


@dataclass
class CallResult:
    rtt_ms: float  # NaN if the request errored — failed RTTs are not real latency
    http_status: int | None
    started_at_ms: float  # ms-since-epoch when the request was issued (for time-series plots)
    compute_ms: float | None = None
    non_null_values: int | None = None
    feature_count: int | None = None
    error: str | None = None


def _parse_fs_response(body: Any) -> tuple[float | None, int | None, int | None]:
    """Extract compute_ms / non_null_values / feature_count from an FS-probe response."""
    if isinstance(body, list) and body and isinstance(body[0], dict):
        row = body[0]
    elif isinstance(body, dict):
        row = body
    else:
        return None, None, None
    return (
        row.get("compute_ms"),
        row.get("non_null_values"),
        row.get("feature_count"),
    )


class RestTransport:
    name = "rest"

    def __init__(self, tenant: TenantCfg, token: str, timeout_s: float):
        self.tenant = tenant
        self.timeout_s = timeout_s
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "X-JFrog-Tenant-Id": tenant.id,
            }
        )

    def predict(self, model_id: str, payload: dict, parse_fs: bool) -> CallResult:
        url = f"{self.tenant.base_url}/v1/{model_id}/predict"
        started_at_ms = time.time() * 1000.0
        t0 = time.perf_counter()
        try:
            resp = self.session.post(url, json=payload, timeout=self.timeout_s)
            rtt_ms = (time.perf_counter() - t0) * 1000.0
            if resp.status_code != 200:
                # Failed request: the wall-clock duration is not real service latency
                # (it's "however long until the failure surfaced"), so we record NaN.
                return CallResult(
                    rtt_ms=math.nan,
                    http_status=resp.status_code,
                    started_at_ms=started_at_ms,
                    error=f"HTTP {resp.status_code}: {resp.text[:200]}",
                )
            body = resp.json() if parse_fs else None
        except Exception as exc:
            return CallResult(
                rtt_ms=math.nan,
                http_status=None,
                started_at_ms=started_at_ms,
                error=f"{type(exc).__name__}: {exc}",
            )

        compute_ms, non_null_values, feature_count = (None, None, None)
        if parse_fs:
            compute_ms, non_null_values, feature_count = _parse_fs_response(body)

        return CallResult(
            rtt_ms=rtt_ms,
            http_status=resp.status_code,
            started_at_ms=started_at_ms,
            compute_ms=float(compute_ms) if compute_ms is not None else None,
            non_null_values=int(non_null_values) if non_null_values is not None else None,
            feature_count=int(feature_count) if feature_count is not None else None,
        )

    def close(self) -> None:
        self.session.close()
