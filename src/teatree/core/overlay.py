import json
import logging
from abc import ABC, abstractmethod
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from teatree.backends.types import Service
from teatree.config.credential_pass_key import PassKeyResolution, resolve_pass_key
from teatree.config.known_settings import RETIRED_CONFIG_SETTINGS
from teatree.core.e2e_scenario import Capture, E2eExtrasContext, Scenario
from teatree.core.gates.merge_guard import MergeGuard
from teatree.core.identity_wiring import AuthoringIdentity, classify_authoring_identity
from teatree.core.mcp_tool_group import McpTool, McpToolGroup
from teatree.core.modelkit.phases import canonicalize_phase_keys, normalize_phase
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.core.overlays.e2e import E2eHooks
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.overlays.optional_hooks import OptionalHooks
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.overlays.registry_error import invalid_registry_value
from teatree.core.overlays.review import ReviewHooks
from teatree.core.overlays.runtime import RuntimeHooks
from teatree.core.provision.variant import Variant
from teatree.core.statusline_segment import StatuslineSegment
from teatree.core.worktree.health import HealthCheck
from teatree.llm.credentials import Credential
from teatree.provisioning.skill_drift import SkillSourceClone
from teatree.types import (
    DEFAULT_MR_TITLE_REGEX,
    DEFAULT_TRANSITION_EMOJIS,
    BaseImageConfig,
    DbImportStrategy,
    ProvisionStep,
    RunCommand,
    RunCommands,
    ServiceSpec,
    SkillMetadata,
    SymlinkSpec,
    ToolCommand,
    ValidationResult,
)
from teatree.utils.forge import FORGE_TOKEN_CREDENTIALS, GITLAB_API_URL
from teatree.utils.run import CommandFailedError, TimeoutExpired

if TYPE_CHECKING:
    from teatree.backends.pubsub import PubsubTokenSource
    from teatree.core.factory.health_signal import HealthSignal
    from teatree.core.factory.log_sources import LogSource
    from teatree.core.models import DeferredQuestion, Worktree
    from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

# Re-export all types so existing ``from teatree.core.overlay import X`` still works.
__all__ = [
    "DEFAULT_TRANSITION_EMOJIS",
    "BaseImageConfig",
    "Capture",
    "DbImportStrategy",
    "E2eExtrasContext",
    "HealthCheck",
    "McpTool",
    "McpToolGroup",
    "MergeGuard",
    "OverlayBase",
    "OverlayConfig",
    "ProvisionStep",
    "RunCommand",
    "RunCommands",
    "Scenario",
    "ServiceSpec",
    "SkillMetadata",
    "SymlinkSpec",
    "ToolCommand",
    "ValidationResult",
    "Variant",
]


# ── Overlay configuration ────────────────────────────────────────────


class OverlayConfig(BaseModel):
    """Typed, fail-closed overlay configuration."""

    model_config = ConfigDict(extra="allow", validate_assignment=True, arbitrary_types_allowed=True)

    gitlab_url: str = GITLAB_API_URL
    code_host: str = ""
    messaging_backend: str = "noop"
    # Slack scope profile: ``"full"`` (default) provisions the read/write-everywhere
    # bot + shared xoxp user token — customer overlays that post across channels and
    # Slack-Connect. ``"dm_only"`` provisions a minimal bot that may talk ONLY to its
    # one owner's DM (``channels:manage`` only to leave public channels, no user token); the loader builds its
    # ``SlackBotBackend`` with ``owner_dm_only=True`` so a non-owner destination fails LOUD.
    slack_scope_profile: str = "full"
    slack_token_ref: str = ""
    # ``user_token_ref`` is a FULL ``pass`` PATH (NOT a prefix like
    # ``slack_token_ref``) holding the human's Slack OAuth token (``xoxp-…``),
    # routed by ``SlackBotBackend`` for reactions on Slack-Connect channels the
    # bot token is rejected on.
    user_token_ref: str = ""
    slack_user_id: str = ""
    slack_app_id: str = ""
    # Setup-time provisioned IM channel id between the per-overlay bot and
    # the user. Populated by ``t3 setup`` calling ``conversations.open``.
    slack_dm_channel_id: str = ""
    ready_labels: list[str] = Field(default_factory=list)
    exclude_labels: list[str] = Field(default_factory=list)
    stale_threshold_days: int = 3
    # The first reminder gap, in days, of a repository on the slower review schedule.
    slow_review_base_days: int = Field(default=7, ge=1)
    notion_database_id: str = ""
    # The Notion page property teatree reads for a ticket's status; non-secret.
    notion_status_property: str = "Status"
    mr_close_ticket: bool = False
    # When True the pre-push ship gate REJECTS any auto-close keyword instead of
    # silently rewriting it; teatree's own overlay leaves it False.
    forbid_close_keywords: bool = False
    teardown_removes_pass_entries: bool = False
    known_variants: list[str] = Field(default_factory=list)
    pr_auto_labels: list[str] = Field(default_factory=list)
    # The standing reviewer policy: usernames set as REVIEWERS in the same POST that
    # opens the PR, so no agent ever needs a direct-assignment call. Empty in core.
    pr_auto_reviewers: list[str] = Field(default_factory=list)
    frontend_repos: list[str] = Field(default_factory=list)
    workspace_repos: list[str] = Field(default_factory=list)
    protected_branches: list[str] = Field(default_factory=list)
    # ``identity_aliases`` groups one human's handles across forges so the
    # disposition scanner can suppress self-handoff churn without conflating
    # genuinely-distinct humans.
    identity_aliases: list[list[str]] = Field(default_factory=list)
    # Privacy-redaction patterns scanned by the pre-publish
    # privacy gate before every public-repo write; empty in core.
    privacy_redact_terms: list[str] = Field(default_factory=list)
    privacy_block_patterns: list[str] = Field(default_factory=list)
    # The overlay's own team Slack channels: a post there may carry its private terms, never its blocked patterns.
    privacy_trusted_slack_channels: list[str] = Field(default_factory=list)
    public_repos: list[str] = Field(default_factory=list)
    # ``owned_repos`` is the SCOPE axis (forge-host-keyed namespace patterns).
    # ORTHOGONAL to VISIBILITY (the forge probe) and COLLABORATION
    # (``author_is_self``). Owned gates ONLY the unknown-repo approval decision,
    # never merge-without-review. See ``teatree.core.intake.repo_scope``.
    owned_repos: dict[str, list[str]] = Field(default_factory=dict)
    # The GitHub Projects v2 board whose order intake follows; number 0 names none, so GitHub issues stay unranked.
    github_project_owner: str = ""
    github_project_number: int = 0
    # Opt-in for the unknown-repo approval gate (``owned_repo_guard``). Default
    # False keeps every unmodified overlay inert; fail-CLOSED when True + owned.
    require_owned_repo_approval: bool = False
    # Per-overlay skills loaded alongside the active lifecycle skill.
    companion_skills: list[str] = Field(default_factory=list)
    # Per-stage ADDITIONAL skills, keyed by canonical phase token (see
    # ``core.modelkit.phases``). Always additive on top of the lifecycle skill,
    # the overlay skill, and ``companion_skills`` — never a replacement. Code
    # default per overlay (``STAGE_SKILLS`` in its settings module), DB-overridable
    # via the ``overlays`` registry row exactly like ``required_third_party_services``.
    # Keys are canonicalized on validation so a stored alias (``review``) and a
    # lookup gerund (``reviewing``) resolve to one entry; an unknown phase key
    # fails LOUD at config load.
    stage_skills: dict[str, list[str]] = Field(default_factory=dict)
    # Tried in order before a factory dispatch opens; a phase with no list keeps ``agent_harness``.
    factory_phase_harness_candidates: dict[str, list[str]] = Field(default_factory=dict)
    # The clones whose reviewed ref is the source of truth for the skills installed
    # on this box; one that names a ``url`` is cloned and fetched at every install.
    # An install is a physical COPY, so declaring the source is also what lets
    # ``t3 doctor`` compare the two and FAIL on a stale or never-installed skill.
    # Empty in core: no declared source, no drift reported.
    skill_source_clones: list[SkillSourceClone] = Field(default_factory=list)
    # The single skill injected alongside ``/t3:review`` for a reviewer sub-agent; empty declares none.
    pr_review_companion: str = ""
    # The third-party services this overlay needs wrapped as MCP tool groups.
    # Code default per overlay (settings.py tier), DB-overridable via the
    # ``overlays`` registry row; a JSON list of service names validates against
    # the ``Service`` enum and fails loud on an unknown one. Empty default =
    # an undeclared overlay wraps nothing (fail-closed).
    required_third_party_services: frozenset[Service] = Field(default_factory=frozenset[Service])
    sentry_org: str = ""
    sentry_url: str = "https://sentry.io"
    # Settings promoted to an overlay code default: genuinely-constant, public
    # skill / regex values whose code default now lives on the overlay, still
    # DB-overridable. ``get_effective_settings`` reads each as
    # env -> DB(overlay) -> DB(global) -> THIS overlay code default ->
    # ``UserSettings`` dataclass default (see ``config.overlay_code_defaults``).
    # Defaults MIRROR the ``UserSettings`` dataclass defaults so a bare overlay is
    # a no-op; the public overlay promotes ``review_skill`` via its
    # ``overlay_settings.py`` (``REVIEW_SKILL``).
    review_skill: str = ""
    review_skill_alternates: list[str] = Field(default_factory=list)
    # An optional review-assignment bot: ``app_id``, ``line`` (groups ``repo``, ``iid``) and ``group``.
    review_handover: dict[str, str] = Field(default_factory=dict)
    dogfood_smoke_fixture_url: str = ""
    mr_title_regex: str = DEFAULT_MR_TITLE_REGEX
    # The dashboard header mark (a static path an overlay ships in its package's ``static/`` dir) and name.
    brand_logo: str = "dash/mark.png"
    brand_title: str = ""
    # fnmatch patterns over ``namespace/repo`` whose publishes lose their auto-close trailers.
    close_trailer_banned_namespaces: list[str] = Field(default_factory=list)
    # The overlays the full-fleet scanners sweep; empty sweeps every registered one.
    scanned_overlays: list[str] = Field(default_factory=list)
    # The overlay the dogfood smoke exercises; empty takes the one that owns core's checkout.
    dogfood_smoke_target: str = ""

    def __init__(self, settings_module: str = "", overlay_name: str = "", **data: object) -> None:
        super().__init__(**{key: value for key, value in data.items() if not self._ignore_retired_setting(key)})
        # A plain instance dict, not a Pydantic ``PrivateAttr`` — an overlay
        # subclass may set arbitrary private (underscore) instance attributes,
        # which the ``__setattr__`` override below routes past Pydantic.
        object.__setattr__(self, "_secret_pass_keys", {})
        object.__setattr__(self, "_pass_key_scope", "")
        if settings_module:
            self._load_settings(settings_module)
        if overlay_name:
            self.apply_toml_overrides(overlay_name)

    @staticmethod
    def _ignore_retired_setting(name: str) -> bool:
        if name in OverlayConfig.model_fields:
            return False
        if reason := RETIRED_CONFIG_SETTINGS.get(name):
            logger.warning("Ignoring %s: %s", name, reason)
            return True
        return False

    def __setattr__(self, name: str, value: object) -> None:
        if self._ignore_retired_setting(name):
            return
        # Route past Pydantic's field machinery for the two overlay-config idioms
        # a plain object supports but a strict model does not — but ONLY for names
        # that are not declared model fields: private state (secret holders,
        # caches — single-underscore names) and per-instance method overrides
        # (``config.get_slack_token = lambda: ...`` in tests / dynamic
        # overlays). Both land in the instance ``__dict__`` via
        # ``object.__setattr__`` so a callable override shadows the class method
        # exactly as normal Python attribute resolution does. A DECLARED field
        # ALWAYS takes the validated model path, even when the assigned value is a
        # callable — so a settings module that assigns a callable to a typed field
        # fails LOUD (the fail-closed contract) instead of silently bypassing
        # validation. Dunder ``__pydantic_*`` internals and real data fields keep
        # the validated path.
        fields = type(self).model_fields
        if name not in fields and ((name.startswith("_") and not name.startswith("__")) or callable(value)):
            object.__setattr__(self, name, value)
        else:
            # Pydantic's ``validate_assignment`` path REBUILDS ``__dict__`` from
            # the validated fields, silently dropping every plain instance entry
            # the branch above stored (the ``_secret_pass_keys`` registry, secret
            # holders, per-instance overrides). ``_load_settings`` interleaves
            # plain-setting assignments with ``*_PASS_KEY`` registrations, so
            # without restoring them only the secrets registered after the LAST
            # plain assignment survived — every earlier credential (e.g. a
            # ``gitlab_token``) silently resolved to ``""``. Snapshot the
            # non-field entries and restore any the rebuild dropped.
            plain_entries = {
                key: kept for key, kept in self.__dict__.items() if key not in fields and not key.startswith("__")
            }
            super().__setattr__(name, value)
            for key, kept in plain_entries.items():
                if key not in self.__dict__:
                    object.__setattr__(self, key, kept)

    def _load_settings(self, module_path: str) -> None:
        mod = import_module(module_path)
        for name in dir(mod):
            if not name.isupper() or name.startswith("_"):
                continue
            value = getattr(mod, name)
            if name.endswith("_PASS_KEY"):
                # NOTION_TOKEN_PASS_KEY → get_notion_token() reads from pass
                attr_name = name.removesuffix("_PASS_KEY").lower()
                self._register_secret(attr_name, str(value))
            else:
                setattr(self, name.lower(), value)

    def apply_toml_overrides(self, overlay_name: str) -> None:
        """Apply ``[overlays.<overlay_name>]`` overrides from the DB overlays registry."""
        from teatree.config import load_config

        self._pass_key_scope = overlay_name
        config = load_config()
        overlay_cfg = config.raw.get("overlays", {}).get(overlay_name, {})
        for key, value in overlay_cfg.items():
            if key in {"class", "path"}:
                continue  # reserved keys for overlay discovery
            if key.endswith("_pass_key"):
                logger.warning(
                    "Ignoring %s in the overlays registry for %r: it is a per-key setting now", key, overlay_name
                )
            elif self._ignore_retired_setting(key):
                continue
            elif key in self._declared_setting_names():
                try:
                    setattr(self, key, value)
                except ValidationError as exc:
                    raise invalid_registry_value(overlay_name, key, exc) from exc
            else:
                logger.warning(
                    "Ignoring %s in the overlays registry for %r: it is not a declared overlay setting",
                    key,
                    overlay_name,
                )

    def registry_value(self, key: str) -> object | None:
        """What the overlays registry itself stores for *key* on this overlay; a declared default is not stored."""
        from teatree.config import load_config

        entry = load_config().raw.get("overlays", {}).get(self.__dict__.get("_pass_key_scope", ""), {})
        return entry.get(key) if isinstance(entry, dict) else None

    def reread_registry(self) -> None:
        """Apply the overlays registry again, so a value changed since discovery is the one in force."""
        self.apply_toml_overrides(self.__dict__.get("_pass_key_scope", ""))

    def _declared_setting_names(self) -> set[str]:
        from_settings_module = {name for name in self.model_extra or {} if not name.startswith("_")}
        return set(type(self).model_fields) | from_settings_module

    def _secret_registry(self) -> dict[str, str]:
        """The declared ``*_PASS_KEY`` defaults ``__init__`` installs in the instance ``__dict__``."""
        return self.__dict__.setdefault("_secret_pass_keys", {})

    def _register_secret(self, attr_name: str, pass_key: str) -> None:
        self._secret_registry()[attr_name] = pass_key

    def declared_credentials(self) -> frozenset[str]:
        return frozenset(self._secret_registry())

    def resolve_pass_key(self, name: str) -> PassKeyResolution:
        """The route of *name*; an instance on GitHub has GitLab's token only where it stores a route for it."""
        scope = self.__dict__.get("_pass_key_scope", "")
        off_forge = self.code_host == "github" and name == FORGE_TOKEN_CREDENTIALS["gitlab"]
        default = "" if off_forge else self._secret_registry().get(name, "")
        return resolve_pass_key(name, overlay_name=scope, declared_default=default)

    def secret_pass_key(self, name: str) -> str:
        """The ``pass`` entry *name* is routed to on this venue, or ``""`` when unconfigured."""
        return self.resolve_pass_key(name).value

    def _read_entry(self, name: str) -> str:
        if not (pass_key := self.secret_pass_key(name)):
            return ""
        from teatree.utils.secrets import read_pass

        return read_pass(pass_key)

    def _read_secret(self, name: str) -> str:
        return Credential.recorded(self._read_entry(name))

    # ── Secret getters (override in subclass or via *_PASS_KEY) ──────

    @property
    def declares_messenger(self) -> bool:
        """Whether it names a messaging backend; one whose credential reads empty is still named."""
        return self.messaging_backend not in {"", "noop"}

    def get_gitlab_token(self) -> str:
        return self._read_secret("gitlab_token")

    def get_github_token(self) -> str:
        return self._read_secret("github_token")

    def get_gitlab_token_for_remote(self, remote: str) -> str:
        """The GitLab credential to act as on *remote*, defaulting to the overlay-wide one.

        An overlay overrides this only where one repo must be written under a
        DIFFERENT identity than the rest — the forge makes an MR's AUTHOR ineligible
        to approve it, so authoring under a scoped credential is what keeps the
        OWNER'S account eligible.
        """
        del remote
        return self.get_gitlab_token()

    def authoring_identity_on(self, remote: str) -> AuthoringIdentity:
        """Whose credential *remote*'s MRs are actually written under, three-valued.

        The boolean below cannot separate "the scoped credential resolved to the owner's" from
        "it did not resolve at all", so a venue that cannot reach its bot reads exactly like a
        repo the owner authors by design. ``t3 doctor check`` needs them apart.
        """
        if not remote:
            return AuthoringIdentity.OWNER
        return classify_authoring_identity(
            owner_token=self.get_gitlab_token(), scoped_token=self.get_gitlab_token_for_remote(remote)
        )

    def acts_as_distinct_identity_on(self, remote: str) -> bool:
        """Whether MRs on *remote* are authored by someone other than the owner.

        The one question the override above exists to answer, asked directly: a
        repo handed its own credential is written by a non-human, which keeps the
        owner's ACCOUNT eligible to review and approve;
        every other repo is written as the owner themselves. Anything that makes the
        owner's account a CHECKER — the standing
        ``pr_auto_reviewers`` policy, the catch-up pass that applies it to MRs
        already open — is scoped by this, so it can never name the owner as
        reviewer of their own MR.

        Fails conservative: only a credential that RESOLVED to something other than the owner's
        answers ``True``. An unresolvable one is merely unequal, and answers ``False``.
        """
        return self.authoring_identity_on(remote) is AuthoringIdentity.DISTINCT

    def get_gitlab_username(self) -> str:
        return self._read_entry("gitlab_username")

    def get_slack_token(self) -> str:
        return self._read_secret("slack_token")

    def get_pubsub_token_source(self) -> "PubsubTokenSource | None":
        return None

    def get_log_history_source(self) -> "LogSource | None":
        return None

    def get_notion_token(self) -> str:
        # Wired via the ``notion_token_pass_key`` overlay config; default empty
        # means the runtime Notion status-sync is a clean no-op.
        return self._read_secret("notion_token")

    def get_sentry_token(self) -> str:
        return self._read_secret("sentry_token")

    # ── Structured getters (need logic, can't be plain constants) ────

    def get_review_broadcast_channels(self, repo: str = "") -> list[tuple[str, str]]:
        """The channels colleagues broadcast review asks in, ``(name, id)`` each; empty reads none."""
        del repo  # default impl is repo-agnostic; overrides may consult it.
        return []

    def get_transition_emojis(self) -> dict[str, str]:
        override = getattr(self, "transition_emojis", None)
        if isinstance(override, dict):
            return {**DEFAULT_TRANSITION_EMOJIS, **override}
        return dict(DEFAULT_TRANSITION_EMOJIS)

    def get_review_companion_skills(self) -> list[str]:
        """Return the skills a reviewer must hold, deduped and order-preserving."""
        return list(dict.fromkeys(s for s in [self.pr_review_companion, *self.companion_skills] if s))

    @field_validator("stage_skills", "factory_phase_harness_candidates", mode="after")
    @classmethod
    def _canonicalize_phase_keys(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        return canonicalize_phase_keys(value)

    def get_stage_skills(self, phase: str) -> list[str]:
        return list(self.stage_skills.get(normalize_phase(phase), []))


# ── Overlay base class ───────────────────────────────────────────────


class OverlayBase(
    ProvisioningHooks, RuntimeHooks, E2eHooks, ReviewHooks, ConnectorHooks, MetadataHooks, OptionalHooks, ABC
):
    def owner_question_problems(self, row: "DeferredQuestion") -> list[str]:
        """Additional reasons this overlay keeps a question internal at send time."""
        return []

    def owner_words(self) -> list[str | frozenset[str]]:
        """The owner's words this overlay records, as texts or as frozensets of their shingle digests.

        No text written to a repository may reproduce them.
        """
        return []

    django_app: str | None = None
    #: A class-level template only: ``__init__`` gives each instance its own copy, because discovery
    #: mutates ``overlay.config`` and a shared one would bleed one overlay's settings into another.
    config: OverlayConfig = OverlayConfig()

    def __init__(self) -> None:
        super().__init__()
        self.config = type(self).config.model_copy(deep=True)

    # ── Required hooks ───────────────────────────────────────────────

    @abstractmethod
    def get_repos(self) -> list[str]:
        raise NotImplementedError

    @abstractmethod
    def get_provision_steps(self, worktree: "Worktree") -> list[ProvisionStep]:
        raise NotImplementedError

    # ── Repo identity ────────────────────────────────────────────────

    def get_workspace_repos(self) -> list[str]:
        if self.config.workspace_repos:
            return list(self.config.workspace_repos)
        return self.get_repos()

    # ── Statusline contribution ──────────────────────────────────────

    def get_statusline_segments(self) -> list[StatuslineSegment]:
        """Inline statusline segments this overlay contributes."""
        return []

    # ── Issue / reference resolution ─────────────────────────────────

    def get_issue_title(self, url: str) -> str:
        from teatree.core.backend_registry import get_backend_provider

        host = get_backend_provider().get_code_host(self)
        if host is None:
            return ""
        try:
            data = host.get_issue(url)
        except (httpx.HTTPError, CommandFailedError, TimeoutExpired, json.JSONDecodeError, OSError) as exc:
            logger.warning("get_issue_title fetch failed for %s: %s", url, exc)
            return ""
        title = data.get("title", "") if isinstance(data, dict) else ""
        return str(title)

    def is_issue_done(self, issue_data: "RawAPIDict") -> bool:
        state = issue_data.get("state")
        return isinstance(state, str) and state in {"closed", "completed"}

    def resolve_mr_token(self, iid: int) -> str | None:
        """Return the canonical URL for ``!<iid>`` on this overlay's code host."""
        from teatree.core.reference_linkifier import ReferenceResolver

        return ReferenceResolver.from_overlay(self).resolve_mr(iid)

    def resolve_issue_token(self, iid: int) -> str | None:
        """Return the canonical URL for ``#<iid>`` on this overlay's code host."""
        from teatree.core.reference_linkifier import ReferenceResolver

        return ReferenceResolver.from_overlay(self).resolve_issue(iid)

    # ── Loop / factory operational hooks ─────────────────────────────

    def get_health_signals(self) -> list["HealthSignal"]:
        """Overlay operational-health signals for the global aggregator (default none)."""
        return []

    def get_status_counts(self) -> dict[str, int]:
        """Named counts this overlay adds to ``full-status`` (default none)."""
        return {}

    def get_checking_sources(self) -> list[str]:
        """Return extra "needs you" source identifiers for ``t3 <overlay> checking show``."""
        return []

    def get_eval_scenarios_dir(self) -> Path | None:
        """Return the directory holding overlay-contributed behavioral eval scenarios.

        ``None`` means "I contribute none"; a returned path is a claim the directory
        EXISTS, and discovery degrades the catalog when it does not. Never collapse a
        missing directory into ``None`` — that reports a defect as the legitimate answer.
        """
        return None
