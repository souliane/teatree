"""Each dashboard object is drawn by exactly one component, and shared markup comes from the ac-ui tags."""

# test-path: cross-cutting — one contract over every dash template

import dataclasses
import importlib
import pkgutil
import re
from collections.abc import Mapping
from pathlib import Path

import pytest
from ac_ui.testing import raw_component_markup
from django.template.base import Lexer, TokenType

import teatree.dash
from teatree.dash.components import COMPONENT_DIR, COMPONENTS, ObjectType

TEMPLATE_ROOT = Path(teatree.dash.__file__).parent / "templates"
STOPLIST = frozenset({"name", "label", "url", "pk", "id", "state", "title", "status"})
ATTRIBUTE = re.compile(r"\.([A-Za-z_]\w*)")
STRING_LITERAL = re.compile(r"""'[^']*'|"[^"]*\"""")
DATA_OBJECT = re.compile(r'data[-_]object="(\w+)"')


def dash_sources() -> dict[str, str]:
    return {
        path.relative_to(TEMPLATE_ROOT).as_posix(): path.read_text()
        for path in sorted((TEMPLATE_ROOT / "dash").rglob("*.html"))
    }


def fields_of(view_model: type) -> frozenset[str]:
    return frozenset(field.name for field in dataclasses.fields(view_model))


def every_dash_view_model() -> frozenset[type]:
    found: set[type] = set()
    for module_info in pkgutil.walk_packages(teatree.dash.__path__, "teatree.dash."):
        module = importlib.import_module(module_info.name)
        found |= {
            member
            for member in vars(module).values()
            if isinstance(member, type) and dataclasses.is_dataclass(member) and member.__module__ == module.__name__
        }
    return frozenset(found)


def distinctive_fields() -> dict[ObjectType, frozenset[str]]:
    """What one object's view models carry that no other dashboard dataclass does, so a read names its object."""
    every = every_dash_view_model()
    return {
        object_type: (
            frozenset().union(*(fields_of(model) for model in component.view_models), component.extra_fields)
            - STOPLIST
            - frozenset().union(*(fields_of(model) for model in every - set(component.view_models)))
        )
        for object_type, component in COMPONENTS.items()
    }


def attributes_read(source: str) -> frozenset[str]:
    reads: set[str] = set()
    for token in Lexer(source).tokenize():
        if token.token_type in {TokenType.VAR, TokenType.BLOCK}:
            reads |= set(ATTRIBUTE.findall(STRING_LITERAL.sub("", token.contents)))
    return frozenset(reads)


def violations(sources: Mapping[str, str]) -> list[str]:
    distinctive = distinctive_fields()
    homes = {object_type: component.template for object_type, component in COMPONENTS.items()}
    registered = set(homes.values())
    found: list[str] = []
    for object_type, home in homes.items():
        declaring = sorted(name for name, source in sources.items() if object_type.value in DATA_OBJECT.findall(source))
        if declaring != [home]:
            found.append(f"{object_type.value}: declared by {declaring}, expected only {home}")
    found.extend(
        f"{name}: a component template nobody registered"
        for name in sorted(sources)
        if name.startswith(f"{COMPONENT_DIR}/") and name not in registered
    )
    for name, source in sorted(sources.items()):
        reads = attributes_read(source)
        found.extend(
            f"{name}: reads {sorted(reads & fields)} of {object_type.value}, drawn only by {homes[object_type]}"
            for object_type, fields in distinctive.items()
            if name != homes[object_type] and reads & fields
        )
    found.extend(raw_component_markup(sources))
    return found


def test_every_object_type_is_drawn_by_exactly_one_component() -> None:
    assert violations(dash_sources()) == []


@pytest.mark.parametrize("object_type", list(ObjectType))
def test_every_object_type_has_a_field_only_its_own_view_models_carry(object_type: ObjectType) -> None:
    assert distinctive_fields()[object_type]


def test_a_page_template_reading_a_loop_field_is_reported() -> None:
    planted = {**dash_sources(), "dash/planted.html": "{{ control.row.cadence_label }}"}

    assert any(
        "dash/planted.html: reads ['cadence_label']" in finding and "loop" in finding for finding in violations(planted)
    )


def test_a_second_component_declaring_an_object_is_reported() -> None:
    planted = {**dash_sources(), f"{COMPONENT_DIR}/loop_row_again.html": '<tr data-object="loop"></tr>'}

    assert any("loop: declared by" in finding for finding in violations(planted))
    assert any(
        "loop_row_again.html: a component template nobody registered" in finding for finding in violations(planted)
    )


@pytest.mark.parametrize("markup", ['<span class="badge">', "<table>", "<dialog>"])
def test_component_markup_written_by_hand_instead_of_its_ac_ui_tag_is_reported(markup: str) -> None:
    planted = {**dash_sources(), "dash/planted.html": markup}

    assert any(finding.startswith("dash/planted.html: writes") for finding in violations(planted))
