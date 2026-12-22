import ast
import re
from pathlib import Path

import pytest

from teatree.forge_writer.rules.git_commands import ALLOWED_SUBCOMMANDS
from teatree.utils import git_containment
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_containment.repository import Contained
from tests.conformance._src_tree import iter_all_parsed_modules, walk_nodes

_SRC = Path(__file__).resolve().parents[2] / "src"
_HOME = Path(git_containment.__file__).resolve().parent
_HOME_NAMES = frozenset({"FORCED", "NAMED_BY_THE_REPOSITORY", "READS_THE_CHECKOUTS_ATTRIBUTES"})
_ATTRIBUTE_SOURCE_VARIABLE = "GIT_ATTR_SOURCE"


def _modules() -> list[tuple[Path, ast.Module]]:
    return list(iter_all_parsed_modules(_SRC))


def _outside_the_home(path: Path) -> bool:
    return _HOME not in path.resolve().parents


def _module_level_names(tree: ast.Module) -> list[tuple[int, str]]:
    return [
        (node.lineno, target.id)
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    ]


def test_the_pinned_settings_and_the_attribute_readers_are_defined_only_in_the_containment_home() -> None:
    elsewhere = [
        f"{path.relative_to(_SRC)}:{line} {name}"
        for path, tree in _modules()
        if _outside_the_home(path)
        for line, name in _module_level_names(tree)
        if name in _HOME_NAMES
    ]
    assert elsewhere == []


def test_only_the_containment_home_decides_where_git_reads_attributes_from() -> None:
    spelled = [
        f"{path.relative_to(_SRC)}:{node.lineno}"
        for path, tree in _modules()
        if _outside_the_home(path)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Constant) and node.value == _ATTRIBUTE_SOURCE_VARIABLE
    ]
    assert spelled == []


def test_only_check_attr_reads_the_checkouts_own_attributes() -> None:
    assert {"check-attr"} == Contained.READS_THE_CHECKOUTS_ATTRIBUTES
    assert Contained.READS_THE_CHECKOUTS_ATTRIBUTES <= ALLOWED_SUBCOMMANDS
    assert _ATTRIBUTE_SOURCE_VARIABLE not in Contained.environment("check-attr")
    assert _ATTRIBUTE_SOURCE_VARIABLE in Contained.environment("status")


_CHOKEPOINT = (_SRC / "teatree" / "utils" / "run.py").resolve()
_PINNED_PAIR = re.compile(r"^(core\.hookspath|core\.fsmonitor|credential\.(.+\.)?helper)=", re.IGNORECASE)
#: Modules that may still spell a pair, and why: none of them decides what a checkout runs.
_PAIR_SPELLERS = {
    "teatree/utils/git_read_lane.py": "the read lane's own helper, which the home keeps after its reset",
}
_PROCESS_CALLS = {
    "subprocess": frozenset({"run", "Popen", "call", "check_call", "check_output"}),
    "os": frozenset(
        {"execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe", "posix_spawn", "posix_spawnp"}
    ),
}
#: Modules that start git themselves, and why the home does not apply.
_GIT_STARTERS = {
    "teatree/ticket_database/slot_test_db.py": "runs in a run pod (agent_sandbox.slot_tests): it holds no credential",
    "teatree/agent_sandbox/slot_jobs.py": "runs in a run pod, on that pod's own git: it holds no credential",
}


def _relative(path: Path) -> str:
    return path.resolve().relative_to(_SRC.resolve()).as_posix()


def _pair_spellings(modules: list[tuple[Path, ast.Module]]) -> list[str]:
    return [
        f"{_relative(path)}:{node.lineno}"
        for path, tree in modules
        if _outside_the_home(path) and _relative(path) not in _PAIR_SPELLERS
        for node in walk_nodes(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _PINNED_PAIR.match(node.value)
    ]


def _is_git_word(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and Path(node.value).name == "git"


def _git_literals(tree: ast.Module) -> set[str]:
    return {
        target.id
        for node in walk_nodes(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.List | ast.Tuple)
        and node.value.elts
        and _is_git_word(node.value.elts[0])
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _starts_git(call: ast.Call, named: set[str]) -> bool:
    func = call.func
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.attr in _PROCESS_CALLS.get(func.value.id, frozenset())
    ):
        return False
    arguments = [*call.args[: 2 if func.value.id == "os" else 1], *(k.value for k in call.keywords if k.arg == "args")]
    return any(
        _is_git_word(argument)
        or (isinstance(argument, ast.List | ast.Tuple) and argument.elts and _is_git_word(argument.elts[0]))
        or (isinstance(argument, ast.Name) and argument.id in named)
        for argument in arguments
    )


def _git_starts(modules: list[tuple[Path, ast.Module]]) -> list[str]:
    return [
        f"{_relative(path)}:{node.lineno}"
        for path, tree in modules
        if _outside_the_home(path) and path.resolve() != _CHOKEPOINT and _relative(path) not in _GIT_STARTERS
        for named in (_git_literals(tree),)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call) and _starts_git(node, named)
    ]


def test_no_module_outside_the_home_spells_a_hook_monitor_or_helper_pair() -> None:
    assert _pair_spellings(_modules()) == []


def test_no_module_outside_the_chokepoint_and_the_home_starts_git_itself() -> None:
    assert _git_starts(_modules()) == []


def test_every_exemption_still_names_a_module_that_needs_it() -> None:
    modules = dict(_modules())
    by_name = {_relative(path): tree for path, tree in modules.items()}
    for name in _GIT_STARTERS:
        named = _git_literals(by_name[name])
        assert any(isinstance(n, ast.Call) and _starts_git(n, named) for n in walk_nodes(by_name[name])), name
    for name in _PAIR_SPELLERS:
        spelled = [
            n.value for n in walk_nodes(by_name[name]) if isinstance(n, ast.Constant) and isinstance(n.value, str)
        ]
        assert any(_PINNED_PAIR.match(value) for value in spelled), name


@pytest.mark.parametrize(
    ("source", "starts", "spells"),
    [
        ('subprocess.run(["git", "status"])\n', [1], []),
        ('argv = ["/usr/bin/git", "fetch"]\nsubprocess.Popen(argv)\n', [2], []),
        ('os.execvp("git", ["git", "log"])\n', [1], []),
        ('subprocess.run(["glab", "api"])\n', [], []),
        ('run_checked(["git", "status"])\n', [], []),
        ('OPTIONS = ("-c", "core.hooksPath=/elsewhere")\n', [], [1]),
        ('PAIR = "credential.https://example.invalid.helper=x"\n', [], [1]),
        ('NOTE = "a git -c core.hooksPath=... silencer"\n', [], []),
    ],
    ids=[
        "subprocess-list",
        "named-argv",
        "exec",
        "other-program",
        "chokepoint-call",
        "hooks-pair",
        "url-helper-pair",
        "prose",
    ],
)
def test_the_walk_sees_a_second_git_start_or_pair(source: str, starts: list[int], spells: list[int]) -> None:
    stray = _SRC / "teatree" / "stray_for_the_walk.py"
    modules = [(stray, ast.parse(source))]

    assert _git_starts(modules) == [f"teatree/stray_for_the_walk.py:{line}" for line in starts]
    assert _pair_spellings(modules) == [f"teatree/stray_for_the_walk.py:{line}" for line in spells]


def _argv_literals(tree: ast.Module) -> list[ast.List | ast.Tuple]:
    """Each list or tuple handed to a call (directly, through ``Hooks.X.on``, or by a name the module passes)."""
    passed = {
        node.id
        for call in walk_nodes(tree)
        if isinstance(call, ast.Call)
        for node in [*call.args, *(keyword.value for keyword in call.keywords)]
        if isinstance(node, ast.Name)
    }
    found: list[ast.List | ast.Tuple] = []
    for node in walk_nodes(tree):
        if isinstance(node, ast.Call):
            for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
                said = isinstance(argument, ast.Call) and isinstance(argument.func, ast.Attribute)
                inner = argument.args[0] if said and argument.func.attr == "on" and argument.args else argument
                if isinstance(inner, ast.List | ast.Tuple):
                    found.append(inner)
        elif (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.List | ast.Tuple)
            and any(isinstance(target, ast.Name) and target.id in passed for target in node.targets)
        ):
            found.append(node.value)
    return found


def _words(literal: ast.List | ast.Tuple) -> list[str | None]:
    return [e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None for e in literal.elts]


_COMMIT_VERBS = frozenset({"commit", "merge", "pull"})
#: A merge or pull with one of these makes no commit: it ends a merge, or may only fast-forward.
_NO_COMMIT_WORDS = frozenset({"--abort", "--quit", "--ff-only"})
_GATED_WRITE = "teatree/utils/git_containment/gated_write.py"
#: Modules that may still make a commit or merge themselves, and why the one home does not apply.
_COMMIT_MAKERS = {
    "teatree/core/push/fast_push.py": "commits after its own gates and says so with Hooks.RAN_ELSEWHERE",
    "teatree/eval/git_fixture.py": "builds invented repositories with no hooks for an eval scenario",
}


def _commit_verb(words: list[str | None]) -> str | None:
    index = 1 if words and words[0] is not None and Path(words[0]).name == "git" else 0
    while index < len(words) and words[index] in {"-C", "-c"}:
        index += 2
    verb = words[index] if index < len(words) else None
    return verb if verb in _COMMIT_VERBS and not _NO_COMMIT_WORDS & set(words[index:]) else None


def _commit_makers(modules: list[tuple[Path, ast.Module]]) -> list[str]:
    return [
        f"{_relative(path)}:{literal.lineno}"
        for path, tree in modules
        if _relative(path) != _GATED_WRITE and _relative(path) not in _COMMIT_MAKERS
        for literal in _argv_literals(tree)
        if _commit_verb(_words(literal)) is not None
    ]


def _record_sayers(modules: list[tuple[Path, ast.Module]]) -> set[str]:
    return {
        f"{_relative(path)}::{function.name}"
        for path, tree in modules
        if _outside_the_home(path)
        for function in walk_nodes(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Attribute)
        and node.attr == Hooks.RECORD_ONLY.name
        and isinstance(node.value, ast.Name)
        and node.value.id == Hooks.__name__
    }


def test_a_commit_or_a_merge_is_made_only_through_the_one_home_that_gates_it() -> None:
    assert _commit_makers(_modules()) == []


def test_every_commit_maker_exemption_still_names_a_module_that_makes_one() -> None:
    modules = {_relative(path): tree for path, tree in _modules()}
    for name in _COMMIT_MAKERS:
        assert any(_commit_verb(_words(literal)) for literal in _argv_literals(modules[name])), name


def test_only_the_claim_record_says_a_push_changes_no_file_and_it_checks_so_first() -> None:
    assert _record_sayers(_modules()) == {"teatree/core/fleet/claim.py::_record"}


@pytest.mark.parametrize(
    ("source", "makes"),
    [
        ('run(["git", "-C", repo, "commit", "-m", "x"])\n', [1]),
        ('cmd = ["git", "merge", "--no-edit", "side"]\nrun_checked(Hooks.RAN_ELSEWHERE.on(cmd))\n', [1]),
        ('git_run.run_with_status(repo=r, args=["merge", "--no-ff", "-m", m, b])\n', [1]),
        ('git_run.run(repo=r, args=["merge", "--abort"])\n', []),
        ('git_run.run(repo=r, args=["pull", "--ff-only"])\n', []),
        ('HELP = ("merge", "the keystone transition")\n', []),
        ('run(["git", "commit-tree", tree, "-p", root])\n', []),
    ],
    ids=["commit", "named-merge-said", "keyword-merge", "merge-abort", "ff-only-pull", "help-text", "commit-tree"],
)
def test_the_walk_sees_a_second_commit_or_merge_maker(source: str, makes: list[int]) -> None:
    stray = _SRC / "teatree" / "stray_for_the_walk.py"

    assert _commit_makers([(stray, ast.parse(source))]) == [f"teatree/stray_for_the_walk.py:{line}" for line in makes]
