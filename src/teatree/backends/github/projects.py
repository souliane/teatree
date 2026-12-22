"""GitHub Projects v2 intake uses a verified board order. At the page limit it keeps the verified prefix.

An unreadable page invalidates the ranking and leaves issues in the original search order.
"""

import logging

from teatree.backends.github.api import api_graphql
from teatree.backends.types import dig
from teatree.core.intake.queue_order import ProjectBoard
from teatree.types import BOARD_RANK_KEY, RawAPIDict
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)

#: A board longer than this many pages of items is read up to there; the issues past it stay unranked.
_MAX_PAGES = 50

# A board belongs to a user or an organization; ``repositoryOwner`` answers for either.
_BOARD_ITEMS = """
query($owner: String!, $number: Int!, $after: String) {
  repositoryOwner(login: $owner) {
    ... on ProjectV2Owner {
      projectV2(number: $number) {
        items(first: 100, after: $after) {
          pageInfo { hasNextPage endCursor }
          nodes { content { ... on Issue { url } } }
        }
      }
    }
  }
}
"""


class BoardUnreadableError(ValueError):
    pass


def _items_page(board: ProjectBoard, after: str | None, *, token: str) -> tuple[list[object], str | None]:
    answer = api_graphql(_BOARD_ITEMS, {"owner": board.owner, "number": board.number, "after": after}, token=token)
    items = dig(answer, "data", "repositoryOwner", "projectV2", "items")
    nodes = dig(items, "nodes")
    more = dig(items, "pageInfo", "hasNextPage")
    cursor = dig(items, "pageInfo", "endCursor")
    if answer.get("errors") or not isinstance(nodes, list) or not isinstance(more, bool):
        msg = f"GitHub board {board.owner}#{board.number} could not be read: {answer.get('errors') or 'invalid page'}"
        raise BoardUnreadableError(msg)
    if not more:
        return nodes, None
    if isinstance(cursor, str) and cursor.strip():
        return nodes, cursor
    msg = f"GitHub board {board.owner}#{board.number} has another page without a cursor"
    raise BoardUnreadableError(msg)


def board_places(board: ProjectBoard, *, token: str) -> dict[str, int]:
    """Each issue URL on *board* with its place, counted over every item so a draft or a pull request keeps its slot."""
    places: dict[str, int] = {}
    seen: set[str] = set()
    position, after = 0, None
    for _ in range(_MAX_PAGES):
        nodes, after = _items_page(board, after, token=token)
        for node in nodes:
            if isinstance(url := dig(node, "content", "url"), str) and url:
                places.setdefault(url, position)
            position += 1
        if after is None:
            return places
        if after in seen:
            msg = f"GitHub board {board.owner}#{board.number} repeated a page cursor"
            raise BoardUnreadableError(msg)
        seen.add(after)
    logger.warning(
        "GitHub board %s#%s has more than %d pages; later items stay unranked", board.owner, board.number, _MAX_PAGES
    )
    return places


def ranked_on_board(issues: list[RawAPIDict], board: ProjectBoard, *, token: str) -> list[RawAPIDict]:
    """*issues*, each on the board stamped with its place; a board that cannot be read leaves them all unranked."""
    try:
        places = board_places(board, token=token)
    except (BoardUnreadableError, CommandFailedError) as exc:
        logger.warning("GitHub intake keeps its issues unranked: %s", exc)
        return issues
    return [
        {**issue, BOARD_RANK_KEY: places[url]}
        if isinstance(url := issue.get("html_url"), str) and url in places
        else issue
        for issue in issues
    ]
