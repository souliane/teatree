import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from types import MappingProxyType

import pytest
import yaml
from gunicorn.config import KNOWN_SETTINGS, Config
from packaging.requirements import Requirement
from packaging.version import Version

from teatree import deploy_roles
from teatree.cli.doctor.checks_resources import _resolve_agent_role
from teatree.deploy_layout import BASE_DOCKERFILE, ENTRYPOINT, GUNICORN_CONTROL_DIR, KUBERNETES_DIR
from teatree.deploy_roles import (
    AGENT_ROLE,
    CONTROL_SOCKET_FLAG,
    GUNICORN_CONTROL_SOCKETS,
    KUBERNETES_HOST_VARIABLE,
    NO_CONTROL_SOCKET_FLAG,
    ROLE_NEEDS,
    ROLE_SETTING,
    Role,
    RoleNeeds,
    agent_run_refusal,
    gunicorn_control_flag,
    in_control_plane,
    in_process_agent_refusal,
)
from teatree.setting_prefix import RETIRED_PREFIX
from tests._ci_workflows import REPO_ROOT, tracked_files
from tests.conformance._declared_dependencies import declared_dependencies

#: The role variable's former second name, spelled in two parts so this file is not a hit of its own scan.
FORMER_NAME = "TEATREE" + "_ROLE"


@pytest.fixture
def every_program_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for needs in ROLE_NEEDS.values():
        for program in needs.programs:
            (tmp_path / program).write_text("#!/bin/sh\n")
            (tmp_path / program).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.usefixtures("every_program_on_path")
def test_the_entrypoint_check_accepts_every_role_the_image_serves(role: Role) -> None:
    assert deploy_roles.main(["check", role]) == 0


def test_a_role_whose_program_the_image_lacks_does_not_start_and_names_it(
    every_program_on_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (every_program_on_path / "squid").unlink()

    assert deploy_roles.main(["check", Role.EGRESS_PROXY]) == deploy_roles.EX_UNAVAILABLE
    assert "the egress-proxy role cannot start: this image lacks program squid" in capsys.readouterr().err
    assert deploy_roles.main(["check", Role.MCP]) == 0


@pytest.mark.usefixtures("every_program_on_path")
def test_a_role_whose_module_the_image_lacks_does_not_start_and_names_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lacking = RoleNeeds(("teatree.no_such_module", "no_such_package.sub"), ("t3",))
    monkeypatch.setattr(deploy_roles, "ROLE_NEEDS", MappingProxyType({**ROLE_NEEDS, Role.MCP: lacking}))

    assert deploy_roles.main(["check", Role.MCP]) == deploy_roles.EX_UNAVAILABLE
    assert "lacks module teatree.no_such_module, module no_such_package.sub" in capsys.readouterr().err


def _arm_text(entrypoint: str, role: Role) -> str:
    arm = re.search(rf"^{re.escape(role)}\)\s*$(.*?)^    ;;", entrypoint, flags=re.MULTILINE | re.DOTALL)
    text = arm.group(1) if arm else ""
    called = set(re.findall(r"^\s+(\w+)\s*$", text, flags=re.MULTILINE))
    bodies = (re.search(rf"^{name}\(\) \{{(.*?)^\}}", entrypoint, flags=re.MULTILINE | re.DOTALL) for name in called)
    return text + "".join(body.group(1) for body in bodies if body)


def _started(arm: str) -> set[str]:
    started = {f"module {name}" for name in re.findall(r"exec python -P -m (\S+)", arm)}
    started |= {f"module {name}" for name in re.findall(r"([\w.]+):application", arm)}
    return started | {f"program {name}" for name in re.findall(r"exec (?!python )([a-z][\w-]*)", arm)}


@pytest.mark.parametrize("role", list(Role))
def test_every_module_and_program_a_role_starts_is_checked_before_it_starts(role: Role) -> None:
    started = _started(_arm_text((REPO_ROOT / ENTRYPOINT).read_text(encoding="utf-8"), role))
    needs = ROLE_NEEDS[role]

    assert started <= {f"module {name}" for name in needs.modules} | {f"program {name}" for name in needs.programs}


def test_the_role_check_pin_sees_what_an_arm_starts_through_a_function() -> None:
    script = (
        "worker)\n    worker_role\n    ;;\n"
        "worker_role() {\n    exec 3<>/dev/null\n    exec t3 worker run\n}\n"
        "admin)\n    exec python -P -m gunicorn app.wsgi:application\n    ;;\n"
    )

    assert _started(_arm_text(script, Role.WORKER)) == {"program t3"}
    assert _started(_arm_text(script, Role.ADMIN)) == {"module gunicorn", "module app.wsgi"}


@pytest.mark.parametrize("name", ["", "watchdog", "agent-slot", "Worker", "worker "])
def test_the_entrypoint_check_refuses_a_name_that_is_no_role(name: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert deploy_roles.main(["check", name]) == deploy_roles.EX_USAGE
    assert ROLE_SETTING in capsys.readouterr().err


def test_the_entrypoint_check_needs_one_role(capsys: pytest.CaptureFixture[str]) -> None:
    assert deploy_roles.main(["check"]) == deploy_roles.EX_BAD_CALL
    assert "usage" in capsys.readouterr().err


@pytest.mark.parametrize("role", ["", " ", AGENT_ROLE])
def test_agent_runs_start_in_the_worker_and_where_no_role_is_set(role: str) -> None:
    assert agent_run_refusal({ROLE_SETTING: role}) == ""
    assert agent_run_refusal({}) == ""


@pytest.mark.parametrize("role", sorted(set(Role) - {AGENT_ROLE}))
def test_every_other_role_refuses_an_agent_run_and_names_itself(role: Role) -> None:
    refusal = agent_run_refusal({ROLE_SETTING: role})

    assert role in refusal
    assert AGENT_ROLE in refusal


#: What Kubernetes sets in every pod, the run pods included.
IN_A_POD = {KUBERNETES_HOST_VARIABLE: "10.0.0.1"}


@pytest.mark.parametrize("role", sorted(set(Role) - {Role.AGENT_RUN}))
def test_every_cluster_role_but_the_run_pod_is_the_control_plane_and_starts_no_agent_itself(role: Role) -> None:
    env = {**IN_A_POD, ROLE_SETTING: role}

    assert in_control_plane(env)
    assert in_process_agent_refusal("the lane", env).startswith("the lane would run an agent in this container")


@pytest.mark.parametrize(
    "env",
    [
        {**IN_A_POD, ROLE_SETTING: Role.AGENT_RUN},
        IN_A_POD,
        {**IN_A_POD, ROLE_SETTING: " "},
        {ROLE_SETTING: Role.ADMIN},
        {},
    ],
    ids=["a-run-pod", "a-pod-of-no-role", "a-blank-role", "a-role-outside-a-cluster", "a-clone"],
)
def test_a_run_pod_and_every_process_outside_a_cluster_role_are_not_the_control_plane(env: dict[str, str]) -> None:
    assert not in_control_plane(env)
    assert in_process_agent_refusal("the lane", env) == ""


@pytest.mark.parametrize("role", list(Role))
def test_the_doctor_reads_every_role_from_the_deployments_role_variable(
    role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ROLE_SETTING, role)

    assert _resolve_agent_role(None) == role


def test_the_doctor_reads_no_role_from_a_name_that_is_no_role(monkeypatch: pytest.MonkeyPatch) -> None:
    # Another stack's `*_ROLE` variable counts only when its value names a role of the image.
    monkeypatch.delenv(ROLE_SETTING, raising=False)
    monkeypatch.setenv("STACK_ROLE", "gardener")

    assert _resolve_agent_role(None) == ""


@pytest.mark.usefixtures("every_program_on_path")
def test_a_role_does_not_start_while_a_setting_keeps_a_retired_name_and_the_message_names_the_new_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(f"{RETIRED_PREFIX}CLONE_DIR", "/src")

    status = deploy_roles.main(["check", AGENT_ROLE])

    assert (status, f"{RETIRED_PREFIX}CLONE_DIR is now FACTORY_CLONE_DIR" in capsys.readouterr().err) == (
        deploy_roles.EX_USAGE,
        True,
    )


def test_the_role_has_one_variable_name_across_the_tree() -> None:
    named = [
        relative
        for relative in tracked_files()
        if (REPO_ROOT / relative).is_file()
        and FORMER_NAME in (REPO_ROOT / relative).read_text(encoding="utf-8", errors="ignore")
    ]

    assert named == []


def test_the_entrypoint_has_one_arm_per_role_and_no_other() -> None:
    entrypoint = (REPO_ROOT / ENTRYPOINT).read_text(encoding="utf-8")

    assert set(re.findall(r"^([a-z][a-z-]*)\)\s*$", entrypoint, flags=re.MULTILINE)) == {str(role) for role in Role}


def _mount_paths(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        if "mountPath" in node:
            yield node["mountPath"]
        for value in node.values():
            yield from _mount_paths(value)
    elif isinstance(node, list):
        for item in node:
            yield from _mount_paths(item)


def test_no_two_gunicorns_share_a_control_socket() -> None:
    sockets = [socket for socket in GUNICORN_CONTROL_SOCKETS.values() if socket is not None]

    assert len(set(sockets)) == len(sockets)
    assert {str(PurePosixPath(socket).parent) for socket in sockets} == {GUNICORN_CONTROL_DIR}


@pytest.mark.parametrize("role", list(GUNICORN_CONTROL_SOCKETS))
def test_gunicorn_reads_each_roles_control_flag_as_that_roles_socket(role: Role) -> None:
    parsed = vars(Config().parser().parse_args([gunicorn_control_flag(role)]))
    socket = GUNICORN_CONTROL_SOCKETS[role]
    expected = (None, True) if socket is None else (socket, None)

    assert (parsed["control_socket"], parsed["control_socket_disable"]) == expected


def test_the_control_flag_is_asked_only_for_a_role_started_under_gunicorn(capsys: pytest.CaptureFixture[str]) -> None:
    assert deploy_roles.main(["gunicorn-control", Role.ADMIN]) == 0
    assert capsys.readouterr().out == f"{gunicorn_control_flag(Role.ADMIN)}\n"
    assert deploy_roles.main(["gunicorn-control", Role.WORKER]) == deploy_roles.EX_USAGE


def _release_that_added(flag: str) -> Version:
    (setting,) = [setting for setting in KNOWN_SETTINGS if flag in (setting.cli or [])]
    added = re.search(r"versionadded::\s*([\d.]+)", setting.desc)
    assert added is not None, f"gunicorn's {setting.name} no longer names the release that added it"
    return Version(added.group(1))


def test_the_declared_gunicorn_floor_has_every_control_setting_the_image_starts_with() -> None:
    (floor,) = [
        Version(bound.version)
        for bound in Requirement(declared_dependencies()["gunicorn"]).specifier
        if bound.operator == ">="
    ]
    flags = {gunicorn_control_flag(role).split("=")[0] for role in GUNICORN_CONTROL_SOCKETS}

    assert {flag: added for flag in flags if (added := _release_that_added(flag)) > floor} == {}


def test_every_gunicorn_the_entrypoint_starts_takes_its_control_flag_from_the_one_home() -> None:
    entrypoint = (REPO_ROOT / ENTRYPOINT).read_text(encoding="utf-8")

    assert entrypoint.count("-m gunicorn ") == len(GUNICORN_CONTROL_SOCKETS)
    assert entrypoint.count('-m teatree.deploy_roles gunicorn-control "$ROLE"') == len(GUNICORN_CONTROL_SOCKETS)
    assert CONTROL_SOCKET_FLAG not in entrypoint
    assert NO_CONTROL_SOCKET_FLAG not in entrypoint


def test_no_container_mounts_a_volume_over_the_control_socket_folder() -> None:
    control = PurePosixPath(GUNICORN_CONTROL_DIR)
    mounts = {
        PurePosixPath(mount)
        for path in (REPO_ROOT / KUBERNETES_DIR).rglob("*.yaml")
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8"))
        for mount in _mount_paths(document)
    }

    assert [mount for mount in mounts if control.is_relative_to(mount) or mount.is_relative_to(control)] == []


def test_the_base_image_makes_the_control_socket_folder_its_users_own() -> None:
    dockerfile = (REPO_ROOT / BASE_DOCKERFILE).read_text(encoding="utf-8")
    made = re.search(
        r"^RUN mkdir -p (.*?) && \\\n\s*chown -R factory:factory (.*?)\n\n", dockerfile, re.DOTALL | re.MULTILINE
    )

    assert made is not None
    assert GUNICORN_CONTROL_DIR in made.group(1).split()
    assert GUNICORN_CONTROL_DIR in made.group(2).split()
