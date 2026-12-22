"""Gates must FAIL LOUD when they cannot do their job.

A fake-green gate is one that exits 0 without doing its work: a scan over an
absent config, a swallowed error that skips the real run, a regeneration step
that never runs so the diff gate has nothing to catch. Each test here pins the
loud-on-failure shape of a local gate so a future edit that re-introduces the
skip-as-pass / fail-open swallow turns red HERE.

The script-level fail-loud fixes (blueprint cross-PR,
doc-update, mutation-diff) have their RED tests beside their own modules;
this file covers the gates whose contract lives in the prek config and the
local parity script.
"""

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
