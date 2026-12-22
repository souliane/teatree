"""The check before asking reads files only inside its ticket's checkout, as each read tool would open them."""

from pathlib import Path

import pytest

from teatree.agents.checkout_read_jail import CheckoutReadJail
from teatree.agents.sdk_tool_map import sdk_disallowed_tools_for_phase
from teatree.core.modelkit.phase_tools import tools_for_phase
from teatree.core.modelkit.phases import TICKET_ASSESSING_PHASE


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    (root / "src").mkdir(parents=True)
    (root / "src" / "login.py").write_text("def login(): ...\n")
    (root / "docs").mkdir()
    (tmp_path / "secret.txt").write_text("not for the check\n")
    return root


def _refused(root: Path | None, tool: str, **tool_input: object) -> str:
    return CheckoutReadJail(str(root) if root else None).refusal(tool, tool_input)


class TestReadsInsideTheCheckout:
    def test_relative_and_absolute_paths_inside_are_read(self, checkout: Path) -> None:
        assert _refused(checkout, "Read", file_path="src/login.py") == ""
        assert _refused(checkout, "Read", file_path=str(checkout / "src" / "login.py"), offset=1, limit=5) == ""
        assert _refused(checkout, "Grep", pattern="def login", path="src", glob="*.py", output_mode="content") == ""
        assert _refused(checkout, "Glob", pattern="src/**/*.py") == ""

    def test_with_no_checkout_every_read_is_refused(self) -> None:
        assert "no checkout" in _refused(None, "Read", file_path="README.md")


class TestReadsThatCouldLeaveTheCheckout:
    def test_a_path_outside_is_refused(self, checkout: Path) -> None:
        assert "outside" in _refused(checkout, "Read", file_path=str(checkout.parent / "secret.txt"))
        assert "outside" in _refused(checkout, "Read", file_path="../secret.txt")
        assert "outside" in _refused(checkout, "Grep", pattern="x", path="/etc")

    def test_a_path_starting_with_a_tilde_is_refused(self, checkout: Path) -> None:
        assert _refused(checkout, "Read", file_path="~/.ssh/id_ed25519")
        assert _refused(checkout, "LS", path="~")

    def test_a_link_inside_the_checkout_that_leads_outside_is_refused(self, checkout: Path) -> None:
        (checkout / "src" / "leak.txt").symlink_to(checkout.parent / "secret.txt")

        assert "outside" in _refused(checkout, "Read", file_path="src/leak.txt")

    def test_a_folder_walk_is_refused_while_a_link_under_it_leads_outside(self, checkout: Path) -> None:
        (checkout / "src" / "elsewhere").symlink_to(checkout.parent)

        assert "link" in _refused(checkout, "Grep", pattern="secret")
        assert "link" in _refused(checkout, "Glob", pattern="**/*.txt", path="src")
        assert _refused(checkout, "Grep", pattern="secret", path="docs") == ""

    def test_an_absolute_or_climbing_pattern_is_refused(self, checkout: Path) -> None:
        assert _refused(checkout, "Glob", pattern="/etc/*")
        assert _refused(checkout, "Glob", pattern="../*.txt")
        assert _refused(checkout, "Glob", pattern="~/*")
        assert _refused(checkout, "Grep", pattern="x", glob="src/../../*")
        assert _refused(checkout, "LS", path="src", ignore=["/tmp/*"])

    def test_an_input_key_the_check_does_not_vouch_for_is_refused(self, checkout: Path) -> None:
        assert "cannot vouch" in _refused(checkout, "Read", file_path="src/login.py", follow="/etc/passwd")


def test_the_check_has_no_web_and_no_shell() -> None:
    granted = tools_for_phase(TICKET_ASSESSING_PHASE)
    denied = set(sdk_disallowed_tools_for_phase(TICKET_ASSESSING_PHASE))

    assert not granted & {"web_fetch", "web_search", "shell"}
    assert {"WebFetch", "WebSearch", "Bash"} <= denied
