"""One GraphQL read of a pull request's fields, and its checks rollup in the shape the rollup readers take."""

from typing import cast

from teatree.backends.github.api import api_graphql
from teatree.backends.types import dig
from teatree.core.modelkit.ci_queue import SUITE_CREATED_AT
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError

_PULL_QUERY = """\
query($owner: String!, $name: String!, $number: Int!%s) {
    repository(owner: $owner, name: $name) { pullRequest(number: $number) { %s } }
}"""

_CHECKS = """statusCheckRollup { contexts(first: 100) {
    pageInfo { hasNextPage }
    nodes {
        __typename
        ... on CheckRun {
            name status conclusion detailsUrl startedAt completedAt
            checkSuite { createdAt workflowRun { workflow { name } } }
        }
        ... on StatusContext { context state targetUrl createdAt }
    }
} }"""
ROLLUP = f"commits(last: 1) {{ nodes {{ commit {{ oid {_CHECKS} }} }} }}"
_COMMIT_QUERY = f"""\
query($owner: String!, $name: String!, $oid: GitObjectID!) {{
    repository(owner: $owner, name: $name) {{ object(oid: $oid) {{ ... on Commit {{ {_CHECKS} }} }} }}
}}"""


def pull_request(slug: str, number: int, selection: str, *, token: str, after: str | None = None) -> RawAPIDict | None:
    """The pull request's selected fields, or ``None`` when the forge did not answer with one."""
    owner, _, name = slug.partition("/")
    if not owner or not name:
        return None
    variables: RawAPIDict = {"owner": owner, "name": name, "number": number}
    cursor_declaration = ""
    if "$after" in selection:
        cursor_declaration = ", $after: String"
        variables["after"] = after
    try:
        payload = api_graphql(_PULL_QUERY % (cursor_declaration, selection), variables, token=token)
    except CommandFailedError:
        return None
    pull = dig(payload, "data", "repository", "pullRequest")
    return cast("RawAPIDict", pull) if isinstance(pull, dict) and not payload.get("errors") else None


def _check(node: RawAPIDict) -> RawAPIDict:
    if node.get("__typename") == "StatusContext":
        return {
            **{key: node.get(key) for key in ("__typename", "context", "state", "targetUrl")},
            "startedAt": node.get("createdAt"),
        }
    keys = ("__typename", "name", "status", "conclusion", "detailsUrl", "startedAt", "completedAt")
    return {
        **{key: node.get(key) for key in keys},
        "workflowName": dig(node, "checkSuite", "workflowRun", "workflow", "name"),
        SUITE_CREATED_AT: dig(node, "checkSuite", "createdAt"),
    }


def rollup_of(pull: RawAPIDict) -> list[RawAPIDict] | None:
    """The head commit's checks, ``[]`` for none; ``None`` when unreadable or past one page, never a short list."""
    commits = dig(pull, "commits", "nodes")
    if not isinstance(commits, list) or not commits:
        return [] if isinstance(commits, list) else None
    return _checks_of(dig(commits[-1], "commit", "statusCheckRollup"))


def commit_rollup(slug: str, sha: str, *, token: str) -> list[RawAPIDict] | None:
    """The commit's checks, read as a pull request head's are; ``None`` when the forge did not answer for it."""
    owner, _, name = slug.partition("/")
    if not owner or not name or not sha:
        return None
    try:
        payload = api_graphql(_COMMIT_QUERY, {"owner": owner, "name": name, "oid": sha}, token=token)
    except CommandFailedError:
        return None
    commit = dig(payload, "data", "repository", "object")
    if not isinstance(commit, dict) or payload.get("errors"):
        return None
    return _checks_of(commit.get("statusCheckRollup"))


def _checks_of(rollup: object) -> list[RawAPIDict] | None:
    if rollup is None:
        return []
    nodes = dig(rollup, "contexts", "nodes")
    if not isinstance(nodes, list) or dig(rollup, "contexts", "pageInfo", "hasNextPage") is not False:
        return None
    if not all(isinstance(node, dict) for node in nodes):
        return None
    return [_check(cast("RawAPIDict", node)) for node in nodes]
