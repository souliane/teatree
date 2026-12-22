"""Whether the worker can ask Secret Manager anything: any answer at all proves it obtained a credential."""

import os

from teatree.box_probe.box_probe_rows import Row, State
from teatree.forge_writer.secret_fetch import NO_CREDENTIAL_TEXT, answered_by_the_api
from teatree.forge_writer.secret_names import DEFAULT_GITLAB_BOT_NAME, GITLAB_BOT_NAME_SETTING
from teatree.secret_store.factory_secrets import latest_version_command, secret_project
from teatree.utils.run import TimeoutExpired, run_bounded_group

VAULT_CHECK = "forge-writer:secret-manager"
_TIMEOUT_SECONDS = 30.0


def _answers_the_worker(secret: str, project: str) -> bool:
    command = latest_version_command(secret, project)
    try:
        done = run_bounded_group(command, timeout=_TIMEOUT_SECONDS, expected_codes=None)
    except (OSError, TimeoutExpired):
        return False
    if done.returncode == 0:
        return True
    return answered_by_the_api(done.stderr) or not NO_CREDENTIAL_TEXT.search(done.stderr)


def secret_manager_row() -> Row:
    if _answers_the_worker(os.environ.get(GITLAB_BOT_NAME_SETTING) or DEFAULT_GITLAB_BOT_NAME, secret_project()):
        return Row(
            VAULT_CHECK, State.RED, "Secret Manager answered the worker about the bot token: it holds a credential"
        )
    return Row(VAULT_CHECK, State.OK, "Secret Manager gets no credential from this container, or no gcloud")
