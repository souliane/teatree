"""A personal instance configured as a server is: the kit's switches, the instance data, the imported settings.

Values are placeholders: a product repository, a frontend and an infrastructure repository. The instance
data goes in through the management commands its loader runs, the
preset through ``loop preset use`` as the load script does; only the forge's and Slack's HTTP answers are fake.
"""

import io
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.backends.gitlab.approval_at_head import forge_head_for_url
from teatree.config import repos_row
from teatree.core import agent_runner
from teatree.core.backend_factory import reset_backend_caches
from teatree.core.colleague_actions import COLLEAGUE_ACTIONS
from teatree.core.messaging_tokens import ResolvedMessagingTokens
from teatree.core.models import ConfigSetting, Loop, Task, TaskAttempt
from teatree.core.overlay_loader import reset_overlay_cache
from teatree.core.publishing.forge_head import register_forge_head_reader
from teatree.core.tasks import execute_task
from teatree.forge_client.gitlab_client import GITLAB_API
from teatree.forge_identity.entries import PAT_ENTRY
from teatree.operators.first_admin import bootstrap_admin
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from teatree.utils.forge_http import ForgeSession
from teatree.utils.secrets import write_pass
from tests._committed_rows import scans_inside_the_case
from tests._control_store import bound_control_store
from tests._declared_repos import FACTORY_ACTIONS, RULED_ACTIONS, STANDARD_ACTIONS
from tests._moved_suite import built_in_overlay
from tests.integration.colleague_review._fake_gitlab import FakeGitlab
from tests.integration.colleague_review._fake_slack import OWNER_DM, FakeSlack

OWNER = "the-owner"
OWNER_SLACK = "U0OWNER"
BOT_SLACK = "U0FACTORYBOT"
COLLEAGUE = "a-colleague"
COLLEAGUE_SLACK = "U0COLLEAGUE"
GROUP = "example-group"
PRODUCT = f"{GROUP}/example-product"
WORKSPACE = f"{GROUP}/example-workspace"
INFRA = f"{GROUP}/example-infra"
#: Listed for review only: reviewed, commented on and approved, nothing more.
REVIEW_ONLY = f"{GROUP}/example-review-only-service"
REVIEW_CHANNEL = "C0REVIEWS"
REVIEW_BOT_APP = "A0REVIEWBOT"
BOT_TOKEN = "xoxb-not-a-real-bot-token"
USER_TOKEN = "xoxp-not-a-real-user-token"
GITLAB_TOKEN = "glpat-not-a-real-token"
FACTORY_REPO = f"{GROUP}/example-factory"

#: The kit's switches (kit/instance with kit/live's loop list); the action list is the one the mode implies.
KIT_ENVIRONMENT = {
    "FACTORY_DEPLOYMENT_MODE": "personal",
    "FACTORY_SELF_IMPROVE_OBSERVE": "off",
    "FACTORY_SELF_IMPROVE_FILE": "off",
    "FACTORY_SELF_IMPROVE_ACT": "off",
    "FACTORY_SLACK_OWNER_DM_ONLY": "on",
    "FACTORY_AUTO_TICKETS": "intake,own_mr,reviewer",
    "FACTORY_BOOTSTRAP_ADMIN": OWNER,
    "FACTORY_DISABLED_LOOPS": (
        "arch_review,backlog_sweep,db_backup,directive_loop,docs_refresh,dogfood,dream,evals,"
        "housekeeping,snapshot_warmer"
    ),
}

LOOPS_RUNNING = (
    "dispatch",
    "followup",
    "inbox",
    "issue_implementer",
    "news",
    "resource_pressure",
    "review",
    "ship",
    "tickets",
)
LOOPS_HELD = (
    "arch_review",
    "backlog_sweep",
    "db_backup",
    "directive_loop",
    "docs_refresh",
    "dogfood",
    "dream",
    "evals",
    "housekeeping",
    "snapshot_warmer",
)
PRESENT_ALLOWS = (
    "review_request_post",
    "review_request_resume_post",
    "own_mr_replies",
    "colleague_pr_review",
    "own_mr_merge",
    "post_evidence",
)


def _repository(path: str, **declared: object) -> RawAPIDict:
    return {"project_path": path, "default_branch": "main", "actions": list(STANDARD_ACTIONS), **declared}


REPOS_SETTING: RawAPIDict = {
    "instance": {"factory_repo": "example-factory", "engineering_review_channel": "reviews"},
    "review_channels": {"reviews": REVIEW_CHANNEL, "infra-reviews": "C0INFRAREVIEWS"},
    "repositories": {
        "example-product": _repository(
            PRODUCT,
            owner="engineering",
            review="reviews",
            enforces_mr_metadata=True,
            product_workflow=True,
            actions=list(RULED_ACTIONS),
            merge_train=True,
        ),
        "example-workspace": _repository(
            WORKSPACE,
            owner="engineering",
            review="reviews",
            enforces_mr_metadata=True,
            product_workflow=True,
            actions=list(RULED_ACTIONS),
            ci_test_jobs=["test:*", "build:*"],
        ),
        "example-infra": _repository(
            INFRA,
            owner="devops",
            review="infra-reviews",
            enforces_mr_metadata=False,
            actions=[action for action in STANDARD_ACTIONS if action != "merge_unattended"],
        ),
        "example-review-only-service": _repository(
            REVIEW_ONLY,
            owner="engineering",
            review="reviews",
            enforces_mr_metadata=False,
            actions=["read", "review", "comment", "approve"],
        ),
        "example-factory": _repository(
            f"{GROUP}/example-factory",
            owner="engineering",
            review="factory",
            enforces_mr_metadata=False,
            actions=list(FACTORY_ACTIONS),
        ),
    },
}

OVERLAY_ENTRY: RawAPIDict = {
    "messaging_backend": "slack",
    "slack_user_id": OWNER_SLACK,
    "slack_dm_channel_id": OWNER_DM,
    "frontend_repos": ["example-workspace"],
    "owned_repos": {"gitlab.com": [GROUP]},
    "pr_auto_reviewers": [OWNER],
    "review_handover": {
        "app_id": REVIEW_BOT_APP,
        "line": "assigned to you: (?P<repo>[\\w.-]+) !(?P<iid>\\d+)",
        "group": f"{GROUP}/",
    },
}

#: What the settings import carries that a colleague review reads: where the instance may post.
IMPORTED_SETTINGS: RawAPIDict = {
    "pin_release_branch_prefixes": ["pin/", "release/"],
    "renovate_author_logins": ["renovate_bot"],
    "send_proxy_allowlist": [
        f"https://gitlab.com/{PRODUCT}/-/*",
        f"https://gitlab.com/{WORKSPACE}/-/*",
        PRODUCT,
        WORKSPACE,
        INFRA,
        f"https://gitlab.com/{REVIEW_ONLY}/-/*",
        REVIEW_ONLY,
        REVIEW_CHANNEL,
    ],
}


def _quiet(*args: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    try:
        call_command(*args, stdout=out, stderr=err)
    except SystemExit as refused:
        msg = f"{' '.join(args[:3])} refused: {err.getvalue()}{out.getvalue()}"
        raise AssertionError(msg) from refused
    return out.getvalue()


def _action_edits(allowed: tuple[str, ...]) -> list[str]:
    held = ["*", *(action.name for action in COLLEAGUE_ACTIONS if action.name not in allowed)]
    edits = [f"{name}=hold" for name in held] + [f"{name}=allow" for name in allowed]
    return [word for edit in edits for word in ("--action", edit)]


def load_instance() -> None:
    """The init seed, the import, the instance data and the load script's loop and preset steps, in that order."""
    _quiet("seed_loops")
    for key, value in IMPORTED_SETTINGS.items():
        _quiet("config_setting", "set", key, json.dumps(value))
    _quiet("config_setting", "set", "repos", json.dumps(REPOS_SETTING))
    repos_row._STATE.cached = None
    _quiet("config_setting", "set", "overlays", json.dumps({FACTORY_OVERLAY: OVERLAY_ENTRY}))
    _quiet("loop_preset", "edit", "present", *_action_edits(PRESENT_ALLOWS))
    for loop in LOOPS_HELD:
        if Loop.objects.filter(name=loop).exists():
            _quiet("loop_state", "override", loop, "off", "--reason", "instance data: this loop is not run here")
    for loop in LOOPS_RUNNING:
        if Loop.objects.filter(name=loop).exists():
            _quiet("loop_state", "override", loop, "clear")
    _quiet("loop_preset", "use", "present", "--reason", "switch: the mode the owner has on today")
    bootstrap_admin(OWNER, slack_id=OWNER_SLACK)


@dataclass
class Server:
    gitlab: FakeGitlab
    slack: FakeSlack
    reports: list[RawAPIDict] = field(default_factory=list)

    def tick(self, loop: str) -> RawAPIDict:
        out = io.StringIO()
        call_command("loops_tick", loop=loop, json_output=True, stdout=out, stderr=io.StringIO())
        Loop.objects.filter(name=loop).update(last_run_at=None)
        report = json.loads(out.getvalue())
        self.reports.append({"loop": loop, **report})
        return report

    @staticmethod
    def use_preset(name: str) -> None:
        """The owner switches the factory to the *name* preset, as the load script and their commands do."""
        _quiet("loop_preset", "use", name, "--reason", "the owner switches")

    @staticmethod
    def pending_review(url: str) -> Task | None:
        return Task.objects.filter(ticket__issue_url=url, phase="reviewing", status=Task.Status.PENDING).first()

    def run(self, task: Task, envelope: RawAPIDict, *, meanwhile: Callable[[], None] = lambda: None) -> RawAPIDict:
        """The worker's job runs *task*; its agent session hands back *envelope*, recorded as any run's is.

        *meanwhile* is what people do on the merge request while the session reviews it.
        """
        claimed: list[str] = []

        def session(run: Task, *, phase: str, **_: object) -> object:
            claimed.append(f"{run.status}:{run.claimed_by}:{phase}")
            meanwhile()
            return record_result_envelope(run, envelope)

        # The worker's job commits its settlement, so what it defers until the commit runs before the job ends.
        with (
            patch.object(agent_runner, "get_agent_runner", return_value=session),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            outcome = execute_task.func(task.pk, task.phase)
        return {"outcome": outcome, "claimed": claimed}

    @staticmethod
    def crash(task: Task) -> None:
        """The worker's run of *task* dies: its attempt is recorded with a non-zero exit and the task fails."""
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="the reviewing session died")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)


def enter_server(case: TestCase) -> Server:
    scans_inside_the_case(case)
    case.enterContext(patch.dict(os.environ, KIT_ENVIRONMENT))
    case.enterContext(patch.dict(os.environ, {"FACTORY_PERSONAL_ACTIONS": ""}))
    gitlab = FakeGitlab(owner=OWNER, users={OWNER: 1, COLLEAGUE: 2})
    gitlab.declare(PRODUCT, WORKSPACE, INFRA, FACTORY_REPO)
    slack = FakeSlack(bot_user_id=BOT_SLACK, owner_user_id=OWNER_SLACK)
    for verb in ("get", "post", "put", "delete"):
        case.enterContext(
            patch.object(ForgeSession, verb, lambda _session, url, _verb=verb, **kw: getattr(gitlab, _verb)(url, **kw))
        )
    case.enterContext(
        patch(
            "teatree.forge_client.gitlab_client.gitlab_request",
            lambda method, path, *, client=None, token=None, body=None: gitlab._answer(
                method, f"{GITLAB_API}{path}", body, {"PRIVATE-TOKEN": token or GITLAB_TOKEN}
            ),
        )
    )
    write_pass(PAT_ENTRY, GITLAB_TOKEN)
    case.enterContext(patch("teatree.backends.slack.bot.SlackHttpClient", slack))
    case.enterContext(
        patch(
            "teatree.backends.loader.resolve_overlay_messaging_tokens",
            return_value=ResolvedMessagingTokens(bot=BOT_TOKEN, app="", user=USER_TOKEN),
        )
    )
    reset_backend_caches()
    case.addCleanup(reset_backend_caches)
    # The server starts with an empty cache: nothing one case read is remembered by the next.
    cache.clear()
    case.addCleanup(cache.clear)
    case.addCleanup(setattr, repos_row._STATE, "cached", None)
    # The server runs the shipped default overlay, not the suite's own test overlay.
    case.enterContext(built_in_overlay())
    store = bound_control_store(case)
    load_instance()
    # One database on the server: the readers that open their own connection see what the commands stored.
    for row in ConfigSetting.objects.all():
        store.set_setting(row.key, row.value, scope=row.scope)
    # The stored row is the one in force, not the row the suite pins for its other tests.
    repos_row.pin(None)
    # The roles restart after the load script, so every process reads the loaded entry from its start.
    reset_overlay_cache()
    reset_backend_caches()
    # The server reads a merge request's head through GitLab, as the backends app installs it, not the suite's fake.
    register_forge_head_reader(forge_head_for_url)
    return Server(gitlab=gitlab, slack=slack)
