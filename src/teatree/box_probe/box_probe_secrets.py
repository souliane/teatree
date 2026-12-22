"""What the role's mounted Secret Manager files hold, as counts and container names; it prints no value."""

from teatree.boot.boot_model_lane import NO_MODEL_LOGIN, role_mounts_model_logins
from teatree.box_probe.box_probe_rows import Row, State
from teatree.credential_config import TokenKind
from teatree.secret_store.secret_manager import mounted_accounts, unread_containers
from teatree.utils.mounted_secrets import mount_directory

ENTER_LOGIN = "each person enters their own login on the dashboard's secrets page"


def secrets_rows() -> list[Row]:
    directory = mount_directory()
    if directory is None:
        return [Row("secrets", State.RED, "no Secret Manager files are mounted on this venue")]
    return [_secrets_row()]


def _secrets_row() -> Row:
    counts = _model_login_counts() if role_mounts_model_logins() else None
    if unread := unread_containers():
        listed = ", ".join(f"{name}: {why}" for name, why in sorted(unread.items()))
        return Row("secrets", State.RED, f"read but not mounted: {listed}")
    if counts is None:
        return Row("secrets", State.OK, f"{NO_MODEL_LOGIN}, so the worker's probe counts the logins")
    oauth, api_key = counts
    if not oauth + api_key:
        return Row("secrets", State.WARN, f"no mounted AI login: {ENTER_LOGIN}")
    return Row("secrets", State.OK, f"mounted user secrets: {oauth} claude login, {api_key} api key")


def _model_login_counts() -> tuple[int, int]:
    return len(mounted_accounts(TokenKind.OAUTH.value) or []), len(mounted_accounts(TokenKind.API_KEY.value) or [])
