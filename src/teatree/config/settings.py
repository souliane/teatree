"""TeaTree config dataclasses — ``UserSettings``, ``TeaTreeConfig``, ``OverlayEntry``.

The flat persisted schema and its field defaults. WHERE a value may come from and
HOW a stored one is coerced live in the sibling ``setting_registries``. Both are
re-exported from ``teatree.config`` so every ``teatree.config.<name>`` path stays
valid.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from teatree.config.agent_enums import AgentHarness, AgentHarnessProvider, parse_harness_name
from teatree.config.declaration import SettingSpec, setting
from teatree.config.mr_reminder import MrReminderConfig, parse_mr_reminder_setting
from teatree.config.review_cap import REVIEW_AUTO_DAILY_CAP, parse_review_auto_daily_cap
from teatree.config.setting_parsers import _parse_str_list, _parse_str_map, _parse_strict_bool, _parse_strict_str
from teatree.config.settings_agent import _ModeHarnessSettings
from teatree.config.settings_communication import _OnBehalfSettings
from teatree.config.settings_loop_flags import _LoopFlagAndCredentialSettings
from teatree.config.settings_loop_owned import _InboxLoopSettings
from teatree.config.settings_provisioning import _ProvisioningSettings
from teatree.types import DEFAULT_MR_TITLE_REGEX

__all__ = [
    "AgentHarness",
    "AgentHarnessProvider",
    "OverlayEntry",
    "TeaTreeConfig",
    "UserSettings",
    "parse_harness_name",
]


@dataclass
class OverlayEntry:
    name: str
    overlay_class: str
    project_path: Path | None = None
    overrides: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def canonical_overlay_name(name: str) -> str:
        """The route/dedup key for an overlay identifier: ``name`` minus the ``t3-`` prefix.

        A TOML overlay table and the ``t3-``-prefixed entry point that registers
        it address the same overlay; this strip is the key under which CLI
        sub-apps are routed and deduplicated so the pair cannot register two
        sub-apps.

        This is the CLI-routing key only; stored overlay names use the full
        entry-point name.
        """
        return name.removeprefix("t3-")

    @staticmethod
    def t3_command(overlay: str | None, command: str) -> str:
        """The line a person types: a stored overlay name is no CLI group, its canonical name is."""
        return f"t3 {OverlayEntry.canonical_overlay_name(overlay) if overlay else '<overlay>'} {command}"


@dataclass
class _LoopSettings:
    """WIP dial + loop cadence/runner + the worker admission gate."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Loops", "Cadence & throughput")

    # The drain-then-deploy admission gate (rolling/zero-downtime deploy). Default
    # OFF: the worker admits new work normally. `t3 worker drain` flips it ON for the
    # deploy window so the claim/admission path admits ZERO new tasks — the CAS
    # `claim_next_pending` and the `claimable()` query both short-circuit —
    # while in-flight CLAIMED leases keep renewing and finish. It is READ only at the
    # claim chokepoint; it deliberately does NOT feed the worker supervisor's
    # zero-admitted stop condition, so quiescing never stops the supervisor or kills a
    # live sub-agent. The FRESH worker's init clears it so admission resumes.
    # DB-home: resolved from the `ConfigSetting` store (global + overlay rows)
    # + `T3_WORKER_QUIESCING` env; a TOML value is ignored on read. Set via `t3 worker
    # drain` (which writes it) or `config_setting set worker_quiescing`.
    worker_quiescing: bool = setting(
        default=False,
        spec=SettingSpec(
            help=(
                "deploy drain gate — cleared on a fresh init; freeze with `t3 loop preset use off --reason maintenance`"
            ),
            parse=_parse_strict_bool,
        ),
    )


@dataclass
class _ReviewGateSettings:
    """Review-phase evidence gates + review-board admission + the E2E confidence bar."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Gates", "Quality", "Review")

    # Derived from the active overlay's operator registry (``operator_identity_aliases``), never stored.
    user_identity_aliases: list[str] = field(default_factory=list)

    review_auto_daily_cap: int = setting(
        REVIEW_AUTO_DAILY_CAP,
        spec=SettingSpec(
            help=(
                "distinct automatic colleague reviews per day in the owner's time zone, "
                "pristine merge requests in present hours; "
                "requests naming the owner are not counted; 0 admits no automatic review"
            ),
            parse=parse_review_auto_daily_cap,
        ),
    )

    # The per-PR review skill a reviewing dispatch loads for the changed paths it covers; empty leaves the
    # overlay's own review skills. Distinct from ``architectural_review_skill``, the periodic whole-tree sweep.
    review_skill: str = setting("", spec=SettingSpec(help="skill a review dispatch runs", parse=_parse_strict_str))
    # More per-PR review skills a reviewing dispatch may load beside ``review_skill``; alone they select nothing.
    review_skill_alternates: list[str] = setting(
        default_factory=list,
        spec=SettingSpec(
            help="extra per-PR review skills a review dispatch may load",
            parse=_parse_str_list,
        ),
    )


@dataclass
class _CriticGateSettings:
    """The user-proxy critic's posture, the send-proxy destination guard, the bulk-close cap."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Gates", "Quality", "Critic & send proxy")

    # Send-proxy — every outbound artifact (Slack post/DM/react, forge
    # PR/MR/issue comment) routes through ``teatree.core.send_proxy``, which
    # redaction-scans the payload and checks the destination against
    # ``send_proxy_allowlist``. It refuses a non-allowlisted destination and
    # redacts matching terms from the payload.
    # The per-overlay destination allowlist: ``fnmatch`` globs over the raw
    # destination (Slack channel id or ``org/repo`` slug) and the
    # channel-qualified ``<channel>:<destination>`` form.
    # The user's own DM is always allowed (never-lockout carve-out), so an empty
    # allowlist can never gate the bot→user notify path. Per-overlay overridable.
    send_proxy_allowlist: list[str] = setting(
        default_factory=list,
        spec=SettingSpec(help="destinations the send proxy may deliver to", parse=_parse_str_list),
    )


@dataclass
class _ScannerSettings:
    """What the loop fan-out sweeps, and whether it may start at all — box facts, not one loop's."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Loops", "Fan-out & admission")

    standing_start_label: str = setting(
        "",
        spec=SettingSpec(
            help=(
                "issue label an admin's standing yes covers: such an issue starts with no start card; "
                "empty asks for every start"
            ),
            parse=_parse_strict_str,
        ),
    )
    standing_start_assigned: bool = setting(
        default=False,
        spec=SettingSpec(
            help=(
                "an admin's standing yes covers every issue whose assignees are all admins: such an issue starts "
                "with no start card once its check before asking says to start it"
            ),
            parse=_parse_strict_bool,
        ),
    )


@dataclass
class _RetentionSettings:
    """Task-sweep, stack concurrency, control-DB retention windows, and session staleness."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Infrastructure", "Retention & sweeps")

    # Read by the dream pass, the backlog-sweep scanner and retro, so it belongs to no one loop.
    dream_umbrella_url: str = setting(
        "",
        spec=SettingSpec(
            help=(
                "issue whose ticket queues the dream pass's collected gaps for the backlog sweep; blank queues nothing"
            ),
            parse=_parse_strict_str,
        ),
    )


@dataclass
class _PrePublishGateSettings:
    """Slack voice, mr-reminder, the pre-publish gate kill-switches, repo patterns, review batching."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Gates", "Pre-publish")

    # The resolved slug→channel routing table for the cross-repo "my open MRs"
    # reminder; empty default keeps it inert. DB-home: stored as a JSON dict
    # ConfigSetting (``parse_mr_reminder_setting``), rebuilt bespoke by the resolver.
    mr_reminder: MrReminderConfig = setting(
        default_factory=MrReminderConfig,
        spec=SettingSpec(
            help="when and how often a stale review request is chased",
            parse=parse_mr_reminder_setting,
            stored=dict[str, Any],
        ),
    )
    # Snapshot-baseline pre-commit gate (§17.6). When enabled (default), a
    # commit that stages a Playwright visual baseline (a file under
    # `__snapshots__/` / `<spec>-snapshots/`) is refused unless the ticket
    # carries a green + POSTED `E2eMandatoryRun`. Its OWN kill-switch —
    # `snapshot_baseline_gate_enabled` (per-overlay overridable, DB-first) —
    # disables the hook; the reader (`scripts/hooks/check_snapshot_baseline.py`)
    # resolves it through `get_effective_settings`, so a DB `config_setting set`
    # actuates it exactly like the other gates.
    snapshot_baseline_gate_enabled: bool = setting(
        default=True,
        spec=SettingSpec(help="refuse a snapshot diff taken against a stale baseline", parse=_parse_strict_bool),
    )
    # Anti-relaxation + tach-soundness pre-commit gate (§17.6.1/§17.6.2).
    # When enabled (default), the `gate-relaxation` prek hook
    # (`scripts/hooks/check_gate_relaxation.py`) refuses a commit whose staged diff
    # relaxes a lint/coverage constraint or a tach boundary. Its OWN kill-switch —
    # `gate_relaxation_gate_enabled` (per-overlay overridable, DB-first) — disables
    # the hook; the reader resolves it through `get_effective_settings`, so a DB
    # `config_setting set` actuates it exactly like the sibling gates.
    gate_relaxation_gate_enabled: bool = setting(
        default=True,
        spec=SettingSpec(help="refuse a change that weakens a safety gate without approval", parse=_parse_strict_bool),
    )
    # Conventional-Commits title pattern enforced at ``pr create`` BEFORE the
    # gh/glab network call. A non-matching title is rejected with the
    # pattern printed verbatim; the description is independently required to
    # carry a What/Why header. Per-overlay overridable via
    # ``[overlays.<name>].mr_title_regex = "…"`` so an overlay with a different
    # title grammar declares its own pattern without flipping the global.
    mr_title_regex: str = setting(
        DEFAULT_MR_TITLE_REGEX, spec=SettingSpec(help="regex a pull request title must match", parse=_parse_strict_str)
    )
    mr_description_first_line_check: bool = setting(
        default=False,
        spec=SettingSpec(
            help="the first line of a pull request description must match mr_title_regex too",
            parse=_parse_strict_bool,
        ),
    )
    # Each section a pull request description must carry beyond What/Why, with the line its author may write under it;
    # an empty line marks one the change's own text must write: never filled in, and a text without it is refused.
    mr_description_sections: dict[str, str] = setting(
        default_factory=dict,
        spec=SettingSpec(
            help="sections a pull request description must carry, each with the line written when the change has none; "
            "an empty line: the change's own text must write it",
            parse=_parse_str_map,
        ),
    )


@dataclass
class UserSettings(
    _ModeHarnessSettings,
    _LoopSettings,
    _OnBehalfSettings,
    _ReviewGateSettings,
    _CriticGateSettings,
    _ScannerSettings,
    _RetentionSettings,
    _ProvisioningSettings,
    _PrePublishGateSettings,
    _LoopFlagAndCredentialSettings,
    _InboxLoopSettings,
):
    """The ``[teatree]`` settings — the FLAT persisted contract.

    The fields are declared across the private in-file group bases above purely for
    readability; ``UserSettings`` is the sole public API and ``dataclasses.fields()``
    stays inheritance-transparent, so the flat field namespace (DB ``ConfigSetting.key``,
    env overrides, cold database readers, the rename-guard and golden pin) is unchanged.

    Each base's ``GROUP_PATH`` is where its fields render in the settings hierarchy, and
    this bases tuple is the hierarchy's ORDER — ``teatree.config.setting_groups`` reads
    both off the MRO, so adding a base here is all it takes to add a group.

    CLAUDE.md's "composition over mixins" targets behaviour-carrying classes; these bases
    are pure data-declaration with no behaviour, and the flat schema IS the persisted
    contract, so grouping them as declaration bases (not composed attributes) is the
    deliberate divergence — nesting would be a ~160-key data migration, not a refactor.
    The ``tests/config/test_settings_group_partition.py`` guard pins the group field sets
    pairwise-disjoint and their union == ``dataclasses.fields(UserSettings)`` so a
    silently-shadowed duplicate field can never slip in.
    """


@dataclass
class TeaTreeConfig:
    user: UserSettings = field(default_factory=UserSettings)
    raw: dict = field(default_factory=dict)
