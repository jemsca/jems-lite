"""Compatibility export for the shared deterministic acknowledge classifier."""

from __future__ import annotations

import sys
from pathlib import Path

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
if str(_JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(_JEMS_ROOT))

from shared.classification.message_classification import classify_acknowledge, strip_quoted
