"""The one place that names a forge credential's store entry; every other module imports the name from here."""

ENTRY_ROOT = "gitlab/"
PAT_ENTRY = f"{ENTRY_ROOT}pat"
FACTORY_BOT_ACCOUNT = "factory-bot"
FACTORY_BOT_ENTRY = f"{ENTRY_ROOT}pat-{FACTORY_BOT_ACCOUNT}"
OAUTH_APP_ENTRY = f"{ENTRY_ROOT}oauth-app"
HOOK_SIGNING_ENTRY = f"{ENTRY_ROOT}hook-signing-key"


def user_entry(account: str, *, forge: str = "gitlab") -> str:
    return f"{forge}/user/{account}/token"
