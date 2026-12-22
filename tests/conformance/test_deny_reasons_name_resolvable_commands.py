"""A gate's remediation text must name a command the CLI actually resolves.

A wrong remediation converts a correct block into an apparent dead end, and the caller's
next move is an override token. `t3 <overlay> review post-comment` shipped for months and
resolves nowhere — the review create/edit/delete seam is top-level `t3 review`.
"""

import re

import pytest

from teatree.cli import app, register_overlay_commands
from teatree.cli_reference import command_groups, command_options, command_paths
from teatree.core.gates.cron_loop_shell_gate import deny_reason, find_cron_loop_shell
from teatree.core.modelkit.review_contract import CRITIC_REMEDY
from teatree.eval.skill_command_validity import CommandOptions, citation_resolves, iter_backticked_t3_commands
from teatree.hooks.raw_review_post_detect import ISSUE_NOTE_DENY_REASON, MR_REVIEW_DENY_REASON

_T3_COMMAND = re.compile(r"`t3 ([^`]+)`")

type CommandTree = tuple[set[str], set[str], CommandOptions]


@pytest.fixture(scope="module")
def command_tree() -> CommandTree:
    register_overlay_commands(allowlist={"t3-teatree"})
    return command_paths(app), command_groups(app), command_options(app)


# `t3 <overlay> ...` is a real shape — the overlay groups own ticket/workspace/e2e verbs.
# It is wrong only for `review`, whose create/edit/delete commands are top-level.
_OVERLAY_SCOPED_REVIEW = re.compile(r"t3 <overlay> review\b")


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("MR_REVIEW_DENY_REASON", MR_REVIEW_DENY_REASON),
        ("ISSUE_NOTE_DENY_REASON", ISSUE_NOTE_DENY_REASON),
    ],
)
class TestADenyReasonPointsSomewhereReal:
    def test_it_never_scopes_a_review_command_to_an_overlay(self, name: str, reason: str) -> None:
        assert not _OVERLAY_SCOPED_REVIEW.search(reason), (
            f"{name} names `t3 <overlay> review …`, which resolves nowhere — the overlay"
            " groups expose only record/status/lock verbs. Use top-level `t3 review …`."
        )

    def test_it_names_at_least_one_command(self, name: str, reason: str) -> None:
        assert _T3_COMMAND.search(reason), f"{name} blocks without naming a `t3` command to use instead"


class TestTheMrReasonNamesTheScannablePath:
    def test_it_names_body_file(self) -> None:
        assert "--body-file" in MR_REVIEW_DENY_REASON, (
            "a body passed inline or on stdin is refused as unscannable by the"
            " publish gates, so the remediation has to name --body-file"
        )


class TestTheCriticRemedyNamesAResolvableCommand:
    def test_every_command_it_cites_resolves_through_the_live_front(self, command_tree: CommandTree) -> None:
        cited = iter_backticked_t3_commands(CRITIC_REMEDY)
        assert cited, "CRITIC_REMEDY names no `t3` command to run"
        unresolved = [raw for raw in cited if citation_resolves(raw, *command_tree) is not True]
        assert unresolved == [], f"CRITIC_REMEDY cites a command the t3 front rejects: {unresolved}"


class TestTheCronLoopShellRefusalRecommendsResolvableCommands:
    @pytest.mark.parametrize("scheduled", ["t3 loops tick --loop review", "t3 loop drain-queue run"])
    def test_every_command_it_recommends_resolves_through_the_live_front(
        self, scheduled: str, command_tree: CommandTree
    ) -> None:
        finding = find_cron_loop_shell(scheduled, worker_alive=True)
        assert finding is not None

        recommended = iter_backticked_t3_commands(deny_reason(finding).replace(f"`{finding.command}`", ""))

        assert recommended, "the refusal recommends no `t3` command"
        unresolved = [raw for raw in recommended if citation_resolves(raw, *command_tree) is not True]
        assert unresolved == [], f"the refusal recommends a command the t3 front rejects: {unresolved}"
