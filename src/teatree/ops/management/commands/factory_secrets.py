"""List and check the factory's mounted credentials; only a pipe reader is handed one."""

import json
import sys
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.boot.boot_converge import effective_slack_ref
from teatree.credential_config import TokenKind
from teatree.forge_identity import Action, Refusal, explain, read_token, serve_git_login
from teatree.forge_identity.forge_auth import ForgeAuthError
from teatree.forge_identity.forge_read_login import generate_login, learn_project_ids
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.operators.operator_handle import canonical_handle
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.user_secret import UserSecretError
from teatree.seam_default.credentials import FACTORY_OVERLAY, factory_pass_key
from teatree.secret_store import secret_audit
from teatree.secret_store.factory_secrets import FactoryStoreError
from teatree.secret_store.secret_manager import mounted_accounts, mounted_container
from teatree.secret_store.secret_registry import DEPLOYED_SLACK_REF, SecretStore
from teatree.secret_store.user_secret_ids import UserSecretIdError
from teatree.secret_writer.client import SecretWriterError
from teatree.utils import secrets
from teatree.utils.mounted_secrets import mount_directory
from teatree.utils.secrets import SecretStoreError

_EXPORT_HELP = "A file of the Secret Manager ids the cluster's ExternalSecrets read, one a line and nothing else."
_STORE_HELP = "The secret store whose ids are judged; by default the cluster's when a mount or an export names them."


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """The factory's mounted Secret Manager secrets: ls, count, has, audit, plug, the owner copy and token verbs.

        Only git-credential prints a value, to the git pipe that reads it.
        """

    @command(name="set")
    def set_secret(self, name: str) -> None:
        """Refused: name the Secret Manager secret NAME is read from, where its value is changed."""
        self._refuse(str(FactoryStoreError.write_refused(name, mounted_container(name))))

    @command()
    def plug(
        self,
        kind: str,
        handle: Annotated[str, typer.Option(help="The GitLab handle of the person the secret belongs to.")],
        label: Annotated[str, typer.Argument()] = "",
    ) -> None:
        """Write the value piped on stdin as KIND [LABEL] of the active operator --handle names; never a terminal."""
        if sys.stdin.isatty():
            self._refuse("pipe the value on stdin; a typed value is not read")
        operator = Operator.objects.filter(active=True, gitlab_handle__iexact=canonical_handle(handle)).first()
        if operator is None:
            self._refuse(f"no active operator has the handle {handle!r}")
        try:
            row = UserSecret.objects.plug(operator, kind, label, sys.stdin.read(), by="t3 teatree factory_secrets plug")
        except (UserSecretIdError, UserSecretError, SecretWriterError) as exc:
            self._refuse(str(exc))
        self.stdout.write(f"plugged {row.container_id} version {row.version} fingerprint {row.fingerprint}")

    @command()
    def ls(self) -> None:
        """Every Secret Manager secret this venue mounts, by id; never a value."""
        directory = self._require_mount()
        try:
            ids = sorted(entry.name for entry in directory.iterdir() if not entry.name.startswith("."))
        except OSError as exc:
            self._refuse(f"{directory} could not be listed ({type(exc).__name__})")
        for secret_id in ids:
            self.stdout.write(secret_id)

    @command()
    def count(self, pool: Annotated[TokenKind, typer.Option(help="The credential kind to count.")]) -> None:
        """How many accounts of POOL the venue mounts."""
        self._require_mount()
        self.stdout.write(str(len(mounted_accounts(pool.value) or [])))

    @command()
    def has(self, name: str) -> None:
        """Exit 0 when NAME holds a value wherever this venue keeps it, 1 when it does not."""
        try:
            held = bool(secrets.read_pass(name))
        except SecretStoreError as exc:
            self._refuse(str(exc))
        raise SystemExit(0 if held else 1)

    @command(name="slack-bot-held")
    def slack_bot_held(
        self,
        overlay_name: Annotated[str, typer.Option(help="The overlay whose Slack wiring is managed.")] = FACTORY_OVERLAY,
        offered: Annotated[
            str, typer.Option(help="The Slack prefix used when none is stored: environment, else registry.")
        ] = DEPLOYED_SLACK_REF,
    ) -> None:
        """Exit 0 when the bot token of the Slack prefix boot and the listener use is held, 1 when it is not."""
        try:
            held = bool(secrets.read_pass(f"{effective_slack_ref(overlay_name, offered)}-bot"))
        except SecretStoreError as exc:
            self._refuse(str(exc))
        raise SystemExit(0 if held else 1)

    @command(name="forge-auth")
    def forge_auth(self) -> None:
        """Log git and glab in to GitLab with the stored factory PAT, or log them out when none is stored."""
        try:
            written = generate_login(Path.home())
        except (SecretStoreError, ForgeAuthError, FactoryStoreError) as exc:
            self._refuse(str(exc))
        if written:
            self.stdout.write("git and glab log in to GitLab with the stored factory PAT")
        elif entry := factory_pass_key("gitlab_token"):
            self.stderr.write(f"  WARN no {entry} is stored: git and glab are logged out of GitLab")

    @command(name="git-credential")
    def git_credential(self, path: str, action: Annotated[str, typer.Argument()] = "get") -> None:
        """Git's credential-helper protocol for the project at PATH, including an authorized hook identity."""
        with redirect_stdout(self.stdout):
            serve_git_login(path, action)

    @command(name="explain")
    def explain_identity(self, repo: str, action: Action) -> None:
        try:
            detail = explain(repo, action)
        except Refusal as exc:
            self._refuse(str(exc))
        self.stdout.write(detail)

    @command(name="learn-projects")
    def learn_projects(self) -> None:
        """Learn the numeric id of each factory project; failures warn."""
        tokens: dict[str, str] = {}
        for path in sorted(bot_authored_slugs()):
            try:
                tokens[path] = read_token(path)
            except Refusal as exc:
                self.stderr.write(f"  WARN {exc}")
        for failure in learn_project_ids(tokens):
            self.stderr.write(f"  WARN {failure}")

    @command()
    def audit(
        self,
        external_secret_keys: Annotated[Path | None, typer.Option(help=_EXPORT_HELP)] = None,
        secret_store: Annotated[SecretStore | None, typer.Option("--store", help=_STORE_HELP)] = None,
        *,
        as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON.")] = False,
    ) -> None:
        """Every secret label, where this venue holds it and what is wrong with it; exits 1 on a finding."""
        try:
            venue = secret_audit.Venue.read(external_secret_keys, secret_store)
        except (secret_audit.ExportRefusedError, FactoryStoreError) as exc:
            self._refuse(str(exc))
        rows = secret_audit.audit(venue)
        if as_json:
            report = {"secret_store": venue.secret_store, "listed": venue.listed, "rows": [asdict(row) for row in rows]}
            self.stdout.write(json.dumps(report, indent=2))
        else:
            self.stdout.write(secret_audit.render(rows, venue))
        if any(row.findings for row in rows):
            raise SystemExit(1)

    def _require_mount(self) -> Path:
        directory = mount_directory()
        if directory is None:
            self._refuse(str(FactoryStoreError.no_mount()))
        return directory

    def _refuse(self, reason: str) -> NoReturn:
        self.stderr.write(f"  refused: {reason}")
        raise SystemExit(1)
