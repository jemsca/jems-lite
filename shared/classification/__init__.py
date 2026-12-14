"""Shared classification subpackage for the jems monorepo.

Allow sibling modules inside this package to be imported by the same
bare-name pattern the repo's unit tests use when run as
`python -m unittest shared.classification.*` (mirrors shared/__init__.py's own
self-bootstrap, one level down).
"""

from __future__ import annotations

import os
import sys

_PKG_DIR = os.path.dirname(__file__)
if _PKG_DIR not in sys.path:
    sys.path.insert(0, _PKG_DIR)
