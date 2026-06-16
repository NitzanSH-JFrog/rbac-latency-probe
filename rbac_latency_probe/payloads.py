"""Payload templating + per-model payload factory.

For "simple" models, we send the constant `payload` from config every time.
For "feature_store" models, we substitute a single pre-resolved user_id into
`payload_template['data']` and reuse the rendered dict for every request.

Resolving and validating the user_id is the caller's job (see cmd_run in cli.py
and `validate_online_key`). This module never touches the filesystem.
"""

from __future__ import annotations

from typing import Callable

from .config import ModelCfg


def render_payload(template: dict, key: str) -> dict:
    """Return a copy of `template` with {key} substituted in `data` cells.

    All other fields (columns, index, ...) are passed through unchanged so the
    full pandas-split JSON shape the model expects is preserved.
    """
    rendered = {k: v for k, v in template.items() if k != "data"}
    rendered["data"] = [
        [cell.replace("{key}", key) if isinstance(cell, str) else cell for cell in row]
        for row in template["data"]
    ]
    return rendered


def make_payload_factory(model: ModelCfg, fs_user_id: str | None = None) -> Callable[[], dict]:
    """Return a zero-arg callable yielding the next payload dict.

    For feature_store models, `fs_user_id` MUST be a pre-validated online user_id;
    every request uses that exact id (we want to measure platform latency, not
    feature-cache variance across keys).
    """
    if model.role == "simple":
        payload = model.payload
        return lambda: payload

    if not fs_user_id:
        raise RuntimeError(
            f"model {model.name}: fs_user_id is required for feature_store role "
            f"(should be resolved + validated before calling make_payload_factory)"
        )
    rendered = render_payload(model.payload_template, fs_user_id)
    return lambda: rendered
