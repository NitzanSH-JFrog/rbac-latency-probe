"""YAML config loading and the typed dataclasses that back it."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass
class TenantCfg:
    id: str
    base_url: str
    token_env: str = "JFROG_TOKEN"


@dataclass
class Defaults:
    num_requests: int = 1000
    warmup_requests: int = 10
    concurrency: int = 10
    request_timeout_s: float = 5.0


@dataclass
class ModelCfg:
    """A single deployed model under test.

    role:
      - "simple"        : sends a constant `payload` every request
      - "feature_store" : substitutes `{key}` from `keys_file` into `payload_template`
    """

    name: str
    role: str
    model_id: str
    payload: dict | None = None
    payload_template: dict | None = None
    keys_file: str | None = None
    keys_strategy: str = "round_robin"

    def __post_init__(self) -> None:
        if self.role not in {"simple", "feature_store"}:
            raise ValueError(
                f"model {self.name!r}: role must be simple|feature_store, got {self.role!r}"
            )
        if self.role == "simple" and not self.payload:
            raise ValueError(f"model {self.name!r}: simple role requires `payload`")
        if self.role == "feature_store" and (not self.payload_template or not self.keys_file):
            raise ValueError(
                f"model {self.name!r}: feature_store role requires `payload_template` and `keys_file`"
            )


@dataclass
class Config:
    defaults: Defaults
    tenant: TenantCfg
    models: dict[str, ModelCfg]


def load_config(path: Path) -> Config:
    with path.open() as f:
        raw = yaml.safe_load(f)

    defaults = Defaults(**(raw.get("defaults") or {}))
    tenant = TenantCfg(**raw["tenant"])
    models: dict[str, ModelCfg] = {}
    for name, body in (raw.get("models") or {}).items():
        models[name] = ModelCfg(name=name, **body)
    return Config(defaults=defaults, tenant=tenant, models=models)
