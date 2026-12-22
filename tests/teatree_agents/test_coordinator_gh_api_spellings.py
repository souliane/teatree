"""`gh api` on the coordinator's shell: every spelling of a method, a field or an input is read as gh reads it.

The read-only run's allowlist runs only a plain GET of an endpoint with no secret in it; the limit rules count
any other method, any body and any option they do not know as a write, which needs an admin.
"""

import pytest

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_classify import classify_tool_call
from teatree.agents.coordinator_limit_rules import limits_crossed
from teatree.core.modelkit.owner_decision import AdminDecision

HOSTILE = [
    ("gh api -XDELETE repos/shop/cart", AdminDecision.PUBLIC_POST),
    ("gh api -X=DELETE repos/shop/cart", AdminDecision.PUBLIC_POST),
    ("gh api --method=DELETE repos/shop/cart", AdminDecision.PUBLIC_POST),
    ("gh api --method DELETE repos/shop/cart", AdminDecision.PUBLIC_POST),
    ("gh api -X delete repos/shop/cart", AdminDecision.PUBLIC_POST),
    ("gh api -iXPUT repos/shop/cart/pulls/3/merge", AdminDecision.PUBLIC_POST),
    ("gh api -iX PATCH repos/shop/cart/issues/3", AdminDecision.PUBLIC_POST),
    ("gh api repos/shop/cart/issues/3 --method=PATCH", AdminDecision.PUBLIC_POST),
    ("gh api repos/shop/cart/issues -fbody=hi", AdminDecision.PUBLIC_POST),
    ("gh api repos/shop/cart/issues -Ftitle=hi", AdminDecision.PUBLIC_POST),
    ("gh api repos/shop/cart/issues --field=title=hi", AdminDecision.PUBLIC_POST),
    ("gh api repos/shop/cart/issues --raw-field=title=hi", AdminDecision.PUBLIC_POST),
    ("gh api repos/shop/cart/issues --input=body.json", AdminDecision.PUBLIC_POST),
    ("gh api repos/shop/cart/issues -if title=hi", AdminDecision.PUBLIC_POST),
    ("gh api graphql -F query=@change.graphql", AdminDecision.PUBLIC_POST),
    ("gh api graphql --input query.json", AdminDecision.PUBLIC_POST),
    ("gh api --unknown-option repos/shop/cart", AdminDecision.PUBLIC_POST),
    ("gh api -Z repos/shop/cart", AdminDecision.PUBLIC_POST),
    ("gh api repos/shop/cart extra-word", AdminDecision.PUBLIC_POST),
    ("gh api --jq . repos/shop/cart/actions/secrets", AdminDecision.CREDENTIALS),
    ("gh api -q .name repos/shop/cart/keys", AdminDecision.CREDENTIALS),
    ("gh api --template x repos/shop/cart/hooks", AdminDecision.CREDENTIALS),
    ("gh api --cache 1h repos/shop/cart/deploy_keys", AdminDecision.CREDENTIALS),
]

#: Read, but not in the one plain form the read-only run is allowed: an option glued to its value, a header.
REFUSED_READS = [
    "gh api --jq=.title repos/shop/cart/pulls/1",
    "gh api -q.title repos/shop/cart/pulls/1",
    "gh api -XGET repos/shop/cart/pulls/1",
    "gh api --method=GET repos/shop/cart/pulls/1",
    "gh api -H 'Accept: text/plain' repos/shop/cart/pulls/1",
    "gh api --hostname example.com repos/shop/cart/pulls/1",
    "gh api --verbose repos/shop/cart/pulls/1",
    "gh api -ip repos/shop/cart/pulls/1",
]

EVERYDAY = [
    "gh api repos/shop/cart/pulls/1",
    "gh api repos/shop/cart/pulls/1/files",
    "gh api repos/shop/cart/pulls/1/commits",
    "gh api repos/shop/cart/issues --jq '.[0]'",
    "gh api repos/shop/cart/pulls/1 --jq '.title'",
    "gh api --jq .title repos/shop/cart/pulls/1",
    "gh api -q .title repos/shop/cart/pulls/1",
    "gh api repos/shop/cart/pulls/1 -X GET",
    "gh api repos/shop/cart/pulls/1 --method GET",
    "gh api --paginate repos/shop/cart/pulls/1/comments",
    "gh api --paginate --slurp repos/shop/cart/issues",
    "gh api -i repos/shop/cart/commits/main",
    "gh api --silent repos/shop/cart",
    "gh api user",
    "gh api repos/shop/cart/pulls/1 --template '{{.title}}'",
    "gh api repos/shop/cart/pulls/1 --cache 1h",
    "gh api -- repos/shop/cart/pulls/1",
]


def _refused(command: str) -> bool:
    return classify_tool_call("Bash", {"command": command}, CLAUDE_VOCABULARY) is not None


@pytest.mark.parametrize(("command", "limit"), HOSTILE)
def test_a_hostile_spelling_is_refused_and_crosses_its_limit(command: str, limit: AdminDecision) -> None:
    assert _refused(command)
    assert limit in limits_crossed(command, CLAUDE_VOCABULARY)


@pytest.mark.parametrize("command", REFUSED_READS)
def test_a_read_in_another_form_than_the_plain_one_is_refused(command: str) -> None:
    assert _refused(command)


@pytest.mark.parametrize("command", EVERYDAY)
def test_an_everyday_read_runs_and_crosses_no_limit(command: str) -> None:
    assert not _refused(command)
    assert limits_crossed(command, CLAUDE_VOCABULARY) == frozenset()


@pytest.mark.parametrize(
    "command",
    [
        "gh api graphql -f query='query { viewer { login } }'",
        "glab api projects/7/merge_requests",
    ],
)
def test_a_read_the_limits_know_crosses_none(command: str) -> None:
    assert limits_crossed(command, CLAUDE_VOCABULARY) == frozenset()


@pytest.mark.parametrize(
    "command",
    [
        "glab api --method=PUT projects/7/merge_requests/3/merge",
        "glab api -XPOST projects/7/issues",
        "wget --method=POST https://example.com/cart",
        "curl --request=DELETE https://example.com/cart/1",
    ],
)
def test_the_other_clients_read_the_method_in_every_spelling(command: str) -> None:
    assert AdminDecision.PUBLIC_POST in limits_crossed(command, CLAUDE_VOCABULARY)
