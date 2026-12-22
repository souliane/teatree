from typing import TYPE_CHECKING, TypedDict, Unpack

from teatree.core.provision.variant import Variant
from teatree.core.worktree.health import HealthCheck
from teatree.core.worktree.health import default_health_checks as _default_health_checks
from teatree.types import BaseImageConfig, DbImportStrategy, ProvisionStep, ServiceSpec, SymlinkSpec
from teatree.utils.postgres_login import POSTGRES_PASSWORD_ENV

if TYPE_CHECKING:
    from teatree.core.models import Worktree
    from teatree.utils.django_db import DjangoDbImportConfig


class DbImportOptions(TypedDict, total=False):
    force: bool
    slow_import: bool
    dslr_snapshot: str
    dump_path: str
    approve_remote_dump: bool


class ProvisioningHooks:
    """Worktree setup and environment hooks every overlay answers; an overlay overrides the ones it needs."""

    @staticmethod
    def repo_clone_url(repo_name: str) -> str:
        """The remote to clone *repo_name* from when no local clone exists yet.

        This is what makes a runtime with an EMPTY clone root able to provision:
        the containerized stack owns its own workspace volume and has no operator
        pre-seeded checkouts, so provisioning materialises each repo from its
        remote on first use. A host-native run with the clone already present
        never reaches this hook.

        The default declares no remote (``""``), which keeps the pre-existing
        behaviour: a missing clone fails loud with "No git clone found" rather
        than cloning something the overlay never named. Overlays that know their
        repos' canonical remotes override it.

        Return a URL git can clone WITHOUT an embedded secret — authentication is
        the runtime's credential-helper concern (the container entrypoint wires
        ``gh``/``glab`` as https helpers), never a token pasted into the URL,
        which would persist in the new clone's ``.git/config``.
        """
        _ = repo_name
        return ""

    @staticmethod
    def env_extra(worktree: "Worktree") -> dict[str, str]:
        _ = worktree
        return {}

    @staticmethod
    def declared_env_keys() -> set[str]:
        return set()

    _CORE_SECRET_KEYS: frozenset[str] = frozenset({POSTGRES_PASSWORD_ENV})

    def declared_secret_env_keys(self) -> set[str]:
        return set(self._CORE_SECRET_KEYS)

    @staticmethod
    def db_import_strategy(worktree: "Worktree") -> DbImportStrategy | None:
        _ = worktree
        return None

    @staticmethod
    def db_import(worktree: "Worktree", **options: Unpack[DbImportOptions]) -> bool:
        _ = (worktree, options)
        return False

    @staticmethod
    def post_db_steps(worktree: "Worktree") -> list[ProvisionStep]:
        _ = worktree
        return []

    @staticmethod
    def reset_passwords_command(worktree: "Worktree") -> ProvisionStep | None:
        _ = worktree
        return None

    @staticmethod
    def envrc_lines(worktree: "Worktree") -> list[str]:
        _ = worktree
        return []

    @staticmethod
    def symlinks(worktree: "Worktree") -> list[SymlinkSpec]:
        _ = worktree
        return []

    @staticmethod
    def services_config(worktree: "Worktree") -> dict[str, ServiceSpec]:
        _ = worktree
        return {}

    @staticmethod
    def compose_file(worktree: "Worktree") -> str:
        _ = worktree
        return ""

    @staticmethod
    def base_images(worktree: "Worktree") -> list[BaseImageConfig]:
        _ = worktree
        return []

    @staticmethod
    def docker_services(worktree: "Worktree") -> set[str]:
        _ = worktree
        return set()

    @staticmethod
    def cleanup_steps(worktree: "Worktree") -> list[ProvisionStep]:
        _ = worktree
        return []

    def health_checks(self, worktree: "Worktree") -> list["HealthCheck"]:
        return _default_health_checks(self, worktree)

    @staticmethod
    def snapshot_warmer_configs() -> list["DjangoDbImportConfig"]:
        """Reference-DB configs the snapshot-warmer loop keeps current, one per variant."""
        return []

    @staticmethod
    def reap_external_resources(worktree: "Worktree") -> list[str]:
        """Remove out-of-band resources a reaped worktree leaves behind (default none)."""
        _ = worktree
        return []

    @staticmethod
    def resolve_variant(name: str) -> Variant:
        """Resolve a variant *name* into a first-class :class:`Variant`."""
        return Variant.bare(name)
