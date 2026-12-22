"""Every Notion write's text crosses the send proxy: nobody can say who reads a page, so its text is screened."""

import ast
import inspect

import pytest

from teatree.backends.notion import client as client_module
from teatree.backends.notion import write_guard
from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.errors import NotionWriteRefusedError
from teatree.core.models.send_audit import SendAudit
from tests.teatree_backends.notion.test_client_write_guard import _ROOT, _TARGET, _serve


def _paragraph(text: str) -> dict[str, object]:
    return {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": text}}]}}


@pytest.mark.django_db
class TestAWriteIsScreenedBeforeItReachesThePage:
    @pytest.fixture(autouse=True)
    def _writable(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        self.methods: list[str] = []
        _serve(monkeypatch, self.methods)
        monkeypatch.setattr(write_guard, "notion_write_roots", lambda _overlay: ([_ROOT, _TARGET], []))
        return self.methods

    def test_a_text_naming_the_machinery_never_reaches_the_page(self) -> None:
        with pytest.raises(NotionWriteRefusedError, match="names the machinery"):
            NotionClient(token="good").append_block_children(_TARGET, [_paragraph("The factory drafted this plan.")])

        assert "PATCH" not in self.methods

    def test_a_plain_text_is_written_and_its_send_audited(self) -> None:
        NotionClient(token="good").append_block_children(_TARGET, [_paragraph("The rollout plan for the widget.")])

        assert "PATCH" in self.methods
        assert SendAudit.objects.filter(destination=f"notion:{_TARGET}", action="notion_write").exists()


def test_the_one_write_path_asks_the_send_proxy_before_its_wire_call() -> None:
    method = next(
        node
        for node in ast.walk(ast.parse(inspect.getsource(client_module)))
        if isinstance(node, ast.FunctionDef) and node.name == "_write"
    )
    calls = {
        call.func.id: call.lineno
        for call in ast.walk(method)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    }
    wire = min(node.lineno for node in ast.walk(method) if isinstance(node, ast.With))

    assert calls.get("route_write", wire) < wire
