"""Overlay config and metadata hooks: credentials, labels, URLs, CI.

Pure configuration surfaces and metadata helpers; no provisioning or runtime logic.
"""

import importlib
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, override

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from teatree.core.overlay import SkillMetadata
from teatree.core.overlays.metadata import MetadataHooks
from teatree.forge_writes.factory_bot_authored import bot_authors
from teatree.paths import teatree_source_root
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.deferred_hooks import ColdReview, UntrustedText
from teatree.seam_default.e2e_repo import declared_e2e_config
from teatree.seam_default.registry_keys import DefaultRegistryKeys
from teatree.seam_default.repos import declared_repos
from teatree.smoke import smoke_rubric
from teatree.started_tickets.title_shape import TitleShape, checked_template
from teatree.ticket_intake.intake_routing import HUMAN_ONLY_LABELS
from teatree.user_secrets.slack_user_token import owner_slack_id, owner_slack_user_token
from teatree.utils.forge import FORGE_HOSTS

if TYPE_CHECKING:
    from teatree.backends.pubsub import PubsubTokenSource
    from teatree.core.models import Task
    from teatree.core.models.deferred_question import DeferredQuestion
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import TicketExtra
    from teatree.core.notify_targets import Addressee
    from teatree.loop.inbound_reading import InboundReader


def _default_db_name(worktree_path: Path, variant: str) -> str:
    slug = worktree_path.name.replace("-", "_")
    return f"{slug}_{variant}" if variant else slug


class DecisionSnippet(BaseModel):
    """A forge snippet whose rows naming a ticket are read as its recorded decisions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    project: str
    id: int
    label: str = "snippet"


class DefaultOverlayConfig(DefaultRegistryKeys):
    """instance-specific overlay configuration (credentials, labels, URLs).

    Values are loaded from ``teatree.seam_default.overlay_settings`` — the single
    source of truth shared with ``teatree/settings.py``.
    """

    decision_snippets: list[DecisionSnippet] = Field(default_factory=list)
    factory_instance_name: str = ""
    factory_unmarked_owner: str = ""
    forge_write_cap_per_day: int = 0
    forge_write_cap_per_item_per_hour: int = 0
    forge_write_label_allowlist: list[str] = Field(default_factory=list)
    intake_foreign_loop_labels: tuple[str, ...] = ()
    mr_title_template: Annotated[str, AfterValidator(checked_template)] = ""
    mr_title_types: dict[str, str] = Field(default_factory=dict)
    partner_channels: list[str] = Field(default_factory=list)
    review_nag_fallback_mention: str = ""
    review_nag_group_handle: str = ""
    review_request_mention: str = ""
    seat_deadlines: dict[str, float] = Field(default_factory=dict)
    smoke_live_task: str = ""
    smoke_notion_page: str = ""
    smoke_notion_sandbox_page: str = ""
    smoke_score_recipe: dict[str, Any] = Field(default_factory=dict)
    smoke_sentry_project: str = ""
    smoke_sign_in_page: str = ""
    smoke_slack_user_read_message: str = ""
    source_published_skills: list[str] = Field(default_factory=list)
    sweep_listing_reuse_seconds: float = 0.0

    def __init__(self, overlay_name: str = "") -> None:
        super().__init__(settings_module="teatree.seam_default.overlay_settings", overlay_name=overlay_name)
        self._apply_intake_exclusions()

    @override
    def apply_toml_overrides(self, overlay_name: str) -> None:
        super().apply_toml_overrides(overlay_name)
        self._apply_intake_exclusions()

    def _apply_intake_exclusions(self) -> None:
        self.exclude_labels = list(dict.fromkeys([*self.exclude_labels, *HUMAN_ONLY_LABELS]))

    @override
    def get_pubsub_token_source(self) -> "PubsubTokenSource":
        from teatree.google_tokens.broker_client import GITLAB_EVENTS_SOCKET, GitLabEventsTokenSource

        return GitLabEventsTokenSource(GITLAB_EVENTS_SOCKET)

    def get_gitlab_url(self) -> str:
        return str(self.gitlab_url)

    def get_partner_channels(self) -> list[str]:
        return list(getattr(self, "partner_channels", []))

    @override
    def get_review_broadcast_channels(self, repo: str = "") -> list[tuple[str, str]]:
        """The engineering review channel the instance declares; none while it declares none."""
        del repo
        channel = declared_repos().review_channel
        return [channel] if channel.channel_id else []

    @override
    def get_gitlab_token_for_remote(self, remote: str) -> str:
        if bot_authors(remote, self.get_gitlab_url()):
            return self._read_secret("gitlab_factory_bot_token")
        return self.get_gitlab_token()

    def get_dev_db_password(self) -> str:
        return self._read_secret("dev_db_password")

    @override
    def get_slack_token(self) -> str:
        return owner_slack_user_token(owner_slack_id())


class DefaultMetadataHooks(MetadataHooks):
    """instance-specific project metadata, CI paths, MR validation, and tools."""

    config: DefaultOverlayConfig
    cold_review = ColdReview()
    untrusted_text = UntrustedText()
    self_review_neutral_paths = (smoke_rubric.PATH,)

    def decision_source_lines(self, ticket: "Ticket") -> tuple[tuple[str, str], ...]:
        from teatree.forge_client.decision_snippets import snippet_decisions

        return snippet_decisions(ticket, getattr(self.config, "decision_snippets", ()))

    @override
    def deny_list_line(self, tool_name: str, tool_input: "Mapping[str, object]", cwd: str = "") -> str | None:
        from teatree.session_guard.deny_list import fixed_refusal

        return fixed_refusal(tool_name, dict(tool_input), cwd) or ""

    @override
    def get_followup_repos(self) -> list[str]:
        return list(declared_repos().followup_project_paths)

    @override
    def finalize_description(self, description: str, *, ticket: "Ticket", repo: str) -> str:
        from teatree.seam_default.description_lines import finalize_description

        return finalize_description(description, ticket=ticket, repo=repo)

    @override
    def work_item_return_lines(self) -> tuple[str, ...]:
        from teatree.ticket_intake.work_item_routing import ABOUT_FACTORY_LINES

        return ABOUT_FACTORY_LINES

    @override
    @staticmethod
    def choose_filing_repo(*, title: str, body: str, candidates: tuple[str, ...]) -> str:
        from teatree.ticket_intake.work_item_routing import choose_filing_repo

        return choose_filing_repo(title, body)

    @override
    def get_issue_tracker_projects(self) -> list[str]:
        return [tracker.project_path for tracker in declared_repos().trackers if tracker.routes]

    @override
    def build_pr_title(self, *, branch: str, subject: str, body: str, issue_url: str) -> str:
        """The title the instance's ``mr_title_template`` and ``mr_title_types`` make of the ticket, else the subject."""
        from teatree.started_tickets.factory_branch import branch_kind

        shape = TitleShape(self.config.mr_title_template, self.config.mr_title_types, self.title_regex())
        return shape.title(kind=branch_kind(branch), subject=subject, issue_url=issue_url)

    @override
    def get_skill_metadata(self) -> SkillMetadata:
        # ``skill_root`` is absolute: the discovery sites resolve it as a path, not relative to the project.
        return {
            "skill_root": str(teatree_source_root() / "skills"),
            "remote_patterns": [
                f"*{FORGE_HOSTS[repo.forge]}[:/]{repo.project_path}{suffix}"
                for repo in declared_repos().row.repositories
                for suffix in ("", ".git")
            ],
        }

    @override
    def get_e2e_config(self) -> dict[str, str]:
        from teatree.agent_sandbox.run_context import e2e_config_in_run  # imports the models

        in_run = e2e_config_in_run()
        return declared_e2e_config() if in_run is None else in_run

    @override
    def detect_variant(self) -> str:
        raw = os.environ.get("WT_VARIANT", "").strip()
        return declared_repos().row.tenant_of(raw)

    @staticmethod
    def answer_in_words(
        text: str, question: "DeferredQuestion", *, reader: "InboundReader", live_options: list[dict] | None
    ) -> str | None:
        from teatree.owner_asks.filing_cards import FILING_MARKER_PREFIX
        from teatree.owner_asks.option_reading import answer_in_words as read
        from teatree.started_tickets.asks import ASK_PREFIX

        asks_answer_only = question.dedupe_marker.startswith(ASK_PREFIX)
        answer = read(text, question, reader=reader, live_options=live_options, answers_only=asks_answer_only)
        if answer is not None and question.dedupe_marker.startswith(FILING_MARKER_PREFIX):
            return text.strip()
        return answer

    @staticmethod
    def recovered_halts(questions: Sequence["DeferredQuestion"]) -> dict[int, str]:
        from teatree.started_tickets.halt_recovery import recovered_halts

        return recovered_halts(questions)

    @staticmethod
    def ask_ticket_pk(question: "DeferredQuestion") -> int | None:
        from teatree.started_tickets.asks import parse_ask

        ask = parse_ask(question)
        if ask is not None:
            return ask.ticket_pk
        cards = importlib.import_module("teatree.owner_asks.cards")
        return cards.ask_card_ticket_pk(question)

    @staticmethod
    def answer_starts_ticket_work(question: "DeferredQuestion") -> bool:
        """Whether the answer recorded on a stopped ticket's card starts work on it again: every option but ignore."""
        from teatree.started_tickets import asks

        if not question.dedupe_marker.startswith(asks.ASK_PREFIX):
            return False
        return asks.read_answer(question.answer_text) not in {None, asks.Answer.IGNORE}

    def branch_name(self, *, ticket_number: str, description: str) -> str:
        from teatree.started_tickets.factory_branch import factory_branch_name

        return factory_branch_name(
            ticket_number=ticket_number, description=description, types=self.config.mr_title_types
        )

    @staticmethod
    def filing_repo_for(envelope: Mapping[str, object]) -> str | None:
        from teatree.ticket_intake import work_item_routing

        return work_item_routing.flagged_filing_repo(FACTORY_OVERLAY, envelope)

    @staticmethod
    def parent_result_brief(task: "Task", parts: list[str], result: object) -> str:
        from teatree.brief_fencing import parent_result_brief as module

        return module.parent_result_brief(task, parts, result)

    @staticmethod
    def open_owner_ask_rows() -> tuple[str, ...]:
        from teatree.owner_asks.report import coordinator_rows

        return coordinator_rows()

    @staticmethod
    def phase_brief_lines(task: "Task", phase: str) -> tuple[str, ...]:
        from teatree.owner_asks.planning_questions import planning_brief_lines

        return planning_brief_lines(task, phase)

    @staticmethod
    def planning_question_recipient(
        question: "DeferredQuestion", ticket: "Ticket", owner_id: str
    ) -> "Addressee | None":
        from teatree.owner_asks.planning_questions import question_recipient

        return question_recipient(question, ticket, owner_id)

    @staticmethod
    def validated_extra(extra: dict | None) -> "TicketExtra":
        from teatree.started_tickets import rounds

        return rounds.validated_extra(extra)
