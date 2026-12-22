"""Provisioning and stack-reaper settings declarations."""

from dataclasses import dataclass
from typing import ClassVar

from teatree.config.declaration import SettingSpec, setting
from teatree.config.setting_parsers import _parse_strict_int, _parse_strict_str


@dataclass
class _ProvisioningSettings:
    """Provisioning timeouts / concurrency + the idle-stack, stale-stack, and queue reaper knobs."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Infrastructure", "Provisioning")

    # nCPU-derived default concurrency cap for the bounded subprocess pool
    # ``workspace provision`` runs worktrees under. ``0`` (the default)
    # auto-derives from the host's ``os.cpu_count()`` at each read
    # (:func:`teatree.utils.ram_probe.default_provision_concurrency`); a
    # positive value pins an explicit cap. Per-overlay overridable.
    provision_max_concurrency: int = setting(
        0, spec=SettingSpec(help="provisioning steps that may run at once", parse=_parse_strict_int)
    )
    factory_commit_identity: str = setting(
        "",
        spec=SettingSpec(
            help=(
                'the "Name <email>" every commit a factory run makes is authored and committed as, and the one a '
                "branch is re-authored to before it ships; blank leaves git's own identity, "
                "and a factory boot fills it "
                "from the account of the factory's forge token"
            ),
            parse=_parse_strict_str,
            box_global=True,
        ),
    )
