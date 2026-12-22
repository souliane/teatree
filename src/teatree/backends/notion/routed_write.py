"""A Notion write's text crosses the send proxy before the write; who reads a page cannot be told, so it is screened."""

from teatree.backends.notion.errors import NotionWriteRefusedError
from teatree.core.colleague_actions import NOTION_WRITE
from teatree.types import RawAPIDict


def written_text(body: object) -> str:
    """Every text a write body puts on the page, however deep its blocks nest it."""
    if isinstance(body, dict):
        parts = (
            value if key == "content" and isinstance(value, str) else written_text(value) for key, value in body.items()
        )
    elif isinstance(body, list):
        parts = (written_text(item) for item in body)
    else:
        return ""
    return "\n".join(part for part in parts if part)


def route_write(target: str, payload: RawAPIDict | None, *, described: str) -> None:
    from teatree.core.send_proxy import NOTION_DESTINATION_PREFIX, SendChannel, SendRequest, route_send

    request = SendRequest(
        SendChannel.OTHER, f"{NOTION_DESTINATION_PREFIX}{target}", written_text(payload), NOTION_WRITE, target=target
    )
    if not (verdict := route_send(request)).allowed:
        msg = f"{described}: {verdict.reason}"
        raise NotionWriteRefusedError(msg)
