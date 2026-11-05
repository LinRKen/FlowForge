#!/usr/bin/env python3
"""Compatibility entry point for the FlowForge prompt script."""

from __future__ import annotations

import sys
from pathlib import Path

_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPOSITORY_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from flowforge.scripts import prompt as _implementation  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

# Preserve imports and monkeypatch paths used by existing callers and tests.
sys.modules[__name__] = _implementation
