import ast
import posixpath
from pathlib import Path

import pytest

from teatree.deploy_roles import KUBERNETES_HOST_VARIABLE, ROLE_SETTING, Role
from teatree.utils.host_os import container_status, running_in_a_container


def test_a_container_marker_makes_the_process_a_container(tmp_path: Path) -> None:
    marker = tmp_path / "container"
    marker.touch()
    assert running_in_a_container((marker,), env={}, proc_root=tmp_path)
    assert container_status((tmp_path / "absent",), env={}, proc_root=tmp_path) is None


def test_kubernetes_identifies_a_pod_without_marker_files(tmp_path: Path) -> None:
    assert running_in_a_container((), env={KUBERNETES_HOST_VARIABLE: "10.0.0.1"}, proc_root=tmp_path)


def test_factory_role_identifies_the_runtime_without_marker_files(tmp_path: Path) -> None:
    assert running_in_a_container((), env={ROLE_SETTING: Role.WORKER}, proc_root=tmp_path)


@pytest.mark.parametrize(
    ("cgroup", "expected"),
    [("0::/system.slice/containerd.service", True), ("0::/user.slice/user-1000.slice", None)],
)
def test_cgroup_can_confirm_a_container_without_markers(tmp_path: Path, cgroup: str, *, expected: bool | None) -> None:
    (tmp_path / "1").mkdir()
    (tmp_path / "1/cgroup").write_text(cgroup, encoding="utf-8")
    assert container_status((), env={}, proc_root=tmp_path) is expected


def test_initial_pid_namespace_proves_host_visibility_when_cgroup_cannot_be_read(tmp_path: Path) -> None:
    (tmp_path / "self/ns").mkdir(parents=True)
    (tmp_path / "self/ns/pid").symlink_to("pid:[4026531836]")

    assert container_status((), env={}, proc_root=tmp_path) is False


def _spelling(node: ast.AST) -> str:
    match node:
        case ast.Constant(value=str(value)):
            return value
        case ast.BinOp(left=left, op=ast.Add(), right=right):
            return _spelling(left) + _spelling(right)
        case ast.BinOp(left=left, op=ast.Div(), right=right):
            return posixpath.join(_spelling(left), _spelling(right))
        case ast.Call(func=ast.Name(id="Path") | ast.Attribute(attr="Path"), args=args):
            return posixpath.join("", *map(_spelling, args))
        case ast.Call(func=ast.Attribute(value=base, attr="joinpath"), args=args):
            return posixpath.join(_spelling(base), *map(_spelling, args))
        case _:
            return "{expr}"


def _duplicate_signal_readers(root: Path) -> list[Path]:
    owners = dict.fromkeys(("/.dockerenv", "/run/.containerenv", "/1/cgroup", "/ns/pid"), root / "utils" / "host_os.py")
    owners[KUBERNETES_HOST_VARIABLE] = root / "deploy_roles.py"
    readers: list[Path] = []
    for path in root.rglob("*.py"):
        forbidden = [signal for signal, owner in owners.items() if owner != path]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        spellings = (f"/{_spelling(node)}" for node in ast.walk(tree) if isinstance(node, ast.expr))
        if any(signal in spelling for spelling in spellings for signal in forbidden):
            readers.append(path.relative_to(root))
    return readers


def test_container_signals_have_one_home() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "teatree"
    assert (root / "utils" / "host_os.py").is_file()
    assert (root / "deploy_roles.py").is_file()
    readers = _duplicate_signal_readers(root)
    assert not readers, f"production modules duplicate container signals: {readers}"


@pytest.mark.parametrize(
    "probe",
    [
        'Path("/") / ".dockerenv"',
        'Path("/run", ".containerenv")',
        'proc_root / "1" / "cgroup"',
        'proc_root.joinpath("1", "cgroup")',
        '(pid_dir / "ns" / "pid").readlink()',
        'os.getenv("KUBERNETES_" "SERVICE_HOST")',
        'os.getenv("KUBERNETES_SERVICE_HOST")',
        'os.getenv("KUBERNETES_" + "SERVICE_HOST")',
        'run("test -f /.dockerenv")',
    ],
)
def test_a_second_container_signal_reader_is_reported(tmp_path: Path, probe: str) -> None:
    reader = tmp_path / "reader.py"
    reader.write_text(probe, encoding="utf-8")
    assert _duplicate_signal_readers(tmp_path) == [Path(reader.name)]
