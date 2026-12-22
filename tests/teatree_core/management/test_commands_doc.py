"""The management-commands page lists every command a teatree app owns, and only commands."""

from teatree.core.management.commands_doc import CommandEntry, render_markdown, teatree_commands


def test_it_lists_the_teatree_commands_and_skips_the_helper_modules() -> None:
    names = [entry.name for entry in teatree_commands()]

    assert "seed_loops" in names
    assert "tasks_session_view" not in names
    assert "owner_action_auth" not in names
    assert "migrate" not in names
    assert names == sorted(names)


def test_a_command_renders_its_first_paragraph_and_its_subcommand_table() -> None:
    entry = CommandEntry("demo", "First line\nsame paragraph.\n\nSecond paragraph.", (("run", "Run it | now"),))

    page = render_markdown([entry])

    assert "## `demo`\n\nFirst line same paragraph.\n" in page
    assert "Second paragraph" not in page
    assert "| `run` | Run it \\| now |" in page
    assert page.endswith("|\n")
