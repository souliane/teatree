import ast
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.deployment_mode import MODE_SETTING
from teatree.forge_writes.policy import (
    colleague_refusal,
    escape_text_fields,
    label_refusal,
    presence_exemption,
    unrouted_refusal,
)
from teatree.forge_writes.request import classify
from teatree.seam_default.overlay_settings import FORGE_WRITE_LABEL_ALLOWLIST
from teatree.visibility import SMOKE_LABEL
from tests._project_audience_kit import OWNER, PROJECT, members_endpoint, project_endpoint, project_seen_by

ALLOWLIST = ("factory::*", "typo", "Stage::ready", "unsorted")
FACTORY_SLUGS = frozenset({"group/factory"})
ISSUE_EDIT = classify("PUT", "projects/group%2Ffactory/issues/5")
MR_CREATE = classify("POST", "projects/42/merge_requests")
ISSUE_CREATE = classify("POST", "projects/42/issues")
ACCESS_REQUEST_CREATE = classify("POST", "projects/example-group%2Faccess-requests/issues")
SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
REPO = "repos/example-owner/example-repo"
RESOLVE = "mutation($t: ID!) { resolveReviewThread(input: {threadId: $t}) { thread { id } } }"


def test_escape_text_fields_escapes_body_note_and_description_only() -> None:
    payload = {"body": "/close", "note": "/label ~x", "description": "/confidential", "title": "/close", "sha": "/x"}

    assert escape_text_fields(payload) == {
        "body": "\\/close",
        "note": "\\/label ~x",
        "description": "\\/confidential",
        "title": "/close",
        "sha": "/x",
    }


@pytest.mark.parametrize("payload", [None, [{"body": "/close"}], "/close", 5])
def test_escape_text_fields_leaves_a_payload_that_is_not_a_mapping_alone(payload: object) -> None:
    assert escape_text_fields(payload) == payload


def test_escape_text_fields_leaves_a_non_string_text_field_alone() -> None:
    assert escape_text_fields({"body": None, "note": 3}) == {"body": None, "note": 3}


@pytest.mark.parametrize(
    ("request_", "payload"),
    [
        (ISSUE_CREATE, {"title": "t", "labels": "unsorted,typo"}),
        (ISSUE_CREATE, {"labels": ["unsorted"]}),
        (MR_CREATE, {"labels": "Stage::ready"}),
        (ISSUE_EDIT, {"add_labels": "factory::box-1"}),
        (ISSUE_EDIT, {"remove_labels": "FACTORY::box-1"}),
        (ISSUE_EDIT, {"description": "no label at all"}),
    ],
)
def test_label_refusal_lets_an_allowlisted_label_through(request_, payload: dict[str, object]) -> None:
    assert label_refusal(request_, payload, ALLOWLIST) == ""


@pytest.mark.parametrize(
    ("request_", "payload", "named"),
    [
        (ISSUE_CREATE, {"labels": "unsorted,bug"}, "bug"),
        (ISSUE_CREATE, {"labels": ["security"]}, "security"),
        (ISSUE_EDIT, {"add_labels": "confidential"}, "confidential"),
        (ISSUE_EDIT, {"remove_labels": "customer-request"}, "customer-request"),
    ],
)
def test_label_refusal_names_a_label_outside_the_allowlist(request_, payload: dict[str, object], named: str) -> None:
    assert named in label_refusal(request_, payload, ALLOWLIST)


@pytest.mark.parametrize(
    ("request_", "payload", "named"),
    [
        (ACCESS_REQUEST_CREATE, {"labels": "Stage::new"}, "Stage::new"),
        (ISSUE_EDIT, {"add_labels": "Stage:: started"}, "Stage:: started"),
        (ISSUE_EDIT, {"remove_labels": "New key"}, "New key"),
    ],
)
def test_the_shipped_allowlist_refuses_a_near_miss_of_an_access_request_label(
    request_, payload: dict[str, object], named: str
) -> None:
    assert named in label_refusal(request_, payload, FORGE_WRITE_LABEL_ALLOWLIST)


@pytest.mark.parametrize(
    ("forge", "method", "endpoint", "payload", "refused"),
    [
        ("gitlab", "POST", "projects/42/something/new", {}, ""),
        ("gitlab", "GRAPHQL", "graphql", {"query": "mutation { anything }"}, ""),
        ("github", "POST", f"{REPO}/issues/8/comments", {"body": "b"}, ""),
        ("github", "POST", f"{REPO}/pulls/7/reviews", {"event": "COMMENT", "body": "b"}, ""),
        ("github", "GRAPHQL", "graphql", {"query": RESOLVE}, ""),
        ("github", "POST", f"{REPO}/hooks", {}, "no repository hook is created"),
        ("github", "PATCH", f"{REPO}/hooks/3", {}, "not in the github write route table"),
        ("github", "DELETE", f"{REPO}/hooks/3", {}, "not in the github write route table"),
        ("github", "PUT", f"{REPO}/contents/README.md", {}, "not in the github write route table"),
        ("github", "PUT", f"{REPO}/pulls/7/merge", {"sha": "a1"}, "owner verb"),
        ("github", "POST", f"{REPO}/pulls/7/reviews", {"event": "APPROVE"}, "owner verb"),
        (
            "github",
            "GRAPHQL",
            "graphql",
            {"query": "mutation { mergePullRequest(input: {}) { id } }"},
            "mergePullRequest",
        ),
    ],
)
def test_a_write_off_the_forge_s_route_table_is_refused_on_every_forge_but_gitlab(
    forge: str, method: str, endpoint: str, payload: dict[str, object], refused: str
) -> None:
    refusal = unrouted_refusal(classify(method, endpoint, forge=forge), payload)

    assert (refused in refusal) if refused else refusal == ""


_RECEIVER = "https://hooks.example.invalid/hooks/github/"
_HOOK = {
    "name": "web",
    "events": ["pull_request"],
    "config": {"url": _RECEIVER, "content_type": "json", "secret": "s", "insecure_ssl": "0"},
}


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        ({}, ""),
        (
            {"config": {**_HOOK["config"], "url": "https://elsewhere.example.invalid/hooks/github/"}},
            "delivers elsewhere",
        ),
        ({"config": {**_HOOK["config"], "content_type": "form"}}, "content type is not json"),
        ({"config": {**_HOOK["config"], "secret": ""}}, "carries no secret"),
        ({"config": {**_HOOK["config"], "insecure_ssl": "1"}}, "does not verify TLS"),
        ({"events": ["*"]}, "events the receiver does not take"),
        ({"events": []}, "events the receiver does not take"),
    ],
    ids=["the-receiver", "elsewhere", "form", "unsigned", "unverified", "every-event", "no-event"],
)
def test_a_github_repository_hook_delivers_the_taken_events_signed_and_verified_to_the_receiver_alone(
    change: dict[str, object], refused: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FACTORY_WEBHOOK_PUBLIC_URL", "https://hooks.example.invalid")

    refusal = unrouted_refusal(classify("POST", f"{REPO}/hooks", forge="github"), {**_HOOK, **change})

    assert (refused in refusal) if refused else refusal == ""


GRAPHQL = classify("GRAPHQL", "graphql", forge="github")
MERGE_FIELD = "mergePullRequest(input: {}) { clientMutationId }"


@pytest.mark.parametrize(
    ("document", "refused"),
    [
        (RESOLVE, ""),
        (f"mutation {{ resolveReviewThread(input: {{}}) {{ thread {{ id }} }} {MERGE_FIELD} }}", "one root field"),
        (f"{RESOLVE} mutation Other {{ {MERGE_FIELD} }}", "one operation"),
        (f"mutation {{ resolveReviewThread: {MERGE_FIELD} }}", "alias"),
        (f"{RESOLVE} fragment F on Thread {{ id }}", "fragment"),
        (f"# resolveReviewThread\nmutation {{ {MERGE_FIELD} }}", "mergePullRequest is not a routed mutation"),
        ('query { search(query: "mutation { resolveReviewThread }") { issueCount } }', "one operation"),
        ("mutation { resolveReviewThread(input: {threadId: ~}) { id } }", "does not know"),
        ("mutation { resolveReviewThread(input: {}) { id }", "unbalanced"),
        ("", "one operation"),
    ],
)
def test_a_github_graphql_write_passes_only_as_one_allowlisted_mutation(document: str, refused: str) -> None:
    refusal = unrouted_refusal(GRAPHQL, {"query": document})

    assert (refused in refusal and "withheld" in refusal) if refused else refusal == ""


@pytest.mark.parametrize(
    ("forge", "method", "endpoint", "payload", "refused"),
    [
        ("gitlab", "POST", "projects/42/issues", {"labels": "factory::a,unsorted"}, ""),
        ("gitlab", "POST", "projects/42/issues", {"labels": ["factory::a", {"name": "typo"}]}, ""),
        ("gitlab", "PUT", "projects/42/issues/5", {"add_labels": {"name": "bug"}}, "outside the allowlist: bug"),
        ("gitlab", "POST", "projects/42/issues", {"labels": [3]}, "names no label"),
        ("gitlab", "POST", "projects/42/issues", {"labels": ["factory::a,bug"]}, "holds a comma"),
        ("gitlab", "PUT", "projects/42/issues/5", {"add_labels": "factory::a,typo"}, ""),
        ("gitlab", "PUT", "projects/42/issues/5", {"remove_labels": 7}, "cannot be checked"),
        ("github", "POST", f"{REPO}/issues/8/labels", ["factory::a", {"name": "typo"}], ""),
        ("github", "POST", f"{REPO}/issues/8/labels", {"labels": [{"name": "bug"}]}, "outside the allowlist: bug"),
        ("github", "POST", f"{REPO}/issues/8/labels", [{"title": "factory::a"}], "names no label"),
        ("github", "POST", f"{REPO}/issues/8/labels", {"labels": [None]}, "names no label"),
        ("github", "POST", f"{REPO}/issues/8/labels", [{"name": "factory::a,typo"}], "holds a comma"),
        ("github", "POST", f"{REPO}/issues/8/labels", ["factory::a,typo"], "holds a comma"),
        ("github", "DELETE", f"{REPO}/issues/8/labels/factory%3A%3Aa%2Ctypo", {}, "holds a comma"),
        ("github", "DELETE", f"{REPO}/issues/8/labels/factory%3A%3Aa", {}, ""),
        ("github", "DELETE", f"{REPO}/issues/8/labels/factory%3A%3Aa", {"labels": ["x"]}, "carries no body"),
    ],
)
def test_every_label_entry_is_read_or_the_write_is_refused_on_both_forges(
    forge: str, method: str, endpoint: str, payload: object, refused: str
) -> None:
    refusal = label_refusal(classify(method, endpoint, forge=forge), payload, ALLOWLIST)

    assert (refused in refusal) if refused else refusal == ""


def test_label_refusal_reads_the_label_a_github_removal_names_in_its_path() -> None:
    removal = classify("DELETE", f"{REPO}/issues/8/labels/customer-request", forge="github")

    assert "customer-request" in label_refusal(removal, None, ALLOWLIST)


def test_a_github_label_addition_adds_and_is_not_a_replacement() -> None:
    addition = classify("POST", f"{REPO}/issues/8/labels", forge="github")

    assert label_refusal(addition, {"labels": ["factory::box-1"]}, ALLOWLIST) == ""


def test_a_factory_label_is_written_in_a_personal_instance_only_where_its_person_alone_sees_it() -> None:
    gitlab = classify("POST", f"{project_endpoint()}/issues")
    github = classify("POST", f"repos/{PROJECT}/issues", forge="github")
    labels, allowed = {"labels": SMOKE_LABEL}, (SMOKE_LABEL,)

    with patch.dict(os.environ, {MODE_SETTING: "personal"}), project_seen_by(OWNER) as wire:
        written = label_refusal(gitlab, labels, allowed, api_url="https://gitlab.example/api/v4")
        elsewhere = label_refusal(gitlab, labels, allowed, api_url="https://elsewhere.example/api/v4")
        other_forge = label_refusal(github, labels, allowed, api_url="https://api.github.com")
        unnamed = label_refusal(gitlab, labels, allowed)

    assert (written, wire.paths) == ("", ["user", project_endpoint(), members_endpoint()])
    assert all(SMOKE_LABEL in refused for refused in (elsewhere, unnamed, other_forge))


def test_a_factory_label_is_written_through_the_port_its_forge_listens_on_and_no_other() -> None:
    gitlab = classify("POST", f"{project_endpoint()}/issues")
    labels, allowed = {"labels": SMOKE_LABEL}, (SMOKE_LABEL,)

    with (
        patch.dict(os.environ, {MODE_SETTING: "personal"}),
        project_seen_by(OWNER, site="https://gitlab.example:8443") as wire,
    ):
        on_its_port = label_refusal(gitlab, labels, allowed, api_url="https://gitlab.example:8443/api/v4")
        default_port = label_refusal(gitlab, labels, allowed, api_url="https://gitlab.example/api/v4")

    assert (on_its_port, wire.paths) == ("", ["user", project_endpoint(), members_endpoint()])
    assert SMOKE_LABEL in default_port


def test_label_refusal_refuses_the_replace_all_labels_key_on_an_edit() -> None:
    refusal = label_refusal(ISSUE_EDIT, {"labels": "unsorted"}, ALLOWLIST)

    assert "replaces every label" in refusal


def test_colleague_refusal_lets_a_self_authored_item_through() -> None:
    assert colleague_refusal(ISSUE_EDIT, author="Bot", identities={"bot"}, exempt=False) == ""


def test_colleague_refusal_refuses_an_edit_of_an_item_someone_else_authored() -> None:
    refusal = colleague_refusal(ISSUE_EDIT, author="colleague", identities={"bot"}, exempt=False)

    assert "colleague" in refusal


def test_colleague_refusal_refuses_an_unreadable_author() -> None:
    assert colleague_refusal(ISSUE_EDIT, author="", identities={"bot"}, exempt=False) != ""


def test_colleague_refusal_lets_the_exempt_presence_write_through() -> None:
    assert colleague_refusal(ISSUE_EDIT, author="colleague", identities={"bot"}, exempt=True) == ""


@pytest.mark.parametrize("endpoint", ["projects/42/merge_requests/7/notes", "projects/42/merge_requests/7/approve"])
def test_colleague_refusal_never_refuses_a_write_that_is_not_an_item_edit(endpoint: str) -> None:
    assert colleague_refusal(classify("POST", endpoint), author="colleague", identities={"bot"}, exempt=False) == ""


@pytest.mark.parametrize(
    "payload",
    [
        {"add_labels": "factory::box-1"},
        {"remove_labels": "factory::box-1"},
    ],
)
def test_presence_exemption_covers_its_own_label(payload: dict[str, object]) -> None:
    assert presence_exemption(ISSUE_EDIT, payload, factory_slugs=FACTORY_SLUGS)


@pytest.mark.parametrize(
    ("payload", "slugs"),
    [
        ({"add_labels": "bug"}, FACTORY_SLUGS),
        ({"add_labels": "factory::box-1", "state_event": "close"}, FACTORY_SLUGS),
        ({"add_labels": "factory::box-1", "title": "x"}, FACTORY_SLUGS),
        ({"assignee_ids": [7]}, FACTORY_SLUGS),
        ({"add_labels": "factory::box-1", "assignee_ids": [7]}, FACTORY_SLUGS),
        ({"add_labels": "factory::box-1"}, frozenset({"group/other"})),
        ({"labels": "factory::box-1"}, FACTORY_SLUGS),
    ],
)
def test_presence_exemption_refuses_anything_beyond_its_own_label(
    payload: dict[str, object], slugs: frozenset[str]
) -> None:
    assert not presence_exemption(ISSUE_EDIT, payload, factory_slugs=slugs)


def test_the_forge_write_label_allowlist_has_one_definition_and_one_reader() -> None:
    defined, read = [], []
    for path in SRC.rglob("*.py"):
        module = path.relative_to(SRC).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Assign | ast.AnnAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                defined += [
                    f"{module}:{t.id}" for t in targets if isinstance(t, ast.Name) and "LABEL_ALLOWLIST" in t.id
                ]
            if isinstance(node, ast.Attribute) and node.attr == "FORGE_WRITE_LABEL_ALLOWLIST":
                read.append(module)

    assert defined == ["seam_default/overlay_settings.py:FORGE_WRITE_LABEL_ALLOWLIST"]
    assert read == ["forge_writes/limits.py"]
