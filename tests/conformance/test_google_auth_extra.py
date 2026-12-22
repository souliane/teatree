import os
import re
import shlex
import subprocess
import sys
import textwrap
import tomllib
from dataclasses import dataclass, replace
from itertools import pairwise, takewhile

from packaging.requirements import Requirement

from teatree.agents.shell_wrapper import program_argv
from teatree.deploy_layout import IMAGE_DOCKERFILES
from teatree.session_guard.shell_segments import parsed_commands
from tests._ci_workflows import dockerfile_stages
from tests.conformance._declared_dependencies import PYPROJECT, declared_dependencies
from tests.conformance._src_tree import REPO_ROOT

_IMAGE_VENV = "/opt/factory/venv"
_TARGET = "UV_PROJECT_ENVIRONMENT"
_COPIED_VENV = re.compile(rf"(?i:COPY) --from=(\S+)(?: --\S+)* {_IMAGE_VENV}/? {_IMAGE_VENV}/?")
_RUN_FLAGS = re.compile(r"(?:--\S+\s+)*")


@dataclass(frozen=True, slots=True)
class _Venv:
    installed: bool = False
    target: str | None = None


def _env_assignments(arguments: str) -> dict[str, str]:
    tokens = shlex.split(arguments)
    if all("=" in token for token in tokens):
        return dict(token.partition("=")[::2] for token in tokens)
    return {tokens[0]: " ".join(tokens[1:])}


def _leading_assignments(command: list[str]) -> dict[str, str]:
    return dict(token.partition("=")[::2] for token in takewhile(lambda token: "=" in token, command))


def _after_sync(installed: bool, argv: list[str]) -> bool:
    if ("--extra", "google") in pairwise(argv) or "--all-extras" in argv:
        return True
    return installed and "--inexact" in argv


def _after_stage(instructions: str, by_ref: dict[str, _Venv], venv: _Venv) -> _Venv:
    for line in instructions.splitlines():
        instruction = line.strip()
        keyword = instruction.partition(" ")[0].upper()
        if copy := _COPIED_VENV.fullmatch(instruction):
            venv = replace(venv, installed=venv.installed or by_ref.get(copy[1].lower(), _Venv()).installed)
        elif keyword == "ENV" and _TARGET in (assigned := _env_assignments(instruction[4:])):
            venv = replace(venv, target=assigned[_TARGET])
        elif keyword == "RUN":
            for command in parsed_commands(_RUN_FLAGS.sub("", instruction[4:], count=1)) or []:
                target = _leading_assignments(command).get(_TARGET, venv.target)
                if target == _IMAGE_VENV and (argv := program_argv(command))[:2] == ["uv", "sync"]:
                    venv = replace(venv, installed=_after_sync(venv.installed, argv))
    return venv


def _installs_google_extra(dockerfile: str) -> bool:
    by_name: dict[str, _Venv] = {}
    by_ref: dict[str, _Venv] = {}
    venv = _Venv()
    for index, stage in enumerate(dockerfile_stages(dockerfile.replace("\\\n", " "))):
        venv = _after_stage(stage.instructions, by_ref, by_name.get(stage.base.lower(), _Venv()))
        by_ref[str(index)] = venv
        if stage.name is not None:
            by_name[stage.name.lower()] = by_ref[stage.name.lower()] = venv
    return venv.installed


def test_only_the_google_extra_pulls_in_the_google_sdk_for_the_writer() -> None:
    assert "google-auth" not in declared_dependencies()
    extras = tomllib.loads(PYPROJECT.read_text())["project"]["optional-dependencies"]
    sdk = next(req for spec in extras["google"] if (req := Requirement(spec)).name == "google-auth")
    assert "requests" in sdk.extras
    assert any(bound.operator == "<" for bound in sdk.specifier)
    for dockerfile in IMAGE_DOCKERFILES:
        assert _installs_google_extra((REPO_ROOT / dockerfile).read_text()), dockerfile


def test_a_comment_or_another_command_cannot_supply_the_image_extra() -> None:
    sync = f"UV_PROJECT_ENVIRONMENT={_IMAGE_VENV} uv sync --frozen"
    stage = f"FROM ubuntu AS runtime\nRUN {sync}"
    assert not _installs_google_extra(f"{stage}\n# RUN {sync} --extra google\n")
    assert not _installs_google_extra(f"{stage} && echo --extra google\n")
    assert not _installs_google_extra(f"{stage} && echo '; {sync} --extra google'\n")


def test_an_unused_stage_cannot_supply_the_image_extra() -> None:
    dockerfile = """\
FROM ubuntu AS discarded
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen --extra google
FROM ubuntu AS pyenv
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen
FROM ubuntu AS runtime
COPY --from=pyenv /opt/factory/venv /opt/factory/venv
"""
    assert not _installs_google_extra(dockerfile)
    assert _installs_google_extra(dockerfile.replace("uv sync --frozen\n", "uv sync --frozen --extra google\n"))


def test_the_runtime_sync_takes_precedence_after_copying_the_venv() -> None:
    dockerfile = """\
FROM ubuntu AS pyenv
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen --extra google
FROM ubuntu AS runtime
COPY --from=pyenv /opt/factory/venv /opt/factory/venv
"""
    assert _installs_google_extra(dockerfile)
    assert not _installs_google_extra(dockerfile + "RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen\n")


def test_the_unnamed_final_stage_selects_its_own_base() -> None:
    dockerfile = """\
FROM ubuntu AS bare
FROM bare AS with_google
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen --extra google
"""
    assert _installs_google_extra(dockerfile + "FROM with_google\n")
    assert not _installs_google_extra(dockerfile + "FROM bare\n")


def test_a_sync_into_the_venv_the_stage_environment_names_counts() -> None:
    dockerfile = """\
FROM ubuntu AS pyenv
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen --extra google
FROM pyenv AS runtime
ENV UV_PROJECT_ENVIRONMENT=/opt/factory/venv
"""
    elsewhere = dockerfile.replace(
        "ENV UV_PROJECT_ENVIRONMENT=/opt/factory/venv", "ENV UV_PROJECT_ENVIRONMENT /tmp/venv"
    )

    assert _installs_google_extra(dockerfile)
    assert not _installs_google_extra(dockerfile + "RUN uv sync --frozen\n")
    assert not _installs_google_extra(dockerfile + "RUN --mount=type=cache,target=/tmp/uv uv sync --frozen\n")
    assert _installs_google_extra(dockerfile + "RUN uv sync --frozen --inexact\n")
    assert _installs_google_extra(elsewhere + "RUN uv sync --frozen\n")


def test_a_later_venv_copy_merges_into_the_one_already_there() -> None:
    dockerfile = """\
FROM ubuntu AS with_google
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen --extra google
FROM ubuntu AS without_google
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen
FROM ubuntu AS runtime
COPY --from=with_google /opt/factory/venv /opt/factory/venv
COPY --from=without_google /opt/factory/venv /opt/factory/venv
"""
    assert _installs_google_extra(dockerfile)
    assert not _installs_google_extra(dockerfile.replace("COPY --from=with_google", "COPY --from=without_google"))


def test_a_numbered_stage_is_copied_from_but_never_inherited_from() -> None:
    dockerfile = """\
FROM ubuntu
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen --extra google
FROM ubuntu AS runtime
"""
    assert _installs_google_extra(dockerfile + "COPY --from=0 /opt/factory/venv /opt/factory/venv\n")
    assert not _installs_google_extra(dockerfile + "FROM 0\n")


def test_a_from_line_inside_a_heredoc_starts_no_stage() -> None:
    dockerfile = """\
FROM ubuntu AS with_google
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv uv sync --frozen --extra google
FROM ubuntu AS runtime
"""
    assert not _installs_google_extra(dockerfile + "COPY <<EOF /etc/notes\nFROM with_google\nEOF\n")
    assert not _installs_google_extra(dockerfile + "RUN <<-'NOTE' cat\n\tFROM with_google\n\tNOTE\n")
    assert _installs_google_extra(dockerfile + "COPY <<EOF /etc/notes\nnothing\nEOF\nFROM with_google\n")


def test_core_sign_in_and_cluster_writer_start_without_google_auth() -> None:
    program = """
        import sys
        sys.modules["google.auth"] = None

        import django
        django.setup()
        from teatree.mcp.sign_in import oidc, verifier_from_environment
        from teatree.secret_writer.backends import Backend, KubernetesSecretStore

        verifier = verifier_from_environment({oidc.ISSUER_ENV: "https://issuer.example.com", oidc.AUDIENCE_ENV: "test"})
        assert isinstance(verifier, oidc.OidcVerifier)
        assert isinstance(Backend.configured({}).store(), KubernetesSecretStore)
        try:
            Backend.GOOGLE.store(google_account="writer@example-project.iam.gserviceaccount.com")
        except ValueError as exc:
            assert "teatree[google]" in str(exc)
        else:
            raise AssertionError("Google store started without its SDK")
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(program)],
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.django_settings"},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
