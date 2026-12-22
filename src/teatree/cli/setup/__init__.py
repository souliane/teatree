"""t3 setup — first-time and ongoing global skill installation.

Coordination lives in :mod:`teatree.cli.setup.command`, which composes the
per-concern units under this package: clone resolution (:mod:`.clone`), APM (:mod:`.apm`),
skill linking (:mod:`.skill_linker`), and runtime plugin registration (:mod:`.plugin_registrar`).
"""

from teatree.cli.doctor import AGENT_SKILL_RUNTIMES, agent_skill_dirs
from teatree.cli.setup.command import setup_app

# ``AGENT_SKILL_RUNTIMES`` / ``agent_skill_dirs`` are re-exported so external
# callers and tests see a single import path for these setup-adjacent knobs;
# their canonical definition lives in ``doctor`` to keep ``setup → doctor``
# imports one-directional.
__all__ = ["AGENT_SKILL_RUNTIMES", "agent_skill_dirs", "setup_app"]
