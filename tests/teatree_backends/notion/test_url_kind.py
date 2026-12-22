"""A Notion URL is read only on an exact https Notion host; a lookalike is refused before any request."""

import pytest

from teatree.backends.notion.url_kind import NotionUrlKind, NotionUrlRefusedError, notion_url_kind, require_file_url

_ID = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        (f"https://www.notion.so/Spec-{_ID}", NotionUrlKind.PAGE),
        (f"https://notion.so/acme/{_ID}?v=1", NotionUrlKind.PAGE),
        (f"https://app.notion.com/p/{_ID}", NotionUrlKind.PAGE),
        (f"https://acme.notion.site/Spec-{_ID}", NotionUrlKind.PAGE),
        ("https://file.notion.so/f/f/space/attach/spec.pdf?signature=abc", NotionUrlKind.FILE),
        ("https://prod-files-secure.s3.us-west-2.amazonaws.com/space/attach/spec.pdf", NotionUrlKind.FILE),
    ],
)
def test_a_notion_host_is_read_as_its_kind(url: str, kind: NotionUrlKind) -> None:
    assert notion_url_kind(url) is kind


@pytest.mark.parametrize(
    "url",
    [
        "https://file.notion.so.evil.com/f/f/space/attach/spec.pdf?signature=abc",
        f"https://notion.so@evil.com/{_ID}",
        f"https://user:secret@www.notion.so/{_ID}",
        f"http://www.notion.so/{_ID}",
        "https://93.184.216.34/f/f/space/attach/spec.pdf?signature=abc",
        "https://[::1]/spec.pdf?signature=abc",
        f"https://www.notion.so:8443/{_ID}",
        f"https://evil-notion.so/{_ID}",
        f"https://a.b.notion.site/{_ID}",
        "https://s3.us-west-2.amazonaws.com/other-bucket/spec.pdf",
        "file:///etc/passwd",
    ],
)
def test_a_lookalike_or_unsafe_url_is_refused(url: str) -> None:
    with pytest.raises(NotionUrlRefusedError, match="refused"):
        notion_url_kind(url)


def test_a_page_is_no_file_to_download() -> None:
    with pytest.raises(NotionUrlRefusedError, match="file is downloaded only from"):
        require_file_url(f"https://www.notion.so/{_ID}")


def test_a_refusal_names_the_address_without_its_credentials_query_or_fragment() -> None:
    with pytest.raises(NotionUrlRefusedError) as refused:
        notion_url_kind(f"https://reader:hunter2@evil.example/{_ID}?token=abc#frag")

    assert str(refused.value) == (
        f"refused https://evil.example/{_ID}: only an https URL with no credentials in it is read"
    )
