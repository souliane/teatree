"""``python -m teatree github_app`` — the factory GitHub App: its manifest, its registration and its installations.

Non-zero exits use ``raise SystemExit(N)`` — this runs under Django's ``call_command``.
"""

import secrets
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.backends.github.app_auth import AppAuthError, reported_repo_ids
from teatree.backends.github.app_manifest import ManifestError, build_manifest, manifest_json
from teatree.backends.github.app_registration import RegistrationError, exchange_code, form_page, write_secret_files
from teatree.core.models import GitHubAppInstallation
from teatree.deploy_roles import Role
from teatree.forge_identity.deployed_role import on_forge_writer
from teatree.secret_store.secret_registry import GITHUB_APP_KEY, GITHUB_APP_WEBHOOK
from teatree.utils.mounted_secrets import mounted_payload

#: GitHub's limit on an App's name.
NAME_LIMIT = 34


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """``github_app`` group root."""

    def _refuse(self, reason: str, code: int = 1) -> NoReturn:
        self.stderr.write(f"  refusing: {reason}")
        raise SystemExit(code)

    @command()
    def manifest(
        self,
        name: Annotated[
            str, typer.Option("--name", help="The App's name, unique on GitHub, at most 34 characters.")
        ] = "",
        url: Annotated[
            str, typer.Option("--url", help="The receiver's public address: https://<host>/hooks/github/.")
        ] = "",
        redirect_url: Annotated[
            str, typer.Option("--redirect-url", help="Where GitHub sends the code once created.")
        ] = "",
        form: Annotated[
            Path | None, typer.Option("--form", help="Also write a page that sends the manifest to GitHub.")
        ] = None,
    ) -> None:
        """Print the App's manifest; with --form, a page that creates the App from it once opened and submitted."""
        if not 0 < len(name) <= NAME_LIMIT:
            self._refuse(f"--name is required and at most {NAME_LIMIT} characters", 2)
        try:
            document = manifest_json(build_manifest(name=name, hook_url=url, redirect_url=redirect_url or url))
        except ManifestError as exc:
            self._refuse(str(exc), 2)
        self.stdout.write(document)
        if form is not None:
            form.write_text(form_page(document, state=secrets.token_urlsafe(16)), encoding="utf-8")
            self.stderr.write(f"Open {form} in a browser and submit it; GitHub then shows the code in the address bar.")

    @command()
    def register(
        self,
        code: Annotated[str, typer.Option("--code", help="The code GitHub returned when the App was created.")] = "",
        out_dir: Annotated[
            Path | None, typer.Option("--out-dir", help="Where the two secret files are written.")
        ] = None,
        *,
        replace: Annotated[bool, typer.Option("--replace", help="Overwrite secret files already there.")] = False,
    ) -> None:
        """Exchange the code for the App's id, key and webhook secret; the secrets go to files, never to the screen."""
        if not code or out_dir is None or not out_dir.is_dir():
            self._refuse("--code and an existing --out-dir are required", 2)
        try:
            credentials = exchange_code(code)
            files = {
                GITHUB_APP_KEY.ids.cluster: credentials.private_key,
                GITHUB_APP_WEBHOOK.ids.cluster: credentials.webhook_secret,
            }
            written = write_secret_files(files, out_dir, replace=replace)
        except RegistrationError as exc:
            self._refuse(str(exc))
        self.stdout.write(f"App {credentials.slug} (id {credentials.app_id}, client id {credentials.client_id}).")
        self.stdout.write(
            f"Store {', '.join(written)} from {out_dir} as the instance's secrets, then delete them there."
        )
        self.stdout.write(
            f"Install the App on the repositories it opens pull requests on: {credentials.installation_url}"
        )

    @command()
    def status(
        self, app_id: Annotated[int, typer.Option("--app-id", help="Only this App's installations.")] = 0
    ) -> None:
        """The installations the ledger holds, with their confirmed and pending repositories."""
        rows = GitHubAppInstallation.objects.order_by("app_id", "installation_id")
        for row in rows.filter(app_id=app_id) if app_id else rows:
            suspended = ", suspended" if row.suspended_at else ""
            self.stdout.write(
                f"App {row.app_id} installation {row.installation_id} ({row.account_login}){suspended}: "
                f"confirmed {row.active_repo_ids or 'none'}, pending {row.pending_repo_ids or 'none'}"
            )

    @command(name="confirm-repos")
    def confirm_repos(
        self,
        app_id: Annotated[int, typer.Option("--app-id", help="The App the installation belongs to.")] = 0,
        installation_id: Annotated[int, typer.Option("--installation-id", help="The installation to widen.")] = 0,
        repo_id: Annotated[
            list[int] | None, typer.Option("--repo-id", help="A pending repository id; repeat it.")
        ] = None,
    ) -> None:
        """Confirm pending repositories GitHub reports in the installation: only then are their deliveries handled."""
        if app_id < 1 or installation_id < 1 or not repo_id:
            self._refuse("--app-id, --installation-id and at least one --repo-id are required", 2)
        if not on_forge_writer():
            self._refuse(f"the App's private key is read in the {Role.FORGE_WRITER} container alone: run it there")
        installation = GitHubAppInstallation.objects.filter(app_id=app_id, installation_id=installation_id).first()
        if installation is None:
            self._refuse(f"installation {installation_id} of App {app_id} is not in the ledger")
        if not (key := mounted_payload(GITHUB_APP_KEY.ids.cluster)):
            self._refuse(f"{GITHUB_APP_KEY.ids.cluster} is not mounted here")
        try:
            reported = reported_repo_ids(app_id, key, installation_id, tuple(repo_id))
        except AppAuthError as exc:
            self._refuse(str(exc))
        confirmed = installation.confirm(repo_id, reported_by_github=reported)
        left = sorted(set(repo_id) - set(confirmed))
        self.stdout.write(
            f"Confirmed {confirmed or 'none'}; not confirmed {left or 'none'} (pending here and reported by GitHub)."
        )
        if left:
            raise SystemExit(1)
