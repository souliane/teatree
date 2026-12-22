"""Communication and on-behalf publishing settings."""

from dataclasses import dataclass
from typing import ClassVar

from teatree.config.declaration import SettingSpec, setting
from teatree.config.setting_parsers import _parse_str_list, _parse_strict_bool, _parse_strict_str


@dataclass
class _OnBehalfSettings:
    """Human-approval training wheels + the on-behalf post gate + bot→user notify flags."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Communication", "Posting on your behalf")

    # Notion ids the integration token may write under; with none configured every write is refused.
    notion_write_allowed_roots: list[str] = setting(
        default_factory=list,
        spec=SettingSpec(
            help=("Notion ids the integration token may write under; with none, every write is refused"),
            parse=_parse_str_list,
        ),
    )
    mcp_every_caller_is_admin: bool = setting(
        default=False,
        spec=SettingSpec(
            help="treat every signed-in MCP caller the registry does not refuse as an admin", parse=_parse_strict_bool
        ),
    )
    self_signup_email_domain: str = setting(
        "",
        spec=SettingSpec(
            help="email domain whose accounts register as colleagues on first MCP sign-in; empty, the default, is off",
            parse=_parse_strict_str,
        ),
    )
    owner_voice_file: str = setting(
        "",
        spec=SettingSpec(
            help="the file holding the owner's voice, which every text written in their name follows; empty is none",
            parse=_parse_strict_str,
        ),
    )
    # Notion ids never written under, even when an allowed root sits above them.
    notion_write_denied_roots: list[str] = setting(
        default_factory=list,
        spec=SettingSpec(help="Notion ids never written under, even below an allowed root", parse=_parse_str_list),
    )
