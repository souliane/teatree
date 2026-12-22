"""``t3 <overlay> <group>`` must expose exactly the subcommands core registers.

The overlay CLI bridges every ``t3 <overlay> <group> <sub>`` through the static
``DJANGO_GROUPS`` catalogue. The catalogue is hand-maintained, so it drifts in
both directions and neither direction reports itself: a core ``@command`` with no
catalogue entry is correctly registered, fully tested and simply unreachable
through ``t3 <overlay>``, while a catalogue entry with no command bridges a verb
that does not exist and fails only when someone runs it.

``tests/teatree_core/test_db_group_wiring.py`` is the single-group precedent.
Generalising it needs one correction: a subcommand may be registered as a NESTED
Typer GROUP rather than a command (``ticket context`` is), so enumerating only
``registered_commands`` reports a working entry as a phantom — pressure to delete
it or suppress the test. The union of commands and groups is the real surface.
"""

import pytest
from django.core.management import get_commands, load_command_class

from teatree.cli.django_groups import DJANGO_GROUPS

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)

GROUP_NAMES = sorted(DJANGO_GROUPS)


def _catalogue_subcommands(group: str) -> set[str]:
    catalogued = DJANGO_GROUPS[group]
    if not catalogued.subcommands:
        # A group without verbs forwards to its one command, which django-typer registers under its own name.
        return {(catalogued.command_name or group).replace("_", "-")}
    return {name for name, _help in catalogued.subcommands}


def _registered_subcommands(group: str) -> set[str]:
    """Every verb the management command exposes — commands AND nested groups."""
    command = DJANGO_GROUPS[group].command_name or group
    app = load_command_class(get_commands()[command], command).__class__.typer_app
    names = {
        (cmd.name or (cmd.callback.__name__ if cmd.callback else "")).replace("_", "-")
        for cmd in app.registered_commands
        if cmd.name or cmd.callback
    }
    names |= {
        str(sub.name or (sub.typer_instance.info.name if sub.typer_instance else "")).replace("_", "-")
        for sub in app.registered_groups
        if sub.name or sub.typer_instance
    }
    return names - {""}


class TestEveryGroupResolves:
    @pytest.mark.parametrize("group", GROUP_NAMES)
    def test_group_has_a_management_command(self, group: str) -> None:
        assert (DJANGO_GROUPS[group].command_name or group) in get_commands(), (
            f"{group!r} is catalogued but no management command defines it"
        )


class TestCatalogueCoversEveryRegisteredSubcommand:
    @pytest.mark.parametrize("group", GROUP_NAMES)
    def test_no_registered_subcommand_is_unreachable(self, group: str) -> None:
        missing = _registered_subcommands(group) - _catalogue_subcommands(group)
        assert not missing, f"`t3 <overlay> {group}` cannot reach registered subcommands: {sorted(missing)}"


class TestCatalogueListsNoPhantom:
    @pytest.mark.parametrize("group", GROUP_NAMES)
    def test_no_catalogued_subcommand_is_undefined(self, group: str) -> None:
        phantom = _catalogue_subcommands(group) - _registered_subcommands(group)
        assert not phantom, f"`t3 <overlay> {group}` catalogues undefined subcommands: {sorted(phantom)}"


class TestNestedGroupsCount:
    def test_a_nested_typer_group_is_a_real_subcommand(self) -> None:
        # `ticket context` is registered as a nested group, not a command. A
        # commands-only enumeration reports it as a phantom — a false RED against
        # a working entry, which is the pressure this union exists to remove.
        app = load_command_class(get_commands()["ticket"], "ticket").__class__.typer_app
        assert "context" not in {c.name for c in app.registered_commands}
        assert "context" in _registered_subcommands("ticket")
