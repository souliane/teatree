"""Compatibility shim — the hook body now lives in the packaged portable set.

Canonical source: :mod:`teatree.hooks.portable.check_test_shape`. Kept so
teatree's own prek entry (``scripts/hooks/check_test_shape.py``) resolves to that
one module.
"""

import sys

from teatree.hooks.portable import check_test_shape as _hook

sys.modules[__name__] = _hook

if __name__ == "__main__":
    raise SystemExit(_hook.main())
