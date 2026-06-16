"""Loading candidate user_ids and iterating them according to a strategy.

Two file formats:
  - CSV (offline-store sample): read by `read_user_ids_from_csv`.
  - flat newline-delimited (online_keys.txt / offline_only_keys.txt): read by `read_lines`.
"""

from __future__ import annotations

import csv
import itertools
import random
from pathlib import Path
from typing import Iterable, Iterator


def read_user_ids_from_csv(csv_path: Path, column: str = "user_id") -> list[str]:
    keys: list[str] = []
    with csv_path.open(newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or column not in reader.fieldnames:
            raise ValueError(
                f"{csv_path}: column {column!r} not found; have {reader.fieldnames}"
            )
        for row in reader:
            v = (row.get(column) or "").strip()
            if v:
                keys.append(v)
    return keys


def read_lines(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text().splitlines() if line.strip()]


def write_lines(path: Path, lines: Iterable[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    items = list(lines)
    path.write_text("\n".join(items) + ("\n" if items else ""))


def key_iterator(keys: list[str], strategy: str) -> Iterator[str]:
    """Yields keys forever according to strategy."""
    if not keys:
        raise ValueError("empty key list")
    if strategy == "round_robin":
        return itertools.cycle(keys)
    if strategy == "random":

        def _rand() -> Iterator[str]:
            while True:
                yield random.choice(keys)

        return _rand()
    raise ValueError(f"unknown keys_strategy: {strategy!r}")
