"""Both settings views read the shared rows; the basic template declares no setting of its own."""

import ast
import re

from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from tests.conformance._src_tree import REPO_ROOT


def test_the_basic_view_renders_declared_rows_without_naming_individual_settings() -> None:
    templates = REPO_ROOT / "src/teatree/dash/templates/dash"
    section = (templates / "sections/behaviour_settings.html").read_text()
    row = (templates / "components/setting_row.html").read_text()
    assert 'include "dash/components/setting_row.html" with variant="behaviour"' in section
    template = section + row.partition('variant == "behaviour"')[2].partition("{% elif")[0]
    editor = REPO_ROOT / "src/teatree/dash/settings_editor.py"
    source_keys = {node.value for node in ast.walk(ast.parse(editor.read_text())) if isinstance(node, ast.Constant)}
    identifiers = {*re.findall(r"\b[a-z]+_\w+\b", template), *source_keys}
    assert not identifiers.intersection(ALL_KNOWN_CONFIG_SETTINGS)
    assert "s.cell.value" in template
    assert "s.help_text" in template
