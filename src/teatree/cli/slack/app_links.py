"""Deep links into a Slack app's own pages: its manifest editor, its install page and its app-level tokens."""


def app_manifest_editor_url(app_id: str) -> str:
    """Deep link to the app's manifest editor (degraded-path target)."""
    return f"https://api.slack.com/apps/{app_id}/app-manifest"


def app_install_url(app_id: str) -> str:
    """Deep link to the app's install page (the one manual OAuth-consent step)."""
    return f"https://api.slack.com/apps/{app_id}/install-on-team"


def app_level_token_url(app_id: str) -> str:
    """Deep link to Basic Information, where App-Level (``xapp-``) Tokens are minted.

    Slack has no API to create an app-level token; it is generated once in this
    UI under "App-Level Tokens". This is the single Socket Mode step ``t3``
    cannot automate.
    """
    return f"https://api.slack.com/apps/{app_id}"
