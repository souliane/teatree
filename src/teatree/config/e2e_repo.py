"""The ``E2ERepo`` value object — an external repo carrying Playwright E2E tests.

Split out of ``config/settings.py`` so that giant settings-resolution module stays
under the module-health LOC cap; this dataclass is a standalone value object with
no dependency on the settings machinery. Re-exported from ``teatree.config``.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass
class E2ERepo:
    name: str
    url: str
    branch: str
    e2e_dir: str = "e2e"
    tenant: Mapping[str, object] = field(default_factory=dict)
    modes: Mapping[str, object] = field(default_factory=dict)
    #: The environments a changed spec's run counts on; none named means the deployed ones.
    targets: tuple[str, ...] = ()
    #: ``project`` for a pytest suite inside the repository; empty for a Playwright suite run on its own.
    runner: str = ""
    settings_module: str = ""
    pytest_args: str = ""
