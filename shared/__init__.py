"""Shared package for jems hub.

Allow sibling modules inside this package to be imported by the same bare-name
pattern the repo's unit tests use when run as `python -m unittest shared.*`.
"""

from __future__ import annotations

import os
import sys

_SHARED_DIR = os.path.dirname(__file__)
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)
