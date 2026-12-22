"""Outbound-gate test helpers."""

__all__ = [
    "allow_forge_repos",
    "allow_github_repos",
    "allow_slack_channels",
]


def allow_github_repos(*repos: str) -> None:
    allow_forge_repos(*(f"github:{repo}" for repo in repos))


def allow_forge_repos(*repos: str) -> None:
    """Allow forge writes by repo slug, including creates with no URL to identify the forge."""
    from teatree.core.models import ConfigSetting

    ConfigSetting.objects.set_value("send_proxy_allowlist", list(repos))


def allow_slack_channels(*channels: str) -> None:
    """Install the Slack destinations used by a transport or posture test."""
    from teatree.core.models import ConfigSetting

    ConfigSetting.objects.set_value("send_proxy_allowlist", list(channels))
