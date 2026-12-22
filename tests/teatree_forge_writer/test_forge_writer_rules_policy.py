"""The writer rules as pure decisions: which repositories are ruled, which paths and kinds, which push arguments."""

import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from teatree.config.repos_row import UNRESOLVED_PUSH_DESTINATION, RemoteRepository
from teatree.forge_writer.policy import PRODUCT_WRITE_KINDS
from teatree.forge_writer.rules import caps, ci_files, push, push_arguments, rest, ruled
from teatree.secret_store.secret_registry import HOST_PREFIX
from teatree.started_tickets import ci_definition
from tests._declared_repos import RULED_ACTIONS, declare, declaring, entry

PRODUCT = "example-group/example-product"
FACTORY = "example-group/tooling/example-factory"
SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
ALLOWED_REST_KINDS = [
    "note",
    "note_edit",
    "note_delete",
    "discussion",
    "resolve",
    "draft_note",
    "publish_drafts",
    "upload",
    "mr_create",
    "mr_edit",
    "issue_create",
    "issue_edit",
    "graphql_mutation",
    "review",
]
MERGE_TRAIN_KINDS = ("approve", "unapprove", "merge")
FORBIDDEN_ROOTS = ("django", "httpx", "yaml")
# What importing a rules module drags in on the way: the package inits and their stdlib-only helpers, nothing else.
ALLOWED_TEATREE_MODULES = frozenset(
    {
        "teatree",
        "teatree.config",
        "teatree.config.branch_namespace",
        "teatree.config.database_row",
        "teatree.config.repo_entry_fields",
        "teatree.config.repos_row",
        "teatree.deploy_layout",
        "teatree.deploy_roles",
        "teatree.deployment_mode",
        "teatree.generation",
        "teatree.git_sha",
        "teatree.hooks",
        "teatree.hooks._shell_ansi_c",
        "teatree.hooks._shell_input",
        "teatree.hooks._shell_lexer",
        "teatree.hooks._shell_word",
        "teatree.hooks.push_options",
        "teatree.hooks.push_proof",
        "teatree.hooks.renovate_branch",
        "teatree.mount_identity",
        "teatree.path_helpers",
        "teatree.paths",
        "teatree.project",
        "teatree.setting_prefix",
        "teatree.ops",
        "teatree.forge_writer",
        "teatree.forge_writes",
        "teatree.forge_writes.routes",
        "teatree.utils",
        "teatree.utils.command_redaction",
        "teatree.utils.default_branches",
        "teatree.utils.default_tip",
        "teatree.utils.git_containment",
        "teatree.utils.git_containment.argv",
        "teatree.utils.git_containment.program_options",
        "teatree.utils.gitlab_project_path",
        "teatree.utils.forge",
        "teatree.utils.forge_repository",
        "teatree.utils.forge_write_routes",
        "teatree.utils.git_remote",
        "teatree.utils.pr_ref",
        "teatree.utils.url_slug",
        "teatree.visibility",
    }
)


class TestTheRuledRepositories:
    @pytest.mark.parametrize(
        "url",
        [
            "https://gitlab.com/example-group/example-product.git",
            "https://oauth2:secret@gitlab.com/example-group/example-product",
            "https://GITLAB.com/Example-Group/Example-Product/",
            "https://gitlab.com./example-group/example-product.git",
            "git@gitlab.com:example-group/example-product.git",
            "ssh://git@gitlab.com:22/example-group/example-product.git",
            "ssh://git@altssh.gitlab.com:443/example-group/example-product.git",
            "git@altssh.gitlab.com:example-group/example-product.git",
            "https://www.gitlab.com/example-group/example-product.git",
            "https://ALTSSH.GitLab.com./example-group/example-product.git",
            "https://gitlab%2ecom/example-group/example-product.git",
            "ssh://git@[gitlab.com]:22/example-group/example-product.git",
            "ssh://[altssh.gitlab.com]/example-group/example-product.git",
            "git@[gitlab.com]:example-group/example-product.git",
        ],
    )
    def test_every_spelling_of_a_remote_url_names_the_same_project(self, url: str) -> None:
        assert ruled.project_of_remote(url) == PRODUCT

    @pytest.mark.parametrize(
        "url",
        [
            "https://gitlab.com/example-group/tooling/example-factory.git",
            "https://gitlab.com.evil.example/example-group/example-product.git",
            "https://example.org/example-group/example-product.git",
            "https://notgitlab.com/example-group/example-product.git",
            "https://gitlab.com@example.org/example-group/example-product.git",
            "/srv/git/example-product.git",
            "file:///srv/git/example-product.git",
            "",
        ],
    )
    def test_a_url_that_is_not_one_of_them_names_no_ruled_project(self, url: str) -> None:
        assert ruled.ruled_project_of_remote(url) == ""

    @pytest.mark.parametrize(
        "url",
        [
            "ssh://[::1]/srv/example-product.git",
            "ssh://git@[::1]:22/example-group/x.git",
            "git@[::1]:srv/example-product.git",
            "[2001:db8::7]:srv/example-product.git",
        ],
    )
    def test_a_bracketed_address_that_is_not_a_gitlab_host_names_no_ruled_project(self, url: str) -> None:
        assert ruled.ruled_project_of_remote(url) == ""

    @pytest.mark.parametrize(
        "url",
        [
            "https://[gitlab.com/example-group/example-product.git",
            "ssh://git@[gitlab.com]x/example-group/example-product.git",
            "https://gitlab.com:port/example-group/example-product.git",
            "https://gitlab.com:80:80/example-group/example-product.git",
            "ht tp://gitlab.com/example-group/example-product.git",
            "git@[git@gitlab.com]:example-group/example-product.git",
            "[gitlab.com:22]:example-group/example-product.git",
            "[user@gitlab.com:22]:example-group/example-product.git",
            "ssh://git@[git@gitlab.com]/example-group/example-product.git",
            "ssh://[gitlab.com:22]/example-group/example-product.git",
        ],
    )
    def test_a_url_that_does_not_parse_is_treated_as_ruled(self, url: str) -> None:
        assert ruled.ruled_project_of_remote(url) == ruled.UNPARSEABLE_REMOTE


class TestTheCiFiles:
    def test_a_protected_path_is_reported_whatever_its_spelling(self) -> None:
        changed = ci_files.protected_among(PRODUCT, ["src/a.py", "./.gitlab-ci.yml", "/ci/build.yml"])

        assert changed == [".gitlab-ci.yml", "ci/build.yml"]

    @pytest.mark.parametrize(
        "path", ["devops/build.sh", "run_tests.sh", "CODEOWNERS", ".gitlab/CODEOWNERS", "docs/.gitlab-ci.yml"]
    )
    def test_the_scripts_a_pipeline_runs_and_codeowners_are_not_covered(self, path: str) -> None:
        assert ci_files.protected_among(PRODUCT, [path]) == []

    def test_a_file_only_one_repository_includes_is_not_protected_in_another(self) -> None:
        assert ci_files.protected_among(PRODUCT, ["ci/e2e.yml"]) == []


class TestTheTouchedPathsOfAListing:
    def test_both_names_of_a_rename_and_of_a_copy_are_touched_paths(self) -> None:
        listing = "M\0src/a.py\0R100\0.gitlab-ci.yml\0ci.yml\0C075\0ci/e2e.yml\0e2e-copy.yml\0A\0docs/b.md\0"

        assert ci_files.touched_paths(listing) == [
            "src/a.py",
            ".gitlab-ci.yml",
            "ci.yml",
            "ci/e2e.yml",
            "e2e-copy.yml",
            "docs/b.md",
        ]

    def test_a_listing_with_the_empty_records_log_writes_between_commits_is_read(self) -> None:
        assert ci_files.touched_paths("\0M\0src/a.py\0\0D\0src/b.py\0") == ["src/a.py", "src/b.py"]


class TestTheRestKinds:
    @pytest.fixture(autouse=True)
    def _declared_factory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        declare(monkeypatch, [entry("example-factory", FACTORY)])

    @pytest.mark.parametrize("kind", ALLOWED_REST_KINDS)
    def test_a_ruled_repository_takes_each_allowed_kind(self, kind: str) -> None:
        assert rest.refusal(PRODUCT, kind) == ""

    @pytest.mark.parametrize(
        "kind",
        [
            *MERGE_TRAIN_KINDS,
            "item_delete",
            "pipeline_cancel",
            "pipeline_create",
            "item_other",
            "other",
            "x",
        ],
    )
    def test_a_ruled_repository_refuses_every_other_kind_by_default(self, kind: str) -> None:
        assert f"is refused on {PRODUCT}" in rest.refusal(PRODUCT, kind)

    def test_every_kind_the_writers_own_route_table_admits_is_in_the_list(self) -> None:
        assert (PRODUCT_WRITE_KINDS - rest.OWNER_KINDS) | {"mr_create", "mr_edit"} <= rest.ALLOWED_KINDS

    def test_the_decision_keys_on_the_canonical_path_not_on_its_spelling(self) -> None:
        assert rest.refusal("Example-Group%2FExample-Product", "pipeline_cancel")
        assert rest.refusal("example-group/example-product.git", "pipeline_cancel")

    def test_a_repository_that_is_not_ruled_is_not_touched(self) -> None:
        assert rest.refusal("example-group/tooling/example-factory", "pipeline_cancel") == ""
        assert rest.refusal("example-group/tooling/example-factory", "note") == ""

    @pytest.mark.parametrize("kind", ["approve", "unapprove", "merge"])
    def test_an_approval_or_a_merge_is_refused_on_every_repository(self, kind: str) -> None:
        for project in (FACTORY, PRODUCT):
            assert "sent only by the forge writer's own approve and merge verbs" in rest.refusal(project, kind)


class TestThePushArguments:
    @pytest.mark.parametrize(
        ("arguments", "named"),
        [
            (["origin", "factory/1-x", "--force"], "--force is a force push"),
            (["-f", "origin", "factory/1-x"], "-f is a force push"),
            (["--force-with-lease", "origin", "factory/1-x"], "--force-with-lease is a force push"),
            (["--force-with-lease=factory/1-x:abc", "origin", "factory/1-x"], "--force-with-lease is a force push"),
            (["--force-if-includes", "origin", "factory/1-x"], "--force-if-includes is a force push"),
            (["-uf", "origin", "factory/1-x"], "-f is a force push"),
            (["origin", "+factory/1-x"], "a refspec that starts with +"),
            (["origin", "+HEAD:refs/heads/factory/1-x"], "a refspec that starts with +"),
            (["--delete", "origin", "factory/1-x"], "--delete deletes a ref"),
            (["-d", "origin", "factory/1-x"], "-d deletes a ref"),
            (["origin", ":factory/1-x"], "a refspec with an empty source"),
            (["--mirror", "origin"], "--mirror"),
            (["--all", "origin"], "--all"),
            (["--prune", "origin", "HEAD:factory/1-x"], "--prune"),
            (["--tags", "origin"], "--tags"),
            (["--follow-tags", "origin"], "--follow-tags"),
            (["origin", "tag", "v1"], "a tag"),
            (["-o", "merge_request.auto_merge", "origin", "HEAD:factory/1-x"], "-o is a push option"),
            (["--push-option=merge_request.create", "origin", "HEAD:factory/1-x"], "--push-option is a push option"),
            (["-ofoo", "origin", "HEAD:factory/1-x"], "-o is a push option"),
            (["--receive-pack=sh", "origin", "HEAD:factory/1-x"], "--receive-pack"),
            (["--no-such-option", "origin", "HEAD:factory/1-x"], "--no-such-option"),
        ],
    )
    def test_each_spelling_of_force_delete_tags_and_options_is_refused_by_name(
        self, arguments: list[str], named: str
    ) -> None:
        reason = push_arguments.refusal(arguments)

        assert named in reason

    @pytest.mark.parametrize(
        "arguments",
        [
            ["origin", "HEAD:refs/heads/factory/1-x"],
            ["-u", "origin", "factory/1-x"],
            ["--set-upstream", "--no-verify", "origin", "HEAD:factory/1-x"],
            ["--atomic", "-q", "origin", "HEAD:factory/1-x"],
            ["--no-follow-tags", "--no-recurse-submodules", "origin", "HEAD:factory/1-x"],
            ["--", "origin", "HEAD:factory/1-x"],
            [],
        ],
    )
    def test_a_plain_fast_forward_push_is_not_refused_by_its_arguments(self, arguments: list[str]) -> None:
        assert push_arguments.refusal(arguments) == ""

    def test_the_positionals_are_everything_that_could_name_the_destination(self) -> None:
        assert push_arguments.positionals(["-o", "x", "-u", "origin", "HEAD:factory/1-y"]) == [
            "x",
            "origin",
            "HEAD:factory/1-y",
        ]


class TestEachBulkFlagIsRefusedAsBulkOnItsOwn:
    @pytest.mark.parametrize("flag", ["--mirror", "--all", "--branches", "--prune", "--tags", "--follow-tags"])
    def test_the_flag_is_named_as_one_that_updates_refs_the_rules_do_not_name(self, flag: str) -> None:
        assert push_arguments.refusal([flag, "origin"]) == f"{flag} updates refs the rules do not name"


TARGET = RemoteRepository("gitlab", PRODUCT)
TIP = "a" * 40
BASE = "b" * 40
SOURCE = "c" * 40
MERGED = "d" * 40
CI_TOUCHED: dict[tuple[str, ...], tuple[int, str]] = {
    ("log",): (0, "M\0.gitlab-ci.yml\0"),
    ("diff",): (0, "M\0.gitlab-ci.yml\0"),
    ("ls-tree", TIP): (0, "100644 blob " + "1" * 40 + "\t.gitlab-ci.yml\n"),
}
CI_AT_TIP = (0, "100644 blob " + "1" * 40 + "\t.gitlab-ci.yml\n")
READABLE: dict[tuple[str, ...], tuple[int, str]] = {
    ("ls-remote",): (0, f"{TIP}\tHEAD\n"),
    ("cat-file",): (0, ""),
    ("merge-base",): (0, f"{BASE}\n"),
    ("log",): (0, "src/a.py\0"),
    ("diff",): (0, "src/a.py\0"),
    ("ls-tree",): (0, "100644 blob 0123456789abcdef0123456789abcdef01234567\tsrc/a.py\n"),
    ("rev-parse",): (0, f"{SOURCE}\n"),
    ("show",): (0, "stages: [build]\n"),
    ("remote", "get-url", "--all", "origin"): (0, "https://gitlab.com/example-group/example-product.git\n"),
}
NEW_BRANCH = (
    "To https://gitlab.com/example-group/example-product.git\n*\tHEAD:refs/heads/factory/7-x\t[new branch]\nDone\n"
)


UNRULED_LOOKUP = {("remote", "get-url", "--all", "origin"): (0, "file:///srv/git/other.git\n")}


def _fake_run(
    lookups: dict[tuple[str, ...], tuple[int, str]] | None = None, **unreadable: tuple[int, str]
) -> Callable[..., tuple[int, str]]:
    answers = {**READABLE, **(lookups or {}), **{(name,): answer for name, answer in unreadable.items()}}

    def run(*argv: str) -> tuple[int, str]:
        for length in (4, 2, 1):
            if (key := tuple(argv[:length])) in answers:
                return answers[key]
        return 1, ""

    return run


def _dry_run(_arguments: list[str]) -> tuple[int, str]:
    return 0, NEW_BRANCH


def _no_ci_path(_project: str) -> None:
    return None


class TestThePushRangeReadsFailClosed:
    def test_a_range_whose_every_read_succeeds_has_no_finding(self) -> None:
        found = push.ci_findings(_fake_run(), TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path)

        assert found == push.CiFindings()

    @pytest.mark.parametrize("failing", ["log", "diff"])
    def test_a_commit_listing_or_a_net_diff_that_cannot_be_read_is_unverified_and_no_refusal(
        self, failing: str
    ) -> None:
        found = push.ci_findings(
            _fake_run(**{failing: (128, "")}), TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path
        )

        assert "cannot be read" in found.unverified
        assert found.changed == ()

    def test_the_digest_follows_the_content_of_the_protected_files_and_files_nobody_can_read_are_unverified(
        self,
    ) -> None:
        touched = {("log",): (0, "M\0.gitlab-ci.yml\0"), ("diff",): (0, "M\0.gitlab-ci.yml\0")}

        def findings(tree: tuple[int, str]) -> push.CiFindings:
            run = _fake_run({**touched, ("ls-tree",): tree})
            return push.ci_findings(run, TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path)

        first = findings((0, "100644 blob " + "1" * 40 + "\t.gitlab-ci.yml\n"))
        again = findings((0, "100644 blob " + "1" * 40 + "\t.gitlab-ci.yml\n"))
        other = findings((0, "100644 blob " + "2" * 40 + "\t.gitlab-ci.yml\n"))
        unreadable = findings((128, ""))

        assert first.changed == (".gitlab-ci.yml",)
        assert first.digest == again.digest != other.digest
        assert unreadable.changed == ()
        assert "cannot be read" in unreadable.unverified

    @pytest.mark.parametrize(
        "unreadable",
        [{("ls-tree", MERGED): (128, "")}, {("log", "--no-merges", "--format=%H", f"{TIP}..{SOURCE}"): (128, "")}],
        ids=["the merge result", "the commits touching it"],
    )
    def test_a_protected_file_counts_when_what_the_tip_holds_cannot_be_read(
        self, unreadable: dict[tuple[str, ...], tuple[int, str]]
    ) -> None:
        held = {**CI_TOUCHED, ("merge-tree",): (0, f"{MERGED}\n"), ("ls-tree", MERGED): CI_AT_TIP}
        found = push.ci_findings(
            _fake_run({**held, **unreadable}), TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path
        )

        assert found.changed == (".gitlab-ci.yml",)

    def test_a_protected_file_the_tip_already_holds_does_not_count(self) -> None:
        held = {**CI_TOUCHED, ("merge-tree",): (0, f"{MERGED}\n"), ("ls-tree", MERGED): CI_AT_TIP}

        found = push.ci_findings(_fake_run(held), TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path)

        assert found == push.CiFindings()

    def test_a_default_branch_tip_no_fetch_brings_here_is_unverified_and_no_refusal(self) -> None:
        found = push.ci_findings(
            _fake_run(**{"cat-file": (1, "")}), TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path
        )

        assert "is not in this clone" in found.unverified

    def test_a_default_branch_with_no_common_history_is_unverified_and_no_refusal(self) -> None:
        found = push.ci_findings(
            _fake_run(**{"merge-base": (1, "")}), TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path
        )

        assert "shares no history with the default branch tip" in found.unverified

    @pytest.mark.parametrize("answer", [(128, ""), (0, "\n")])
    def test_a_source_that_does_not_resolve_to_a_commit_is_refused(self, answer: tuple[int, str]) -> None:
        reason = push.push_refusal(
            _fake_run(**{"rev-parse": answer}), _dry_run, ["origin", "HEAD:factory/7-x"], _no_ci_path
        )

        assert "HEAD does not resolve to a commit" in reason

    def test_a_resolving_source_is_not_refused(self) -> None:
        assert push.push_refusal(_fake_run(), _dry_run, ["origin", "HEAD:factory/7-x"], _no_ci_path) == ""


NO_CI_FILES = "example-group/example-no-ci-files"
NO_CI_TARGET = RemoteRepository("gitlab", NO_CI_FILES)


class TestARepositoryDeclaredWithNoProtectedCiFiles:
    def test_a_push_changing_its_ci_definition_is_allowed_and_asks_nothing(self) -> None:
        with declaring([entry("example-no-ci-files", NO_CI_FILES, product_workflow=True, actions=list(RULED_ACTIONS))]):
            found = push.ci_findings(
                _fake_run(CI_TOUCHED), NO_CI_TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path
            )

        assert found == push.CiFindings()
        assert not ci_definition.needs_an_answer(found)

    def test_a_listed_ci_file_the_push_changes_still_asks(self) -> None:
        found = push.ci_findings(_fake_run(CI_TOUCHED), TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path)

        assert found.changed == (".gitlab-ci.yml",)
        assert ci_definition.needs_an_answer(found)

    def test_declarations_that_cannot_be_read_still_leave_the_push_unverified(self) -> None:
        with declaring(
            [entry("example-no-ci-files", NO_CI_FILES, product_workflow=True, actions=list(RULED_ACTIONS))],
            readable=False,
        ):
            found = push.ci_findings(_fake_run(), NO_CI_TARGET, remote="origin", local_sha=SOURCE, ci_path=_no_ci_path)

        assert found.unverified
        assert ci_definition.needs_an_answer(found)


class TestADryRunThatReportsNothingIsRefused:
    @pytest.mark.parametrize(
        "reported",
        [
            "",
            "To https://gitlab.com/example-group/example-product.git\nDone\n",
            "*\tHEAD:refs/heads/factory/7-x\t[new branch]\nDone\n",
        ],
        ids=["nothing", "a url and no update", "an update and no url"],
    )
    def test_a_ruled_push_whose_dry_run_names_no_url_or_no_update_cannot_be_vetted(self, reported: str) -> None:
        reason = push.push_refusal(
            _fake_run(), lambda _arguments: (0, reported), ["origin", "HEAD:factory/7-x"], _no_ci_path
        )

        assert "reported no URL or no update" in reason

    @pytest.mark.parametrize("flags", ["-qu", "-uq", "-qn", "-vq", "-q", "-quq"])
    def test_a_quiet_flag_is_removed_from_a_group_of_short_options_too(self, flags: str) -> None:
        sent = push_arguments.dry_run_arguments([flags, "origin", "HEAD:factory/7-x"])

        assert not [word for word in sent if word.startswith("-") and not word.startswith("--") and "q" in word]
        assert sent[-4:] == ["origin", "HEAD:factory/7-x", "--dry-run", "--porcelain"]

    def test_the_value_of_a_push_option_group_is_not_read_as_flags(self) -> None:
        assert "-oquiet" in push_arguments.dry_run_arguments(["-oquiet", "origin", "HEAD:x"])


class TestTheReportedDestinationOfACarriedBranch:
    @pytest.mark.parametrize(
        ("url", "refused_as"),
        [
            ("https://example.test/team/elsewhere.git", UNRESOLVED_PUSH_DESTINATION),
            ("https://gitlab.com/team/elsewhere.git", "git's dry run named a different repository"),
        ],
    )
    def test_the_effective_destination_must_match_before_the_proof_is_claimed(
        self, url: str, refused_as: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declare(monkeypatch, [entry("elsewhere", "team/elsewhere")])
        ref = "refs/heads/topic"
        claimed: list[tuple[str, str, str]] = []
        bound: list[str] = []

        def claim(address: str, ref: str, sha: str) -> bool:
            claimed.append((address, ref, sha))
            return True

        def reported(_arguments: Sequence[str]) -> tuple[int, str]:
            return 0, f"To {url}\n \tHEAD:{ref}\tfast-forward\nDone\n"

        reason = push.push_refusal(
            _fake_run(),
            reported,
            ["origin", f"HEAD:{ref}"],
            _no_ci_path,
            notes=push.Notes(carried=claim, bind=bound.extend),
        )

        assert refused_as in reason
        assert not claimed
        assert not bound


class FlakyDryRun:
    """git's dry run, answering each ask with the next answer and the last one for every ask after."""

    def __init__(self, *answers: tuple[int, str]) -> None:
        self.answers = answers
        self.asked = 0

    def __call__(self, _arguments: list[str]) -> tuple[int, str]:
        self.asked += 1
        return self.answers[min(self.asked, len(self.answers)) - 1]


class TestAFailingDryRunIsRetriedAndEveryFailureRecorded:
    ARGUMENTS = ("origin", "HEAD:factory/7-x")

    def test_a_dry_run_that_fails_once_and_then_answers_is_not_refused_and_the_failure_is_recorded_once(self) -> None:
        dry_run, recorded = FlakyDryRun((124, ""), (0, NEW_BRANCH)), []

        reason = push.push_refusal(
            _fake_run(), dry_run, list(self.ARGUMENTS), _no_ci_path, notes=push.Notes(recorded.append)
        )

        assert reason == ""
        assert dry_run.asked == 2
        [line] = recorded
        assert "exit 124" in line
        assert f"try 1 of {push.DRY_RUN_ATTEMPTS}" in line
        assert "trying again" in line

    def test_a_dry_run_that_fails_every_time_is_refused_after_the_bounded_tries_with_every_failure_recorded(
        self,
    ) -> None:
        dry_run, recorded = FlakyDryRun((128, "")), []

        reason = push.push_refusal(
            _fake_run(), dry_run, list(self.ARGUMENTS), _no_ci_path, notes=push.Notes(recorded.append)
        )

        assert "git's own dry run of this push failed" in reason
        assert f"after {push.DRY_RUN_ATTEMPTS} tries" in reason
        assert dry_run.asked == push.DRY_RUN_ATTEMPTS
        assert len(recorded) == push.DRY_RUN_ATTEMPTS
        assert [("trying again" in line) for line in recorded] == [True] * (push.DRY_RUN_ATTEMPTS - 1) + [False]

    def test_the_destination_lookup_of_a_repository_the_rules_do_not_name_retries_a_failing_dry_run_too(self) -> None:
        elsewhere = NEW_BRANCH.replace(
            "https://gitlab.com/example-group/example-product.git", "file:///srv/git/other.git"
        )
        dry_run = FlakyDryRun((128, ""), (0, elsewhere))

        assert push.push_refusal(_fake_run(UNRULED_LOOKUP), dry_run, list(self.ARGUMENTS), _no_ci_path) == ""
        assert dry_run.asked == 2

    def test_a_dry_run_that_reports_a_rejected_update_is_an_answer_and_is_not_asked_again(self) -> None:
        rejected = NEW_BRANCH.replace("*\tHEAD", "!\tHEAD")
        dry_run, recorded = FlakyDryRun((1, rejected)), []

        push.push_refusal(_fake_run(), dry_run, list(self.ARGUMENTS), _no_ci_path, notes=push.Notes(recorded.append))

        assert (dry_run.asked, recorded) == (1, [])


class TestTheDestinationIsTheUrlGitWillPushTo:
    ARGUMENTS = ("origin", "HEAD:factory/7-x")

    def test_a_push_url_that_git_reports_as_ruled_is_refused_though_the_lookups_did_not_name_it(self) -> None:
        reason = push.push_refusal(_fake_run(UNRULED_LOOKUP), _dry_run, list(self.ARGUMENTS), _no_ci_path)

        assert reason.startswith(f"{PRODUCT}: ")
        assert "push URL" in reason

    def test_a_push_url_that_git_reports_as_not_ruled_is_not_refused(self) -> None:
        def elsewhere(_arguments: list[str]) -> tuple[int, str]:
            return 0, NEW_BRANCH.replace(
                "https://gitlab.com/example-group/example-product.git", "file:///srv/git/other.git"
            )

        assert push.push_refusal(_fake_run(UNRULED_LOOKUP), elsewhere, list(self.ARGUMENTS), _no_ci_path) == ""

    @pytest.mark.parametrize(
        ("update", "arguments"),
        [
            ("+\tHEAD:refs/heads/main\tabc...def (forced update)", ["--force", "origin", "HEAD:main"]),
            ("-\t:refs/heads/develop\t[deleted]", ["origin", ":develop"]),
        ],
    )
    def test_a_default_branch_forced_or_deleted_where_the_rules_do_not_reach_is_refused(
        self, update: str, arguments: list[str]
    ) -> None:
        def unruled(_arguments: list[str]) -> tuple[int, str]:
            return 0, f"To file:///srv/git/other.git\n{update}\nDone\n"

        reason = push.push_refusal(_fake_run(UNRULED_LOOKUP), unruled, arguments, _no_ci_path)

        assert "is a default branch" in reason

    def test_a_work_branch_forced_where_the_rules_do_not_reach_is_not_refused(self) -> None:
        def unruled(_arguments: list[str]) -> tuple[int, str]:
            return 0, "To file:///srv/git/other.git\n+\tHEAD:refs/heads/topic\tabc...def (forced update)\nDone\n"

        assert (
            push.push_refusal(_fake_run(UNRULED_LOOKUP), unruled, ["--force", "origin", "HEAD:topic"], _no_ci_path)
            == ""
        )

    @pytest.mark.parametrize("answer", [(128, ""), (0, ""), (1, "To file:///srv/git/other.git\nDone\n")])
    def test_a_destination_the_dry_run_cannot_establish_is_refused(self, answer: tuple[int, str]) -> None:
        reason = push.push_refusal(
            _fake_run(UNRULED_LOOKUP), lambda _arguments: answer, list(self.ARGUMENTS), _no_ci_path
        )

        assert reason.startswith("the push destination cannot be established")


RULED_SPELLINGS = [
    "https://gitlab.com/example-group/example-product.git",
    "https://GITLAB.COM./example-group/example-product",
    "https://user:pa:ss@gitlab.com/example-group/example-product.git",
    "https://a@b@gitlab.com/example-group/example-product.git",
    "ssh://git@altssh.gitlab.com:443/example-group/example-product.git",
    "ssh://git@[gitlab.com]:22/example-group/example-product.git",
    "git@[gitlab.com]:example-group/example-product.git",
    "a@b@gitlab.com:example-group/example-product.git",
    "git@ALTSSH.gitlab.com.:example-group/example-product.git",
]
UNCERTAIN_SPELLINGS = [
    "https://[gitlab.com/example-group/example-product.git",
    "git@[a@gitlab.com:22]:example-group/example-product.git",
    "https://gitlab.com:port/example-group/example-product.git",
    "https://gitlab.com.lookalike.example/example-group/example-product.git",
    "https://gitlab.com@example.org/example-group/example-client",
    "gitlab.com:80:example-group/example-translations.git",
    "https://gitlab.com\\example-group\\example-product.git",
]
UNRULED_SPELLINGS = [
    "/srv/git/other.git",
    "https://gitlab.com/example-group/tooling/example-factory.git",
    "git@gitlab.com:example-group/tooling/example-factory.git",
]


def _decision_for(url: str, *, where: str) -> str:
    harmless = "file:///srv/git/other.git"
    lookups = {("remote", "get-url", "--all", "origin"): (0, f"{url if where == 'lookup' else harmless}\n")}

    def reported(_arguments: list[str]) -> tuple[int, str]:
        shown = url if where == "porcelain" else harmless
        return 0, f"To {shown}\n*\tHEAD:refs/heads/factory/7-x\t[new branch]\nDone\n"

    return push.push_refusal(_fake_run(lookups), reported, ["--force", "origin", "HEAD:factory/7-x"], _no_ci_path)


@pytest.mark.parametrize("where", ["lookup", "porcelain"])
class TestTheDestinationIsDecidedFromTheUrlGitReportsAndTheParserOnlyFailsClosed:
    @pytest.fixture(autouse=True)
    def _declared_targets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        declare(monkeypatch, [entry("unruled", "team/other"), entry("factory", FACTORY)])

    @pytest.mark.parametrize("url", RULED_SPELLINGS)
    def test_every_spelling_of_a_ruled_url_is_refused_by_the_ruled_rules(self, url: str, where: str) -> None:
        assert _decision_for(url, where=where) != push.UNPARSEABLE_REFUSAL
        assert _decision_for(url, where=where).startswith(f"{PRODUCT}: ")

    @pytest.mark.parametrize("url", UNCERTAIN_SPELLINGS)
    def test_a_url_the_parser_cannot_read_or_reads_differently_from_its_text_is_refused(
        self, url: str, where: str
    ) -> None:
        assert _decision_for(url, where=where) == push.UNPARSEABLE_REFUSAL

    @pytest.mark.parametrize("url", UNRULED_SPELLINGS)
    def test_a_url_that_names_no_ruled_repository_is_not_refused(self, url: str, where: str) -> None:
        assert _decision_for(url, where=where) == ""


ENCODED_RULED = [
    "https://gitlab%2Ecom./example-group/example-product",
    "ssh://git@[gitlab%2ecom]/example-group/example-product.git",
    "ssh://git@[%67itlab.com]:22/example-group/example-product.git",
    "git@gitlab%2ecom:example-group/example-product.git",
    "git@[gitlab%2ecom]:example-group/example-product.git",
]
ENCODED_UNREADABLE = [
    "https://gitlab.com%40example.org/example-group/example-product.git",
    "https://gitlab.com%3a22/example-group/example-product.git",
    "https://gitlab.com%2540x/example-group/example-product.git",
    "https://gitlab.com%20/example-group/example-product.git",
    "ssh://git@[gitlab.com%3a22]/example-group/example-product.git",
    "ssh://git@[git%40gitlab.com]/example-group/example-product.git",
    "git@[git%40gitlab.com]:example-group/example-product.git",
    "git@[gitlab.com%3a22]:example-group/example-product.git",
    "git@gitlab.com%40x:example-group/example-product.git",
    "git@gitlab.com%3a22:example-group/example-product.git",
]


class TestTheHostIsDecodedBeforeItIsJudged:
    @pytest.mark.parametrize("url", ENCODED_RULED)
    def test_an_encoded_spelling_of_a_gitlab_host_names_the_project(self, url: str) -> None:
        assert ruled.ruled_project_of_remote(url) == PRODUCT

    @pytest.mark.parametrize("url", ENCODED_UNREADABLE)
    def test_a_host_that_still_holds_a_user_separator_a_percent_a_blank_or_a_colon_after_decoding_is_unparseable(
        self, url: str
    ) -> None:
        assert ruled.ruled_project_of_remote(url) == ruled.UNPARSEABLE_REMOTE

    @pytest.mark.parametrize("url", ["https://[%3a%3a1]/example-group/example-product", "ssh://[%3a%3a1]:22/x/y.git"])
    def test_an_encoded_ipv6_literal_is_a_host_that_is_not_gitlab(self, url: str) -> None:
        assert ruled.ruled_project_of_remote(url) == ""


class TestTheDryRunThatReadsTheDestinationCannotBeSwitchedOffByALaterArgument:
    @staticmethod
    def _recording() -> tuple[list[list[str]], Callable[[list[str]], tuple[int, str]]]:
        calls: list[list[str]] = []

        def dry_run(arguments: list[str]) -> tuple[int, str]:
            calls.append(list(arguments))
            return 0, NEW_BRANCH.replace(
                "https://gitlab.com/example-group/example-product.git", "file:///srv/git/other.git"
            )

        return calls, dry_run

    @pytest.mark.parametrize("lookup", [UNRULED_LOOKUP, None])
    @pytest.mark.parametrize(
        ("arguments", "sent"),
        [
            (
                ["origin", "HEAD:factory/7-x"],
                ["--dry-run", "--porcelain", "origin", "HEAD:factory/7-x", "--dry-run", "--porcelain"],
            ),
            (
                ["-u", "origin", "--", "HEAD:x"],
                ["--dry-run", "--porcelain", "-u", "origin", "--dry-run", "--porcelain", "--", "HEAD:x"],
            ),
        ],
    )
    def test_the_arguments_sent_start_with_the_flags_and_repeat_them_before_any_double_dash(
        self, lookup: dict[tuple[str, ...], tuple[int, str]] | None, arguments: list[str], sent: list[str]
    ) -> None:
        calls, dry_run = self._recording()

        push.push_refusal(_fake_run(lookup), dry_run, arguments, _no_ci_path)

        assert calls == [sent]

    @pytest.mark.parametrize("lookup", [UNRULED_LOOKUP, None])
    @pytest.mark.parametrize(
        "flag",
        [
            "--no-dry-run",
            "--no-dry",
            "--no-n",
            "--no-porcelain",
            "--no-por",
            "--dry-run=false",
            "--dry-run=",
            "--porcelain=0",
            "--receive-pack=prog",
            "--exec=prog",
            "--rece=prog",
            "--frob",
        ],
    )
    def test_an_argument_that_could_switch_the_dry_run_off_or_run_a_program_is_refused_before_any_dry_run(
        self, lookup: dict[tuple[str, ...], tuple[int, str]] | None, flag: str
    ) -> None:
        calls, dry_run = self._recording()

        reason = push.push_refusal(_fake_run(lookup), dry_run, ["origin", "HEAD:factory/7-x", flag], _no_ci_path)

        assert flag.partition("=")[0] in reason
        assert calls == []

    @pytest.mark.parametrize("lookup", [UNRULED_LOOKUP, None])
    @pytest.mark.parametrize("flag", ["-o", "-uo", "--push-option", "--repo", "--receive-pack", "--exec"])
    def test_an_option_that_takes_a_separate_value_last_in_the_arguments_is_refused_before_any_dry_run(
        self, lookup: dict[tuple[str, ...], tuple[int, str]] | None, flag: str
    ) -> None:
        calls, dry_run = self._recording()

        reason = push.push_refusal(_fake_run(lookup), dry_run, ["origin", "HEAD:x", flag], _no_ci_path)

        assert reason != ""
        assert calls == []

    @pytest.mark.parametrize(
        "flag",
        [
            "--force",
            "-f",
            "--delete",
            "--mirror",
            "--tags",
            "-u",
            "-ofoo",
            "--push-option=x",
            "--force-with-lease=a:b",
            "--repo=file:///srv/git/other.git",
        ],
    )
    def test_a_flag_the_rules_know_is_left_to_the_destination_on_an_unruled_remote(self, flag: str) -> None:
        calls, dry_run = self._recording()

        reason = push.push_refusal(
            _fake_run(UNRULED_LOOKUP), dry_run, [flag, "origin", "HEAD:factory/7-x"], _no_ci_path
        )

        assert reason == ""
        assert calls != []


class TestAnUnparseableRemoteUrl:
    def test_a_destination_the_lookups_return_unparseable_is_refused_with_a_clear_message(self) -> None:
        lookup = {("remote", "get-url", "--all", "origin"): (0, "https://[gitlab.com/example-group/x.git\n")}

        reason = push.push_refusal(_fake_run(lookup), _dry_run, ["origin", "HEAD:factory/7-x"], _no_ci_path)

        assert reason == push.UNPARSEABLE_REFUSAL

    def test_a_push_url_git_reports_that_does_not_parse_is_refused_the_same_way(self) -> None:
        def reported(_arguments: list[str]) -> tuple[int, str]:
            return 0, "To https://[gitlab.com/x.git\n*\tHEAD:refs/heads/factory/7-x\t[new branch]\nDone\n"

        reason = push.push_refusal(_fake_run(UNRULED_LOOKUP), reported, ["origin", "HEAD:factory/7-x"], _no_ci_path)

        assert reason == push.UNPARSEABLE_REFUSAL


class TestThePorcelainOfAnUpdate:
    def test_a_new_branch_under_factory_is_accepted_and_names_its_source(self) -> None:
        text = NEW_BRANCH

        updates = push_arguments.parse_porcelain(text)

        assert [(u.flag, u.source, u.destination) for u in updates.updates] == [("*", "HEAD", "refs/heads/factory/7-x")]
        assert updates.url == "https://gitlab.com/example-group/example-product.git"
        assert push_arguments.update_refusal(updates.updates[0]) == ""

    @pytest.mark.parametrize(
        ("line", "named"),
        [
            ("+\tHEAD:refs/heads/factory/7-x\tabc...def (forced update)", "forced"),
            ("-\t:refs/heads/factory/7-x\t[deleted]", "deleted"),
            ("*\tHEAD:refs/heads/master\t[new branch]", "refs/heads/master"),
            ("*\tHEAD:refs/heads/factory/\t[new branch]", "refs/heads/factory/"),
            ("*\tv1:refs/tags/v1\t[new tag]", "refs/tags/v1"),
            (" \tHEAD:refs/heads/master-v1\tabc..def", "refs/heads/master-v1"),
        ],
    )
    def test_a_forced_deleted_or_off_prefix_update_is_refused(self, line: str, named: str) -> None:
        update = push_arguments.parse_porcelain(f"To x\n{line}\nDone\n").updates[0]

        assert named in push_arguments.update_refusal(update)


class TestAFixLandsOnRenovatesOwnBranch:
    def test_a_fast_forward_of_an_existing_renovate_branch_is_accepted(self) -> None:
        line = " \tHEAD:refs/heads/renovate/websocket-driver\tabc..def"
        update = push_arguments.parse_porcelain(f"To x\n{line}\nDone\n").updates[0]

        assert push_arguments.update_refusal(update) == ""

    @pytest.mark.parametrize(
        ("line", "named"),
        [
            ("*\tHEAD:refs/heads/renovate/new-branch\t[new branch]", "a new branch in Renovate's namespace"),
            ("+\tHEAD:refs/heads/renovate/websocket-driver\tabc...def (forced update)", "forced"),
            ("-\t:refs/heads/renovate/websocket-driver\t[deleted]", "deleted"),
            (" \tHEAD:refs/heads/renovate/\tabc..def", "refs/heads/renovate/ is not"),
        ],
    )
    def test_a_new_forced_deleted_or_bare_renovate_update_is_refused(self, line: str, named: str) -> None:
        update = push_arguments.parse_porcelain(f"To x\n{line}\nDone\n").updates[0]

        assert named in push_arguments.update_refusal(update)


class TestWhereUnfinishedWorkIsKept:
    def test_a_rescue_branch_under_factory_is_accepted(self) -> None:
        assert push_arguments.ref_refusal("refs/heads/factory/rescue/12-example-topic") == ""

    @pytest.mark.parametrize(
        "destination",
        ["refs/heads/12-example-topic", "refs/heads/rescue/12-example-topic"],
    )
    def test_a_refused_branch_is_told_which_names_are_accepted(self, destination: str) -> None:
        reason = push_arguments.ref_refusal(destination)

        assert reason.startswith(f"{destination} is not refs/heads/factory/<name>")
        assert "refs/heads/factory/rescue/<name>" in reason


class TestTheCapCeiling:
    @pytest.mark.parametrize(("per_item", "per_day"), [(21, 300), (20, 301), (1000, 1)])
    def test_a_value_above_the_ceiling_is_named(self, per_item: int, per_day: int) -> None:
        assert "above" in caps.refusal(per_item, per_day)

    @pytest.mark.parametrize(("per_item", "per_day"), [(20, 300), (1, 1), (19, 299)])
    def test_the_ceiling_itself_and_lower_values_stay_allowed(self, per_item: int, per_day: int) -> None:
        assert caps.refusal(per_item, per_day) == ""


def test_the_rules_import_without_site_packages_and_pull_in_no_framework_or_secret_reader() -> None:
    probe = (
        "import json, sys\n"
        "import teatree.forge_writer.rules.ci_files, teatree.forge_writer.rules.caps\n"
        "import teatree.forge_writer.rules.push, teatree.forge_writer.rules.push_arguments\n"
        "import teatree.forge_writer.rules.git_options\n"
        "import teatree.forge_writer.rules.rest, teatree.forge_writer.rules.ruled\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    done = subprocess.run(
        [sys.executable, "-P", "-S", "-c", probe],
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(SOURCE_ROOT)},
        capture_output=True,
        text=True,
        check=True,
    )

    loaded = json.loads(done.stdout)
    assert not [name for name in loaded if name.split(".")[0] in FORBIDDEN_ROOTS]
    assert not [
        name
        for name in loaded
        if name.partition(".")[0] == "teatree"
        and name not in ALLOWED_TEATREE_MODULES
        and not name.startswith("teatree.forge_writer.rules")
    ]


def test_the_rules_name_no_token_store_entry() -> None:
    sources = "".join(path.read_text() for path in (SOURCE_ROOT / "teatree/forge_writer/rules").glob("*.py"))

    assert not any(word in sources for word in ("gitlab/pat", HOST_PREFIX, "PRIVATE-TOKEN", "_PUSH_TOKEN", "pass show"))
