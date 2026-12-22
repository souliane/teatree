"""The tenant an e2e task's run signs in to: the customer its ticket names, the default, else an admin's reply.

The worker decides it before the run starts, where the forge can be read, by the rules the instance declares on its e2e
suite (``teatree.agent_sandbox.e2e_tenant_rules``); the run receives it as ``E2E_TENANT`` and ``E2E_APP``.
"""

import base64
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Final
from urllib.parse import quote

from teatree.agent_sandbox.e2e_tenant_rules import (
    CUSTOMER_UNCERTAIN,
    CUSTOMER_UNREAD,
    CustomerEvidence,
    E2eCustomerUncertainError,
    E2eTenant,
    E2eTenantUnavailableError,
    TenantRules,
    TenantRulesError,
    chosen_customer,
    resolve_tenant,
)
from teatree.config.loader import load_e2e_repos
from teatree.core.modelkit.phases import E2E_PHASE, normalize_phase
from teatree.core.models import Task, Ticket
from teatree.core.models.blocked_step import BlockedCause, BlockedStep, StepInTurn, ask_in_turn, asked_in_turn
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.question_heal import refresh_checked_facts
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.utils import git
from teatree.utils.gitlab_project_path import project_of_item_url
from teatree.utils.run import CommandFailedError

__all__ = ["CUSTOMER_UNCERTAIN", "CUSTOMER_UNREAD", "E2eTenantUnavailableError"]

E2E_CUSTOMER_KEY: Final = "e2e_customer"
READ_WHY: Final = "the customer an e2e run signs in to"
CUSTOMER_CHOICE_KEY: Final = "e2e_customer_choice"
_ITEM_IID: Final = re.compile(r"/-/(?:issues|work_items)/(?P<iid>\d+)")


@dataclass(frozen=True, slots=True)
class Suite:
    """The e2e suite that declares tenant rules: its project, branch and rules."""

    project: str
    branch: str
    rules: TenantRules

    @staticmethod
    def declared() -> "Suite | None":
        ruled = [repo for repo in load_e2e_repos() if repo.tenant]
        if not ruled:
            return None
        if len(ruled) > 1:
            msg = f"the e2e suites {', '.join(repo.name for repo in ruled)} each declare tenant rules; one may"
            raise E2eTenantUnavailableError(msg)
        (repo,) = ruled
        project = declared_repos().project_path_by_name.get(repo.name, "")
        if not project:
            msg = f"the e2e suite {repo.name} is not in the repository table, so its customers cannot be read"
            raise E2eTenantUnavailableError(msg)
        try:
            rules = TenantRules.from_table(repo.tenant)
        except TenantRulesError as exc:
            raise E2eTenantUnavailableError(str(exc)) from exc
        return Suite(project, repo.branch, rules)

    def known_customers(self) -> frozenset[str]:
        path = self.rules.customers_file
        project, file = quote(self.project, safe=""), quote(path, safe="")
        api = f"projects/{project}/repository/files/{file}?ref={quote(self.branch)}"
        try:
            answer = json.loads(_read_json(api))
            text = base64.b64decode(str(answer["content"])).decode()
        except Exception as exc:
            msg = f"{CUSTOMER_UNREAD} the customers the e2e suite knows could not be read from {path}: {exc}"
            raise E2eTenantUnavailableError(msg) from exc
        if not (known := self.rules.known_customers(text)):
            msg = f"{CUSTOMER_UNREAD} {path} of the e2e suite names no customer the tenant rules can read"
            raise E2eTenantUnavailableError(msg)
        return known


def _read_json(path: str) -> str:
    from teatree.forge_client import forge_read  # only an e2e dispatch or its wait reads the forge

    return forge_read.read_json(path, why=READ_WHY)


def changed_paths(task: Task) -> list[str]:
    """The paths the ticket's checkouts change, read on the worker, which shares the workspace with the run."""
    paths: list[str] = []
    for worktree in task.ticket.worktrees.all():
        checkout = worktree.checkout_path
        if not checkout:
            continue
        if not Path(checkout).is_dir():
            msg = f"the checkout {checkout} of the ticket is gone, so the app its diff changes cannot be read"
            raise E2eTenantUnavailableError(msg)
        try:
            paths.extend(git.changed_files(repo=checkout))
        except (CommandFailedError, OSError) as exc:
            msg = f"the diff of the checkout {checkout} cannot be read, so the app it changes is unknown: {exc}"
            raise E2eTenantUnavailableError(msg) from exc
    return paths


def ticket_evidence(ticket: Ticket) -> CustomerEvidence:
    """The ticket's labels, title and description as the forge answers its issue now."""
    project, found = project_of_item_url(ticket.issue_url), _ITEM_IID.search(ticket.issue_url)
    if not project or found is None:
        return CustomerEvidence((), str((ticket.extra or {}).get("issue_title") or ""), "")
    try:
        issue = json.loads(_read_json(f"projects/{quote(project, safe='')}/issues/{found['iid']}"))
    except Exception as exc:
        msg = f"{CUSTOMER_UNREAD} the issue {ticket.issue_url} could not be read, so its customer is unknown: {exc}"
        raise E2eTenantUnavailableError(msg) from exc
    labels = issue.get("labels") if isinstance(issue, dict) else None
    return CustomerEvidence(
        tuple(str(label) for label in labels) if isinstance(labels, list) else (),
        str(issue.get("title") or "") if isinstance(issue, dict) else "",
        str(issue.get("description") or "") if isinstance(issue, dict) else "",
    )


def _question(ticket: Ticket, default_customer: str, problem: str = "") -> StepInTurn:
    reply_rule = f"the factory runs on the customer your reply names, else on {default_customer}"

    def step(occurrence: str, settled: DeferredQuestion | None) -> BlockedStep:
        why = f"{problem}, and the earlier card was dismissed" if settled is not None else problem
        return BlockedStep(
            cause=BlockedCause.AMBIGUOUS_REQUIREMENT,
            subject=f"the customer the e2e run of ticket {ticket.pk} signs in to",
            ask=f"Which customer does the e2e run of {ticket.issue_url} test?",
            stuck=f"{why[:1].upper()}{why[1:]}; {reply_rule}.",
            checked=("The ticket's labels, title and description were read.",),
            overlay=FACTORY_OVERLAY,
            occurrence=occurrence,
        )

    return step


def _settled_choice(ticket: Ticket, suite: Suite, known: frozenset[str]) -> str:
    """The pick stored on the ticket, else the one the newest reply to its card makes, stored now."""
    if stored := (ticket.extra or {}).get(CUSTOMER_CHOICE_KEY, {}).get("customer"):
        return stored
    asked = asked_in_turn(_question(ticket, suite.rules.default_customer))
    answered = next((card for card in asked if card.answered_at), None)
    if answered is None:
        return ""
    choice = chosen_customer(answered.answer_text, suite.rules, known)
    ticket.merge_extra(set_keys={CUSTOMER_CHOICE_KEY: {"customer": choice, "card": str(answered.pk)}})
    return choice


def certain_customer(ticket: Ticket, suite: Suite, known: frozenset[str]) -> str:
    """The customer the ticket names, the default when it names none, else the one a reply to its card picked."""
    try:
        return ticket_evidence(ticket).customer(suite.rules, known)
    except E2eCustomerUncertainError as uncertain:
        if choice := _settled_choice(ticket, suite, known):
            return choice
        raise uncertain from None


def _factory_only(ticket: Ticket) -> bool:
    """A ticket of the factory's own project that changes only the factory's repository needs no product customer."""
    repos = declared_repos()
    project = repos.factory_project
    return (
        bool(project)
        and project_of_item_url(ticket.issue_url) == project
        and set(ticket.repos or ()) <= {repos.factory_repo}
    )


def _customer(ticket: Ticket, suite: Suite, *, cooldown: timedelta | None) -> str:
    known = suite.known_customers()
    try:
        return certain_customer(ticket, suite, known)
    except E2eCustomerUncertainError as uncertain:
        try:
            ask_in_turn(
                _question(ticket, suite.rules.default_customer, uncertain.problem),
                cooldown=cooldown,
                refresh_unmirrored=refresh_checked_facts,
            )
        except DeferredQuestionError as refused:
            message = "the stored customer question could not be refreshed safely"
            raise E2eTenantUnavailableError(message) from refused
        raise


def customer_of(ticket: Ticket, *, cooldown: timedelta | None = None) -> str:
    """The customer of *ticket*; an uncertain one is asked for on a card, and refused until a reply picks."""
    if _factory_only(ticket) or (suite := Suite.declared()) is None:
        return ""
    return _customer(ticket, suite, cooldown=cooldown)


def e2e_tenant_for(task: Task) -> str:
    """``"<tenant> <app>"`` for an e2e task, stopped when its customer is not certain; empty without tenant rules."""
    if normalize_phase(task.phase) != E2E_PHASE or _factory_only(task.ticket):
        return ""
    if (suite := Suite.declared()) is None:
        return ""
    chosen: E2eTenant = resolve_tenant(suite.rules, _customer(task.ticket, suite, cooldown=None), changed_paths(task))
    return chosen.grant()


def customer_waits(ticket: Ticket, *, cooldown: timedelta) -> bool:
    """Whether *ticket*'s e2e still waits for its customer; a dismissed card is asked again."""
    try:
        customer_of(ticket, cooldown=cooldown)
    except E2eTenantUnavailableError:
        return True
    return False
