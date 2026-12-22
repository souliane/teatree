"""The preset in force is built once and rendered by one component on both dashboard pages."""

from pathlib import Path

from django.template.loader import render_to_string
from django.test import TestCase

import teatree
from teatree.core.mode_resolution import resolve_active_mode, set_mode_override
from teatree.core.models import Mode
from teatree.dash import loop_control, preset_editor
from teatree.loops.preset_status import active_line

TEMPLATES = Path(teatree.__file__).parent / "dash" / "templates" / "dash"
COMPONENT = "dash/components/preset_row.html"


class TestTheActivePresetLine(TestCase):
    def setUp(self) -> None:
        Mode.objects.get_or_create(name="first-customers")

    def test_an_override_shows_its_preset_its_layer_since_when_and_why(self) -> None:
        set_mode_override("first-customers", reason="first customer tickets")

        line = active_line(resolve_active_mode())
        shown = render_to_string(COMPONENT, {"variant": "line", "line": line})

        assert (line.name, line.layer) == ("first-customers", "override")
        assert line.since is not None
        assert "First customers" in shown
        assert "chosen by hand just now" in shown
        assert "first customer tickets" in shown

    def test_with_no_override_no_since_is_shown(self) -> None:
        line = loop_control.build_loop_control().mode.active_preset

        assert line.since is None
        assert "ago" not in render_to_string(COMPONENT, {"variant": "line", "line": line})

    def test_both_pages_carry_the_same_line(self) -> None:
        set_mode_override("first-customers", reason="first customer tickets")

        assert loop_control.build_loop_control().mode.active_preset == preset_editor.build_preset_editor().active_preset

    def test_both_pages_name_the_default_preset_when_nothing_else_governs(self) -> None:
        on_loops = loop_control.build_loop_control().mode.active_preset
        on_schedule = preset_editor.build_preset_editor().active_preset

        assert (on_schedule.name, on_schedule.layer) == (on_loops.name, "default")


def test_the_mode_band_and_the_schedule_page_include_the_one_line_and_none_reads_the_source_layer() -> None:
    includers = sorted(
        str(path.relative_to(TEMPLATES))
        for path in TEMPLATES.rglob("*.html")
        if 'with variant="line"' in path.read_text() and "preset_row.html" in path.read_text()
    )
    assert includers == ["components/mode.html", "sections/presets_body.html"]
    assert not [path.name for path in TEMPLATES.rglob("*.html") if "mode_source" in path.read_text()]
