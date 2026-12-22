"""The ``_LoopFlagAndCredentialSettings`` group base for ``UserSettings``.

Split out of ``teatree.config.settings`` for the module-health LOC cap.
Imported back into ``settings.py`` as one of ``UserSettings``'s declaration
bases — see that module's docstring for why the groups are inheritance bases
rather than composed attributes.
"""

from dataclasses import dataclass
from typing import ClassVar

from teatree.config.declaration import Category, SettingSpec, setting
from teatree.config.setting_parsers import _parse_str_list, _parse_strict_str


@dataclass
class _LoopFlagAndCredentialSettings:
    """Loop feature-flags (issue-implementer, fleet/orchestrate, outer/directive), cost + Anthropic pass routing."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Loops", "Kill switches & credentials")

    renovate_author_logins: list[str] = setting(
        default_factory=list,
        spec=SettingSpec(
            help="exact forge logins of the Renovate bot accounts; empty recognises no Renovate merge request",
            parse=_parse_str_list,
        ),
    )
    # Marker labels for an UMBRELLA/epic parent intake never claims — data, not a
    # constant, because which marker a deployment uses is its own policy. Emptying it
    # turns the LABEL half off; the structural half still declines an unlabelled epic.
    umbrella_issue_labels: list[str] = setting(
        default_factory=lambda: ["epic", "umbrella", "tracking"],
        spec=SettingSpec(
            help="labels marking an issue as an umbrella/epic parent intake never claims", parse=_parse_str_list
        ),
    )
    tracker_status_label_scope: str = setting(
        "",
        spec=SettingSpec(
            help="scoped-label prefix whose issue label is the tracker status, ahead of the work-item status; "
            "empty reads no label",
            parse=_parse_strict_str,
        ),
    )
    pin_release_branch_prefixes: list[str] = setting(
        default_factory=list,
        spec=SettingSpec(
            help="source-branch prefixes of the pin and release requests another team owns; empty leaves none alone",
            parse=_parse_str_list,
        ),
    )
    # Formerly env-only bypass readers, now DB-home: each resolves
    # from the ``ConfigSetting`` store + its ``T3_*`` env layer where one is
    # registered in ``ENV_SETTING_OVERRIDES``, never from a bespoke
    # ``os.environ.get`` read. Set via ``t3 <overlay> config_setting set <key>``.
    # Per-account ``pass`` routing for the two Anthropic credentials
    # (``teatree.llm.credentials``): an ORDERED LIST of ``pass`` entries the routing
    # selector (``teatree.credential_config.PassPathSelector``) fans out over per
    # overlay — it picks the first non-exhausted account (sticky, with cross-account
    # fallback), so the subscription OAuth token / metered API key read from a
    # per-account entry (e.g. ``anthropic/<account>/oauth-token``) with no code edit.
    # Empty (the default) means "no account configured". Neither credential has a
    # built-in default ``pass`` path, so an empty list + no env var makes resolution
    # fail loud (naming the setting), never a dead default. DB-home: the
    # selector reads the list off the ``ConfigSetting`` store at RESOLVE time via
    # ``ConfigSetting.objects.get_effective`` (overlay scope then global), so
    # per-overlay routing works, and ``get_effective_settings()`` reports ``[]`` when
    # unset. Set via ``t3 <overlay> config_setting set
    # anthropic_oauth_pass_paths '["anthropic/<account>/oauth-token"]'``.
    anthropic_oauth_pass_paths: list[str] = setting(
        default_factory=list,
        spec=SettingSpec(
            help="password-store paths the Anthropic OAuth credential is read from",
            parse=_parse_str_list,
            category=Category.SECRET,
        ),
    )
    anthropic_api_key_pass_paths: list[str] = setting(
        default_factory=list,
        spec=SettingSpec(
            help="password-store paths the Anthropic API key is read from",
            parse=_parse_str_list,
            category=Category.SECRET,
        ),
    )
