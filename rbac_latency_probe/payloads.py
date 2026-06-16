"""Payload templating + per-model payload factory.

For "simple" models, we send the constant `payload` from config every time.
For "feature_store" models, we substitute `{key}` in `payload_template['data']`
with the next user_id from `keys_file` according to `keys_strategy`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from .config import ModelCfg
from .keys import key_iterator, read_lines
from .paths import KEYS_DIR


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


def make_payload_factory(model: ModelCfg) -> Callable[[], dict]:
    """Return a zero-arg callable yielding the next payload dict."""
    if model.role == "simple":
        payload = model.payload
        return lambda: payload  # constant

    keys_path = KEYS_DIR / Path(model.keys_file).name
    keys = read_lines(keys_path) if keys_path.exists() else []
    if not keys:
        raise RuntimeError(
            f"model {model.name}: no keys loaded from {model.keys_file!r}. "
            f"Run `rbac_latency_probe.py discover` first."
        )
    it = key_iterator(keys, model.keys_strategy)
    template = model.payload_template

    def _next() -> dict:
        return render_payload(template, next(it))

    return _next
