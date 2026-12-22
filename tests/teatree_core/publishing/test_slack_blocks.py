"""The Block Kit a post may carry: checkbox lists only, inside Slack's own limits, and every shown text named once."""

import ast
import json
from pathlib import Path

import pytest
from slack_sdk.models.blocks import Block

from teatree.core.publishing import slack_blocks
from teatree.core.publishing.slack_blocks import BlocksRefusedError, block_texts, checked_blocks, load_blocks_file

LINE = "*Docs*: <https://gitlab.com/example-group/example-repo/-/merge_requests/1|example-repo !1>: merge"


def _item(action_id: str = "checklist:s1-docs-1", *, ticked: bool = False, label: str = "done") -> dict:
    option = {"text": {"type": "mrkdwn", "text": label}, "value": "done"}
    accessory: dict = {"type": "checkboxes", "action_id": action_id, "options": [option]}
    if ticked:
        accessory["initial_options"] = [option]
    return {"type": "section", "text": {"type": "mrkdwn", "text": LINE}, "accessory": accessory}


def _list(count: int) -> dict:
    options = [{"text": {"type": "mrkdwn", "text": f"item {n}"}, "value": str(n)} for n in range(count)]
    return {"type": "actions", "elements": [{"type": "checkboxes", "action_id": "checklist:x", "options": options}]}


class TestWhatAPostMayCarry:
    def test_a_checklist_message_passes_and_slack_sdk_agrees_it_is_valid(self) -> None:
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Step 1*"}},
            _item(ticked=True),
            {"type": "divider"},
            _list(10),
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "_kept current from GitLab_"}]},
        ]

        assert checked_blocks(blocks) == blocks
        for block in Block.parse_all(blocks):
            block.validate_json()

    def test_the_blocks_slack_hands_back_on_a_click_pass_as_they_are(self) -> None:
        echoed = _item(ticked=True)
        echoed["block_id"] = "Ab1"
        echoed["text"]["verbatim"] = False

        assert checked_blocks([echoed]) == [echoed]

    @pytest.mark.parametrize(
        ("blocks", "reason"),
        [
            ([], "no blocks"),
            ([{"type": "image", "image_url": "https://x", "alt_text": "x"}], "'image'"),
            (
                [{"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Go"}}]}],
                "'button'",
            ),
            ([_item(action_id="approve")], "'checklist:'"),
            ([_list(11)], "10 options"),
            ([_item(label="x" * 76)], "75 characters"),
            ([{"type": "section", "text": {"type": "mrkdwn", "text": "x" * 3001}}], "3000 characters"),
            (
                [
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": "a"},
                        "fields": [{"type": "mrkdwn", "text": "b"}],
                    }
                ],
                "'fields'",
            ),
            ([{"type": "divider"}] * 51, "50 blocks"),
        ],
    )
    def test_anything_else_is_refused_with_its_reason(self, blocks: list, reason: str) -> None:
        with pytest.raises(BlocksRefusedError, match=reason):
            checked_blocks(blocks)

    def test_a_ticked_option_must_be_one_of_its_options(self) -> None:
        block = _item(ticked=True)
        block["accessory"]["initial_options"] = [{"text": {"type": "mrkdwn", "text": "other"}, "value": "other"}]

        with pytest.raises(BlocksRefusedError, match="initial_options"):
            checked_blocks([block])

    def test_the_file_is_read_and_checked(self, tmp_path: Path) -> None:
        path = tmp_path / "blocks.json"
        path.write_text(json.dumps([_item()]), encoding="utf-8")
        assert load_blocks_file(path) == [_item()]

        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(BlocksRefusedError, match="not JSON"):
            load_blocks_file(path)


class TestEveryShownTextIsNamed:
    def test_section_context_and_option_texts_are_all_returned(self) -> None:
        item = _item(label="done")
        item["accessory"]["options"][0]["description"] = {"type": "mrkdwn", "text": "read back"}
        blocks = [item, {"type": "context", "elements": [{"type": "mrkdwn", "text": "footer"}]}]

        assert block_texts(blocks) == [LINE, "done", "read back", "footer"]

    def test_a_card_button_label_is_a_shown_text_too(self) -> None:
        card = {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Yes"}}]}

        assert block_texts([card]) == ["Yes"]


def _builds_a_blocks_payload(node: ast.AST) -> bool:
    if isinstance(node, ast.Dict):
        keys = {key.value for key in node.keys if isinstance(key, ast.Constant)}
        return "blocks" in keys and bool(keys & {"channel", "ts"})
    stored = isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store)
    return stored and isinstance(node.slice, ast.Constant) and node.slice.value == "blocks"


def _block_payload_builders(root: Path) -> list[str]:
    return [
        str(path.relative_to(root))
        for path in sorted(root.rglob("*.py"))
        if any(_builds_a_blocks_payload(node) for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
    ]


def _block_contract_definitions(root: Path) -> list[str]:
    names = {"checked_blocks", "block_texts", "load_blocks_file"}
    return [
        f"{path.relative_to(root)}:{node.name}"
        for path in sorted(root.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]


def _returns_a_text_block(function: ast.FunctionDef) -> bool:
    return any(
        isinstance(node, ast.Return)
        and isinstance(node.value, ast.Dict)
        and any(
            isinstance(key, ast.Constant)
            and key.value == "type"
            and isinstance(value, ast.Constant)
            and value.value in {"section", "context"}
            for key, value in zip(node.value.keys, node.value.values, strict=True)
        )
        for node in ast.walk(function)
    )


def _text_block_builders(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root)}:{node.name}"
        for path in sorted(root.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef) and _returns_a_text_block(node)
    ]


SRC = Path(slack_blocks.__file__).resolve().parents[3]


class TestOneHomeForBlocksOnTheWire:
    def test_only_the_slack_egress_builds_a_wire_payload_carrying_blocks(self) -> None:
        assert set(_block_payload_builders(SRC)) == {"teatree/backends/slack/egress.py"}

    def test_a_second_block_poster_is_caught(self, tmp_path: Path) -> None:
        rogue = tmp_path / "teatree" / "rogue.py"
        rogue.parent.mkdir()
        rogue.write_text('def send(post):\n    post("chat.update", {"channel": "C", "blocks": []})\n', "utf-8")

        assert _block_payload_builders(tmp_path) == ["teatree/rogue.py"]

    def test_the_block_contract_is_defined_once(self) -> None:
        assert sorted(_block_contract_definitions(SRC)) == [
            "teatree/core/publishing/slack_blocks.py:block_texts",
            "teatree/core/publishing/slack_blocks.py:checked_blocks",
            "teatree/core/publishing/slack_blocks.py:load_blocks_file",
        ]

    def test_section_and_context_blocks_are_built_in_one_home(self) -> None:
        assert sorted(_text_block_builders(SRC)) == [
            "teatree/core/publishing/slack_blocks.py:context",
            "teatree/core/publishing/slack_blocks.py:section",
        ]

    def test_a_second_section_builder_is_caught(self, tmp_path: Path) -> None:
        rogue = tmp_path / "teatree" / "rogue.py"
        rogue.parent.mkdir()
        rogue.write_text('def _section(text):\n    return {"type": "section", "text": text}\n', "utf-8")

        assert _text_block_builders(tmp_path) == ["teatree/rogue.py:_section"]

    def test_every_slack_blocks_file_option_reads_through_the_one_loader(self) -> None:
        commands = SRC / "teatree" / "core" / "management" / "commands"
        readers = [path for path in commands.rglob("*.py") if "--blocks-file" in path.read_text(encoding="utf-8")]

        assert sorted(str(path.relative_to(SRC)) for path in readers) == ["teatree/core/management/commands/notify.py"]
        for path in readers:
            assert "load_blocks_file(" in path.read_text(encoding="utf-8")
