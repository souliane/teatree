# test-path: cross-cutting
"""``statusline.txt``'s Django RENDERER and the shell CONSUMER agree.

The statusline is a cross-tier artifact of this shape,
with two resolvers:

* :mod:`teatree.loop.statusline_render` writes the zones file under Django.
* ``hooks/scripts/statusline.sh`` parses it back with shell builtins and awk,
    with no Python at all, and composes it with the loop-owner badge it reads
    out of the registry :mod:`hooks.scripts.hook_router` writes.
Every one of the tests that names the file imports only ``teatree.*``, so the
render side is pinned in great detail while the contract the shell actually
parses — which line is the loop line, what an ANSI-wrapped line looks like,
where the file lives — is pinned nowhere. That is the surface where a working
render and a refusing render look identical to the consumer.

This lane feeds real renderer output to the real shell and asserts the chips
survive.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hooks.scripts import loop_registry_path
from scripts.hooks import generate_defaults_toml as defaults_generator
from teatree.config.cold_defaults import DEFAULTS_TOML
from teatree.loop.admit_budget import meta_path
from teatree.loop.statusline_render import StatuslineEntry, StatuslineZones, default_path, render
from teatree.loop.statusline_staleness import staleness_banner_for
from tests._loop_registry import write_loop_registry
from tests._test_home import home_under

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "hooks" / "scripts" / "statusline.sh"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;[^\x1b]*\x1b\\")

_SESSION = "parity-session"


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _run_shell(
    sandbox: Path,
    *,
    statusline_file: Path | None = None,
    session_id: str = _SESSION,
    engaged: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run the real consumer over a hermetic HOME/XDG sandbox."""
    state_dir = sandbox / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    marker = state_dir / f"{session_id}.teatree-active"
    if engaged:
        marker.touch()
    else:
        marker.unlink(missing_ok=True)

    env = os.environ.copy()
    env["HOME"] = str(sandbox / "home")
    env["XDG_DATA_HOME"] = str(sandbox / "xdg")
    env["COLUMNS"] = "1000"
    # Parity is about CONTENT surviving the shell, not about latency: pin the
    # enriched-tail deadline wide open so a busy CI box never drops the tail and
    # turns "the renderer's line reached the output" into a flake.
    env["FACTORY_STATUSLINE_BUDGET"] = "30"
    env["FACTORY_CLAUDE_STATUSLINE_STATE_DIR"] = str(state_dir)
    env["CLAUDE_CONFIG_DIR"] = str(state_dir)
    env["CLAUDE_TASKS_DIR"] = str(state_dir / "_tasks")
    env["T3_LOOP_REGISTRY_DIR"] = str(sandbox / "registry")
    env.pop("FACTORY_STATUSLINE_FILE", None)
    if statusline_file is not None:
        env["FACTORY_STATUSLINE_FILE"] = str(statusline_file)

    return subprocess.run(
        [str(_SCRIPT)],
        input=json.dumps({"session_id": session_id, "model": {"display_name": "Claude Opus"}}),
        capture_output=True,
        text=True,
        env=env,
        check=False,
        cwd=_REPO_ROOT,
    )


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One HOME/XDG sandbox that BOTH tiers resolve their paths from."""
    home_under(tmp_path)
    (tmp_path / "xdg").mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path / "registry"))
    return tmp_path


def _claim_loop_owner(session_id: str = _SESSION, pid: int = 4242) -> None:
    """Claim the tick-owner slot through the hook tier that owns the registry."""
    write_loop_registry({loop_registry_path.OWNER_LOOP: {"session_id": session_id, "pid": pid}})


class TestRenderedZonesSurviveTheShell:
    """Every chip the renderer emits reaches the consumer's output."""

    @pytest.mark.parametrize("colorize", [True, False])
    def test_every_rendered_line_reaches_the_output(self, sandbox: Path, *, colorize: bool) -> None:
        zones = StatuslineZones(
            anchors=["[acme] anchor chip"],
            action_needed=["[acme] action chip"],
            in_flight=["[acme] in-flight chip"],
        )
        target = sandbox / "zones" / "statusline.txt"
        target.parent.mkdir(exist_ok=True)
        render(zones, target=target, colorize=colorize)

        result = _run_shell(sandbox, statusline_file=target)

        assert result.returncode == 0, result.stderr
        plain = _strip_ansi(result.stdout)
        for chip in ("[acme] anchor chip", "[acme] action chip", "[acme] in-flight chip"):
            assert chip in plain, plain

    def test_a_hyperlinked_entry_keeps_its_text_through_the_shell(self, sandbox: Path) -> None:
        # ``StatuslineEntry`` renders as an OSC 8 hyperlink. The shell's width cap
        # walks escape sequences by hand; a mismatch there eats the visible text.
        zones = StatuslineZones(anchors=[StatuslineEntry("[acme] PR !42 needs review", "https://example.com/pr/42")])
        target = sandbox / "zones" / "statusline.txt"
        target.parent.mkdir(exist_ok=True)
        render(zones, target=target, colorize=True)

        result = _run_shell(sandbox, statusline_file=target)

        assert result.returncode == 0, result.stderr
        assert "[acme] PR !42 needs review" in _strip_ansi(result.stdout)

    def test_the_shell_reads_the_renderers_default_path(self, sandbox: Path) -> None:
        # Neither tier is told where the file is: the renderer resolves
        # ``default_path()`` and the shell resolves its own default, from the same
        # ``XDG_DATA_HOME``. A drift in either makes the statusline silently blank.
        render(StatuslineZones(anchors=["[acme] default-path chip"]), colorize=False)
        assert default_path() == sandbox / "xdg" / "teatree" / "statusline.txt"

        result = _run_shell(sandbox, statusline_file=None)

        assert result.returncode == 0, result.stderr
        assert "[acme] default-path chip" in _strip_ansi(result.stdout)


class TestTickMetaFreshnessParity:
    """The shell reads the ``tick-meta.json`` the Django tier names and calls the same render stale."""

    @pytest.mark.parametrize(("age_seconds", "stale"), [(30, False), (6 * 3600, True)])
    def test_shell_and_python_agree_on_a_render_age(self, sandbox: Path, age_seconds: int, *, stale: bool) -> None:
        target = sandbox / "zones" / "statusline.txt"
        target.parent.mkdir(exist_ok=True)
        render(StatuslineZones(anchors=["[acme] anchor chip"]), target=target, colorize=False)
        meta_path(target).write_text(json.dumps({"cadence": 720, "rendered_at": int(time.time()) - age_seconds}))

        result = _run_shell(sandbox, statusline_file=target)

        assert result.returncode == 0, result.stderr
        assert bool(staleness_banner_for(target, cadence_seconds=720)) is stale
        assert ("statusline STALE" in _strip_ansi(result.stdout)) is stale

    @pytest.mark.parametrize(("real_age_seconds", "decoy_age_seconds"), [(6 * 3600, 30), (30, 6 * 3600)])
    def test_a_stem_named_sidecar_beside_the_target_is_ignored(
        self, sandbox: Path, real_age_seconds: int, decoy_age_seconds: int
    ) -> None:
        target = sandbox / "zones" / "statusline.txt"
        target.parent.mkdir(exist_ok=True)
        render(StatuslineZones(anchors=["[acme] anchor chip"]), target=target, colorize=False)
        now = int(time.time())
        meta_path(target).write_text(json.dumps({"cadence": 720, "rendered_at": now - real_age_seconds}))
        decoy = target.with_name(f"{target.stem}-meta.json")
        decoy.write_text(json.dumps({"cadence": 720, "rendered_at": now - decoy_age_seconds}))
        stale = real_age_seconds > decoy_age_seconds

        result = _run_shell(sandbox, statusline_file=target)

        assert result.returncode == 0, result.stderr
        assert bool(staleness_banner_for(target, cadence_seconds=720)) is stale
        assert ("statusline STALE" in _strip_ansi(result.stdout)) is stale


class TestLoopLineClassificationParity:
    """The shell's "is line 1 the loop line?" test matches what the renderer emits."""

    @pytest.mark.parametrize("colorize", [True, False])
    def test_an_unprefixed_first_line_is_treated_as_the_loop_line(self, sandbox: Path, *, colorize: bool) -> None:
        # The renderer gives the loop line no ``[overlay]`` prefix and (colorized)
        # wraps it in an SGR escape. The shell decides "line 1 is the loop line"
        # from exactly those two facts, and prepends the badge INTO that line.
        _claim_loop_owner()
        zones = StatuslineZones(anchors=["tick 5m · 2 loops", "[acme] anchor chip"])
        target = sandbox / "zones" / "statusline.txt"
        target.parent.mkdir(exist_ok=True)
        render(zones, target=target, colorize=colorize)

        result = _run_shell(sandbox, statusline_file=target)

        assert result.returncode == 0, result.stderr
        plain = _strip_ansi(result.stdout)
        loop_line = next(line for line in plain.splitlines() if "tick 5m · 2 loops" in line)
        assert "t3-master: you ✓" in loop_line, plain
        assert loop_line.index("t3-master:") < loop_line.index("tick 5m"), loop_line

    def test_an_overlay_prefixed_first_line_is_not_the_loop_line(self, sandbox: Path) -> None:
        # No loop live ⇒ every rendered line carries an ``[overlay]`` prefix, and the
        # badge must fall back to its own trailing line rather than corrupting an
        # anchor. The fallback is driven by awk's exit status, so a renderer that
        # stopped emitting the prefix would silently graft the badge onto an anchor.
        _claim_loop_owner()
        target = sandbox / "zones" / "statusline.txt"
        target.parent.mkdir(exist_ok=True)
        render(StatuslineZones(anchors=["[acme] anchor chip"]), target=target, colorize=True)

        result = _run_shell(sandbox, statusline_file=target)

        assert result.returncode == 0, result.stderr
        plain = _strip_ansi(result.stdout)
        anchor_line = next(line for line in plain.splitlines() if "[acme] anchor chip" in line)
        assert "t3-master:" not in anchor_line, plain
        assert "t3-master: you ✓" in plain, plain

    def test_a_foreign_owner_in_the_hook_registry_is_reported_as_foreign(self, sandbox: Path) -> None:
        _claim_loop_owner(session_id="someone-else-entirely", pid=os.getpid())
        target = sandbox / "zones" / "statusline.txt"
        target.parent.mkdir(exist_ok=True)
        render(StatuslineZones(anchors=["tick 5m"]), target=target, colorize=False)

        result = _run_shell(sandbox, statusline_file=target)

        assert result.returncode == 0, result.stderr
        plain = _strip_ansi(result.stdout)
        assert "t3-master: you ✓" not in plain, plain
        assert "someone-" in plain, plain

    def test_an_empty_render_is_distinguishable_from_a_refusing_one(self, sandbox: Path) -> None:
        # A render with nothing to say writes an EMPTY file; a session that never opted in
        # gets the one-line hint. The shell must not collapse the two into the same blank
        # bar — that ambiguity is the failure mode this lane exists to catch.
        target = sandbox / "zones" / "statusline.txt"
        target.parent.mkdir(exist_ok=True)
        render(StatuslineZones(), target=target, colorize=False)
        assert target.read_text(encoding="utf-8") == ""

        rendered_empty = _run_shell(sandbox, statusline_file=target)
        refused = _run_shell(sandbox, statusline_file=target, engaged=False)

        assert "model=Claude Opus" in _strip_ansi(rendered_empty.stdout)
        assert "model=Claude Opus" not in _strip_ansi(refused.stdout)
        assert "/t3:interactive" in refused.stdout


def test_the_consumer_and_its_dependencies_are_present() -> None:
    """Anti-vacuity: a missing script or ``jq`` would make every case above pass trivially."""
    assert _SCRIPT.is_file()
    assert shutil.which("jq"), "statusline.sh parses its stdin payload with jq"


def test_the_shell_uses_the_generated_cadence_when_the_sidecar_carries_none(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = sandbox / "statusline.sh"
    shutil.copy2(_SCRIPT, script)
    defaults_file = sandbox / "defaults.toml"
    shutil.copy2(DEFAULTS_TOML, defaults_file)
    monkeypatch.setattr(defaults_generator, "STATUSLINE_SH", script, raising=False)
    monkeypatch.setattr(defaults_generator, "DEFAULTS_TOML", defaults_file)
    monkeypatch.setattr(defaults_generator, "LOOP_CADENCE_SECONDS", 900)
    monkeypatch.setattr(defaults_generator.generated_doc_staging, "stage", lambda _path: None)
    monkeypatch.setattr(sys.modules[__name__], "_SCRIPT", script)
    assert defaults_generator.main(["--write"]) == 0
    target = sandbox / "statusline.txt"
    render(StatuslineZones(anchors=["[acme] cadence chip"]), target=target, colorize=False)
    rendered_age = 1500
    (sandbox / "tick-meta.json").write_text(json.dumps({"rendered_at": int(time.time()) - rendered_age}) + "\n")

    result = _run_shell(sandbox, statusline_file=target)

    assert result.returncode == 0, result.stderr
    assert "statusline STALE" not in _strip_ansi(result.stdout)


def test_committed_statusline_defaults_match_the_generated_block() -> None:
    committed = _SCRIPT.read_text(encoding="utf-8")
    assert defaults_generator.render_statusline_defaults(committed) == committed
