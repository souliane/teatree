"""``manage.py measure_identity_read`` — what this box reads on demand and the login its generator makes.

Prints existence, readability, counts and fingerprints, never a value. Run it where the box service account reaches
Secret Manager (init or the secret refresher). The generator runs in a scratch home with its own global git
config and the live home is only read; the stored entries are read as any read does, so a stale cache row it meets
is refreshed.
"""

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml
from django_typer.management import TyperCommand

from teatree.forge_identity.forge_auth import GITLAB_HOST, ForgeLogin
from teatree.forge_identity.forge_read_login import ProjectLogin, generate_login
from teatree.forge_writer.fingerprint import fingerprint
from teatree.secret_store.secret_manager import MountedSecretStore
from teatree.secret_store.secret_registry import SecretStore, secret_manager_references
from teatree.utils.forge import GIT_TOKEN_USERNAMES


@contextmanager
def _global_git_config_in(home: Path) -> Iterator[None]:
    previous = os.environ.get("GIT_CONFIG_GLOBAL")
    os.environ["GIT_CONFIG_GLOBAL"] = str(home / ".gitconfig")
    try:
        yield
    finally:
        if previous is None:
            del os.environ["GIT_CONFIG_GLOBAL"]
        else:
            os.environ["GIT_CONFIG_GLOBAL"] = previous


@dataclass(frozen=True, slots=True)
class MeasuredHome:
    path: Path

    def store_login(self) -> str:
        try:
            line = ForgeLogin(self.path).git_credentials.read_text(encoding="utf-8").splitlines()[0]
        except (FileNotFoundError, IndexError):
            return "absent"
        prefix = f"https://{GIT_TOKEN_USERNAMES['gitlab']}:"
        return f"fp:{fingerprint(line.removeprefix(prefix).partition('@')[0])}"

    def glab_login(self) -> str:
        try:
            config = yaml.safe_load(ForgeLogin(self.path).glab_config.read_text(encoding="utf-8")) or {}
            return f"fp:{fingerprint(config['hosts'][GITLAB_HOST]['token'])}"
        except (FileNotFoundError, KeyError, TypeError):
            return "absent"

    def project_logins(self) -> str:
        try:
            return str(ProjectLogin(self.path).git_include.read_text(encoding="utf-8").count("[credential ") // 2)
        except FileNotFoundError:
            return "0"


class Command(TyperCommand):
    help = "Measure the identity read side on this box: fingerprints and counts only, no login or setting written."

    def handle(self) -> None:
        self.stdout.write("read of each covered entry from this role's mounted Secret Manager files")
        for name, secret in sorted(secret_manager_references(SecretStore.CLUSTER).items()):
            payload = MountedSecretStore.reveal(name)
            self.stdout.write(
                f"  {secret}: {'unreadable' if payload is None else f'readable fp:{fingerprint(payload)}'}"
            )
        self.stdout.write("login generator output: the live home against a scratch home")
        live = MeasuredHome(Path.home())
        with tempfile.TemporaryDirectory() as scratch, _global_git_config_in(Path(scratch)):
            generate_login(Path(scratch))
            for label, measure in (
                ("git store login", MeasuredHome.store_login),
                ("glab login", MeasuredHome.glab_login),
                ("projects with their own login", MeasuredHome.project_logins),
            ):
                before, after = measure(live), measure(MeasuredHome(Path(scratch)))
                self.stdout.write(f"  {label}: live {before}, new {after}, {'same' if before == after else 'differs'}")
