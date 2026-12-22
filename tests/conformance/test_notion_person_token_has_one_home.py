"""The served person's Notion token is read through one hook from one label, and used for two bounded purposes."""

import ast

from tests.conformance._src_tree import calling_sites, every_src_module

_CLIENT = "teatree/backends/notion/client.py"
_TICKET_PAGE_READER = "teatree/backends/attachment_fetchers.py"
_LABEL_HOME = "teatree/secret_store/secret_registry.py"
_PERSON_READER = "teatree/user_secrets/personal_notion.py"


def reads_attribute(tree: ast.Module, name: str) -> bool:
    return any(isinstance(node, ast.Attribute) and node.attr == name for node in ast.walk(tree))


def names(tree: ast.Module, name: str) -> bool:
    return any(isinstance(node, ast.Name) and node.id == name for node in ast.walk(tree))


def test_only_the_notion_client_reads_the_person_token_hook() -> None:
    assert [path for path, tree in every_src_module() if reads_attribute(tree, "notion_own_token")] == [_CLIENT]


def test_the_persons_token_is_used_only_for_unconfigured_writes_and_a_ticket_page_read() -> None:
    assert calling_sites("person_notion_token") == [_TICKET_PAGE_READER, _CLIENT]


def test_only_the_person_reader_uses_the_person_notion_label() -> None:
    sites = sorted(path for path, tree in every_src_module() if names(tree, "NOTION_USER_TOKENS"))

    assert sites == [_LABEL_HOME, _PERSON_READER]


def test_a_second_reader_is_seen() -> None:
    assert reads_attribute(ast.parse("overlay.notion_own_token()"), "notion_own_token")
    assert names(ast.parse("own_token(operator, 'notion', NOTION_USER_TOKENS)"), "NOTION_USER_TOKENS")
    assert not names(ast.parse("SLACK_USER_TOKENS"), "NOTION_USER_TOKENS")
