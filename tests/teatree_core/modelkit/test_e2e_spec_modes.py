"""A spec's declared modes are read by the rule its suite declares; the lane runs it only on a mode it serves."""

import pytest

from teatree.core.modelkit.e2e_spec_modes import SpecModes, SpecModesError
from tests._control_store import ControlStore

TABLE = {"marker": "@runs-on", "served": ["dev", "qa"]}

PROSE = " * the remote lane skips the @runs-on local specs of this suite."


@pytest.mark.parametrize(
    ("source", "runs"),
    [
        ("/**\n * @runs-on local\n */", False),
        ("// @runs-on local\ntest('x', () => {});", False),
        ("/**\n * @runs-on dev, local\n */", True),
        ("/**\n * @runs-on local dev\n */", True),
        ("/**\n * @runs-on local, dev\n */", True),
        ("/**\n * @runs-on qa\n */", True),
        ("test('a spec with no declaration', () => {});", True),
        (f"/**\n{PROSE}\n */", True),
        (f"/**\n * @runs-on dev, local\n{PROSE}\n */", True),
        ("/**\n * @runs-on DEV\n */", True),
        ("/**\n * @runs-on dev, local\n */\n// @runs-on local", False),
        ("/** @runs-on local */\ntest('x', () => {});", False),
        ("/**\n * @runs-onward local\n */", True),
        ("const text = `\n/**\n * @runs-on local\n */\n`;", True),
        ("const text = `\n${format(`\n// @runs-on local\n`)}\n// @runs-on local\n`;", True),
        ("const text = `\n// @runs-on dev\n`;\n/** @runs-on local */", False),
        ("const matchBacktick = /[`]/;\n// @runs-on local", False),
        ("/[`]/.test(value);\n// @runs-on local", False),
        ("const matches = () => /[`]/.test(value);\n// @runs-on local", False),
        ("const value = 42;\r// @runs-on local", False),
        ("const value = 42;\r/**\r * @runs-on local\r */", False),
        ("const estimate = total\n/ count /*\n * @runs-on local\n */;", False),
        ('const text = "\u2028/** @runs-on local */";', True),
        ("const text = '\u2029/** @runs-on local */';", True),
        ("const text = `\n${format({name: `test`})}\n// @runs-on local\n`;", True),
    ],
    ids=[
        "local-only",
        "line-comment-local-only",
        "dual-mode",
        "dual-mode-spaced",
        "dual-mode-local-first",
        "qa-only",
        "no-declaration",
        "prose-is-no-declaration",
        "prose-beside-a-dual-mode-header",
        "upper-case-is-no-declaration",
        "any-local-only-declaration",
        "one-line-comment-local-only",
        "longer-word-is-no-marker",
        "block-comment-shape-in-template",
        "line-comment-shape-in-nested-template",
        "real-comment-after-template",
        "real-comment-after-regexp",
        "real-comment-after-standalone-regexp",
        "real-comment-after-arrow-regexp",
        "line-comment-after-cr",
        "block-comment-with-cr",
        "block-comment-after-continued-division",
        "line-separator-in-double-quoted-text",
        "paragraph-separator-in-single-quoted-text",
        "template-interpolation-with-object-literal",
    ],
)
def test_the_lane_runs_a_spec_only_when_every_declaration_names_a_served_mode(source: str, *, runs: bool) -> None:
    assert SpecModes.from_table(TABLE).lane_runs(source) is runs


@pytest.mark.timeout(5)
def test_an_adversarial_declaration_line_is_read_at_once() -> None:
    line = " * @runs-on " + "a" * 40 + "!" + " local," * 100_000

    assert SpecModes.from_table(TABLE).lane_runs(f"/**\n{line}\n */")


@pytest.mark.parametrize(
    "table",
    [
        {"served": ["dev"]},
        {"marker": "", "served": ["dev"]},
        {"marker": "@runs-on local", "served": ["dev"]},
        {"marker": 7, "served": ["dev"]},
        {"marker": "@runs-on"},
        {"marker": "@runs-on", "served": []},
        {"marker": "@runs-on", "served": ["local"]},
        {"marker": "@runs-on", "served": "dev"},
        {"marker": "@runs-on", "served": [{"dev": 1}]},
        "@runs-on",
        ["dev"],
    ],
    ids=[
        "no-marker",
        "empty-marker",
        "marker-of-two-words",
        "marker-not-text",
        "no-served",
        "nothing-served",
        "served-off-the-lane",
        "served-not-a-list",
        "served-not-names",
        "table-is-text",
        "table-is-a-list",
    ],
)
def test_a_table_the_rule_cannot_be_read_from_is_refused(table: object) -> None:
    with pytest.raises(SpecModesError):
        SpecModes.from_table(table)


@pytest.mark.django_db
class TestTheSuiteDeclaresTheRule:
    def test_no_suite_declaring_modes_leaves_no_rule(self, control_store: ControlStore) -> None:
        control_store.set_setting("e2e_repos", {"example-client": {"url": "u", "branch": "main"}})

        assert SpecModes.declared() is None

    def test_the_one_suite_declaring_modes_gives_the_rule(self, control_store: ControlStore) -> None:
        control_store.set_setting("e2e_repos", {"example-client": {"url": "u", "branch": "main", "modes": TABLE}})

        declared = SpecModes.declared()

        assert declared is not None
        assert declared.served == frozenset({"dev", "qa"})

    def test_two_suites_declaring_modes_are_refused(self, control_store: ControlStore) -> None:
        suite = {"url": "u", "branch": "main", "modes": TABLE}
        control_store.set_setting("e2e_repos", {"example-client": suite, "example-online": suite})

        with pytest.raises(SpecModesError, match="example-client, example-online"):
            SpecModes.declared()
