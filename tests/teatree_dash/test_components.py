"""The component registry and the component templates describe the same variants, and every table cell is labelled."""

# test-path: cross-cutting — one contract over every dash component template

import re
from pathlib import Path

import pytest

import teatree.dash
from teatree.dash.components import COMPONENT_DIR, COMPONENTS, ObjectType

TEMPLATE_ROOT = Path(teatree.dash.__file__).parent / "templates"
VARIANT_BRANCH = re.compile(r'variant == "(\w+)"')
DECLARED_VARIANT = re.compile(r'data[-_]variant="(\w+)"')
DECLARED_OBJECT = re.compile(r'data[-_]object="(\w+)"')
OPENING_CELL = re.compile(r"<td\b[^>]*>")


def source_of(template: str) -> str:
    return (TEMPLATE_ROOT / template).read_text()


@pytest.mark.parametrize("object_type", list(ObjectType))
def test_the_template_branches_on_exactly_the_variants_the_registry_lists(object_type: ObjectType) -> None:
    component = COMPONENTS[object_type]

    assert set(VARIANT_BRANCH.findall(source_of(component.template))) == set(component.variants)


@pytest.mark.parametrize("object_type", list(ObjectType))
def test_every_variant_only_the_home_page_may_show_marks_its_root_with_its_object_and_variant(
    object_type: ObjectType,
) -> None:
    component = COMPONENTS[object_type]
    source = source_of(component.template)

    assert set(component.full) <= set(DECLARED_VARIANT.findall(source))
    assert object_type.value in DECLARED_OBJECT.findall(source)


def test_every_table_cell_a_component_draws_is_labelled_for_the_stacked_card() -> None:
    unlabelled = [
        f"{path.name}: {opening}"
        for path in sorted((TEMPLATE_ROOT / COMPONENT_DIR).glob("*.html"))
        for opening in OPENING_CELL.findall(path.read_text())
        if "data-label=" not in opening and "colspan=" not in opening
    ]

    assert unlabelled == []
