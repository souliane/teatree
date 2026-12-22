"""The GraphQL documents that put a GitHub pull request on its base branch's merge queue at a head, and take it off."""

import json

JOIN = (
    "mutation($pullRequestId: ID!, $expectedHeadOid: GitObjectID!) { "
    "enqueuePullRequest(input: {pullRequestId: $pullRequestId, expectedHeadOid: $expectedHeadOid}) "
    "{ mergeQueueEntry { id state } } }"
)


LEAVE = "mutation($pullRequestId: ID!) { dequeuePullRequest(input: {id: $pullRequestId}) { mergeQueueEntry { id } } }"


def join_variables(pull_id: str, head: str) -> dict[str, str]:
    return {"pullRequestId": pull_id, "expectedHeadOid": head}


def joined_entry(answer: str) -> str:
    """The queue entry a join answer names; empty when GitHub answered an error or no entry."""
    try:
        node: object = json.loads(answer)
    except ValueError:
        return ""
    for key in ("data", "enqueuePullRequest", "mergeQueueEntry", "id"):
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, str) else ""
