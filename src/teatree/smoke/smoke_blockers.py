"""What a failed smoke check usually means and how to fix it: one table, matched against the error line."""

import re
from collections.abc import Callable
from dataclasses import dataclass

from teatree.config.loader import clone_root
from teatree.config.settings_loop_owned import GITLAB_EVENTS_SUBSCRIPTION
from teatree.core.overlay_loader import get_overlay
from teatree.core.worktree.clone_provision import ensure_clone
from teatree.seam_default.credentials import FACTORY_OVERLAY

_CLONE_ERROR = re.compile(r"missing local clone for (?P<slug>\S+)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class KnownBlocker:
    key: str
    pattern: str
    connector: str
    cause: str
    fix: str
    apply: Callable[[str], bool] | None = None


def make_the_clone(error: str) -> bool:
    found = _CLONE_ERROR.search(error)
    name = found["slug"].rstrip(".,;:").rsplit("/", 1)[-1] if found else ""
    return bool(name) and ensure_clone(clone_root(), name, get_overlay(FACTORY_OVERLAY)) is not None


KNOWN_BLOCKERS: tuple[KnownBlocker, ...] = (
    KnownBlocker(
        "missing-clone",
        _CLONE_ERROR.pattern,
        "git",
        "The factory has no local copy of the repository, so it cannot claim the work.",
        "Make the clone on this box.",
        apply=make_the_clone,
    ),
    KnownBlocker(
        "claim-push-refused",
        r"refs/teatree/claims",
        "gitlab",
        "The factory's git login cannot push the marker that claims a ticket.",
        "Let the factory's git login push claim markers to the repository.",
    ),
    KnownBlocker(
        "admin-pool-missing",
        r"owner[- ]pool",
        "gitlab",
        "An admin's own GitLab token is not loaded, so the factory cannot approve or merge as that admin.",
        "Create the owner pool secret in Secret Manager; its first value is the admin's own token, added as a version.",
    ),
    KnownBlocker(
        "event-route-missing",
        re.escape(GITLAB_EVENTS_SUBSCRIPTION),
        "gitlab",
        "GitLab events cannot reach the factory, so it learns of changes only by polling.",
        "Create the event route: the Pub/Sub pull subscription for GitLab events, readable by the worker's identity.",
    ),
    KnownBlocker(
        "event-not-handled",
        r"event not handled",
        "forge events",
        "An event reached the factory and was kept, and its handler has not run.",
        "Read the event handler's log on the worker and restart the worker if it is not running.",
    ),
    KnownBlocker(
        "event-no-wake",
        r"event did not wake",
        "forge events",
        "An event was handled and the ship loop did not run sooner for it.",
        "Read the loop status: the ship loop has to be enabled and its timer pending.",
    ),
    KnownBlocker(
        "live-offline",
        r"live offline",
        "live control",
        "No worker on this host answered for the task, so a running agent cannot be reached.",
        "Check that the worker runs and that the named task is still running.",
    ),
    KnownBlocker(
        "live-rejected",
        r"live rejected",
        "live control",
        "The worker answered and refused the command, or its delivery is unknown.",
        "Read the receipt's code: the task has to be a running planning or implementing task.",
    ),
    KnownBlocker(
        "coordinator-level-open",
        r"coordinator level open",
        "coordinator",
        "A message from a sender the factory does not know got past the level check of the coordinator route.",
        "Repair the level check before anything else: only a known sender may reach the coordinator.",
    ),
    KnownBlocker(
        "coordinator-not-answering",
        r"coordinator not answering",
        "coordinator",
        "An admin message has no confirmed reply, or the coordinator's task is parked on a usage window.",
        "Read the coordinator's last task and the model route it uses.",
    ),
    KnownBlocker(
        "mailbox-no-peer",
        r"mailbox no peer",
        "agent mailbox",
        "No live peer was listed, so a message between agents cannot be delivered now.",
        "Check that a coordinator session runs while the smoke run does, then start the run again.",
    ),
    KnownBlocker(
        "secret-not-cached",
        r"secret[- ]cache|secret '[^']*' not (?:found|cached)",
        "secrets",
        "A secret the factory needs is not in its secret cache on this box.",
        "Create the secret in Secret Manager; the factory's secret refresher then loads it into the cache by itself.",
    ),
    KnownBlocker(
        "bot-no-access",
        r"(?:404|403)\b.*\b(?:project|repository)|not a member|insufficient scope",
        "gitlab",
        "The factory's bot account has no access to that repository.",
        "Give the factory's bot account access to the repository.",
    ),
    KnownBlocker(
        "slack-user-token-absent",
        r"no (?:Slack )?user token",
        "slack user token",
        "The factory has no user token for Slack on this host, so it cannot read what the bot was not added to.",
        "Store the admin's user token on the worker: run t3 setup slack-user-token.",
    ),
    KnownBlocker(
        "slack-scope-missing",
        r"missing_scope",
        "slack user token",
        "The user token's app lacks a scope the read needs.",
        "Add the scope the refusal names to the user token's app and re-authorise.",
    ),
    KnownBlocker(
        "slack-channel-unreadable",
        r"channel_not_found|not_in_channel|access_denied|no_permission",
        "slack user token",
        "The user token cannot read that conversation.",
        "Check the named link and that the admin can read the conversation.",
    ),
    KnownBlocker(
        "slack-message-not-found",
        r"message was not found|message_not_found",
        "slack user token",
        "The named message is not in that conversation.",
        "Name a message that exists in the setting.",
    ),
    KnownBlocker(
        "browser-plugin-missing",
        r"unrecognized arguments: --browser|No module named 'playwright'|fixture 'page' not found",
        "dashboard",
        "The browser test plugin is not installed in the slot.",
        "Add the test dependencies to the slot image; it is built without the dev group and the plugin is one.",
    ),
    KnownBlocker(
        "no-headless-browser",
        r"Executable doesn't exist|playwright install|no headless browser",
        "dashboard",
        "The slot has no headless browser.",
        "Rebuild the slot image so its browser probe passes.",
    ),
    KnownBlocker(
        "dashboard-not-started",
        r"dashboard did not start",
        "dashboard",
        "The throwaway dashboard did not start.",
        "Read the server's first error line and repair the sample-data seed or the settings.",
    ),
    KnownBlocker(
        "dashboard-scenario-failed",
        r"FAILED e2e/dash/",
        "dashboard",
        "The dashboard scenario ran and failed.",
        "Repair the dashboard page, not the scenario.",
    ),
    KnownBlocker(
        "no-model-route",
        r"NoAvailableHarnessError|no model route",
        "model",
        "No model route is open to the factory, so an agent cannot run.",
        "Check the configured subscription logins and owned API-key route.",
    ),
)


def match(error: str) -> KnownBlocker | None:
    return next((blocker for blocker in KNOWN_BLOCKERS if re.search(blocker.pattern, error, re.IGNORECASE)), None)


def fix_for(key: str) -> str:
    return next(blocker.fix for blocker in KNOWN_BLOCKERS if blocker.key == key)


def fix_line(error: str) -> str:
    blocker = match(error)
    return blocker.fix if blocker is not None else "No known fix: the factory investigates the evidence."
