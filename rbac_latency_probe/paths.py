"""Shared filesystem paths and the rich console used across the probe.

Kept tiny and dependency-free so every other module can import from here
without risking circular imports.
"""

from __future__ import annotations

from pathlib import Path

from rich.console import Console

PACKAGE_DIR = Path(__file__).resolve().parent
PROBE_DIR = PACKAGE_DIR.parent
RESULTS_DIR = PROBE_DIR / "results"
KEYS_DIR = PROBE_DIR / "keys"

# soft_wrap=True prevents rich from inserting hard line breaks into our
# pre-formatted fixed-width rows when stdout is a narrow terminal.
console = Console(soft_wrap=True)
