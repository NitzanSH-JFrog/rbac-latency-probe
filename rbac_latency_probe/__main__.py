"""Allows `python -m rbac_latency_probe ...` from the parent dir."""

from .cli import main

raise SystemExit(main())
