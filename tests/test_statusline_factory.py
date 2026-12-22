# test-path: cross-cutting — pins hooks/scripts/statusline_factory.sh and mcp_sign_in_header.sh through statusline.sh.
"""The status line shows the factory's figures: a per-user cache read at render time, refreshed in the background.

Every test runs the real scripts as subprocesses on a bare PATH (the system tools plus a fake ``curl`` and a fake
``gcloud``), the way a colleague's laptop with only Claude Code and the plugin would.
"""

import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash") or "/bin/bash"
BASH_MAJOR = int(
    subprocess.run([BASH, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True, check=True).stdout
)
SCRIPTS = REPO_ROOT / "hooks" / "scripts"
FACTORY_URL = "https://factory.example.test/mcp"
SESSION = "colleague-session"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

_FAKE_CURL = """#!/bin/bash
out=""; prev=""; data=""
for arg in "$@"; do
  [ "$prev" = "-o" ] && out="$arg"
  [ "$prev" = "--data-binary" ] && data=$(cat "${arg#@}")
  prev="$arg"
done
config=$(cat)
printf 'ARGS %s %s\\nSTDIN %s\\n' "$*" "$data" "$config" >> "$FAKE_CURL_LOG"
echo $$ > "$FAKE_CURL_LOG.pid"
case "${FAKE_CURL_MODE:-answer}" in
  hang) echo $$ > "$GATE.ready"; exec /bin/sleep 300 ;;
esac
[ -n "$out" ] && printf '%s' "${FAKE_CURL_BODY:-}" > "$out"
printf '%s' "${FAKE_CURL_CODE:-200}"
exit "${FAKE_CURL_EXIT:-0}"
"""
_FAKE_GCLOUD = """#!/bin/bash
[ -z "${FAKE_GCLOUD_LOG:-}" ] || printf '%s\\n' "$*" >> "$FAKE_GCLOUD_LOG"
[ "${FAKE_GCLOUD_FAIL:-}" = 1 ] && exit 1
[ "$1 $2" = "auth print-identity-token" ] && echo fake-identity-token && exit 0
exit 2
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _kill(pid: int) -> None:
    if _alive(pid):
        os.kill(pid, signal.SIGKILL)


def _figures(**overrides: object) -> dict[str, object]:
    figures: dict[str, object] = {
        "seats_busy": 4,
        "seats_total": 6,
        "seats_bound": 9,
        "holding": "",
        "queued": 7,
        "memory_used_gib": 12.0,
        "memory_total_gib": 24.0,
        "memory_source": "host",
        "disk_used_gib": 200.0,
        "disk_total_gib": 500.0,
        "disk_source": "workspace",
        "load": 2.5,
        "cores": 8,
        "measured_at": int(time.time()) - 30,
        "worker": "factory-worker",
        "unread": {},
    }
    return {**figures, **overrides}


def _wire(figures: dict[str, object], *, is_error: bool = False, text: str | None = None) -> str:
    result = {
        "content": [{"text": text if text is not None else json.dumps(figures, indent=2), "type": "text"}],
        "isError": is_error,
    }
    if not is_error:
        result["structuredContent"] = figures
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}, separators=(",", ":"))


class Laptop:
    """A colleague's machine: the plugin root, the config dir, the temp dir and a bare PATH."""

    def __init__(self, root: Path, *, with_tools: tuple[str, ...] = ("curl", "gcloud")) -> None:
        self.root = root / "plugin"
        self.bin = root / "bin"
        self.config = root / "config"
        self.tmp = root / "tmp"
        self.state = root / "state"
        self.log = root / "curl.log"
        for directory in (self.root / "hooks" / "scripts", self.root / ".claude-plugin", self.bin, self.config):
            directory.mkdir(parents=True)
        for directory in (self.tmp, self.state):
            directory.mkdir()
        for script in ("statusline.sh", "statusline_factory.sh", "mcp_sign_in_header.sh"):
            shutil.copy(SCRIPTS / script, self.root / "hooks" / "scripts" / script)
        client = self.root / "scripts" / "hooks" / "factory_mcp_client.py"
        client.parent.mkdir(parents=True)
        shutil.copy(REPO_ROOT / "scripts" / "hooks" / client.name, client)
        (self.bin / "python3").symlink_to(sys.executable)
        user_config = {"mcp_url": {"type": "string", "default": FACTORY_URL}}
        (self.root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "t3", "userConfig": user_config}))
        for name, body in (("curl", _FAKE_CURL), ("gcloud", _FAKE_GCLOUD)):
            if name in with_tools:
                tool = self.bin / name
                tool.write_text(body)
                tool.chmod(0o755)
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(root / "home"),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "TMPDIR": str(self.tmp),
            "FACTORY_CLAUDE_STATUSLINE_STATE_DIR": str(self.state),
            "FACTORY_FACTORY_REFRESH_BUDGET": "2",
            "XDG_DATA_HOME": str(root / "xdg"),
            "CLAUDE_TASKS_DIR": str(root / "tasks"),
            "COLUMNS": "1000",
            "FAKE_CURL_LOG": str(self.log),
        }

    @property
    def cache_dir(self) -> Path:
        return self.tmp / f"t3-factory-figures-{os.getuid()}"

    @property
    def requests(self) -> list[str]:
        if not self.log.exists():
            return []
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line.startswith("ARGS")]

    def opt_in(self, session: str = SESSION) -> None:
        (self.state / f"{session}.teatree-active").touch()

    def answer_with(self, body: str, *, code: int = 200, **extra: str) -> None:
        self.env.update({"FAKE_CURL_BODY": body, "FAKE_CURL_CODE": str(code), **extra})

    def seed_cache(self, *, age: int = 0, state: str = "ok", figures: dict[str, object] | None = None) -> None:
        shown = figures if figures is not None else _figures()
        keys = [
            "seats_busy",
            "seats_total",
            "queued",
            "memory_used_gib",
            "memory_total_gib",
            "disk_used_gib",
            "disk_total_gib",
            "load",
            "cores",
            "measured_at",
        ]
        self.cache_dir.mkdir(mode=0o700, exist_ok=True)
        rows = [f"fetched_at={int(time.time()) - age}", f"state={state}"]
        rows += [f"{key}={'' if shown[key] is None else shown[key]}" for key in keys]
        (self.cache_dir / "cache").write_text("\n".join(rows) + "\n")

    def render(self, *, session: str = SESSION, timeout: float = 10) -> subprocess.CompletedProcess[str]:
        payload = json.dumps({"session_id": session, "model": {"display_name": "Claude Opus"}})
        return subprocess.run(
            [BASH, str(self.root / "hooks" / "scripts" / "statusline.sh")],
            input=payload,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=timeout,
            check=False,
        )

    def factory_line(self, **kwargs: object) -> str:
        result = self.render(**kwargs)
        assert result.returncode == 0, result.stderr
        lines = [_ANSI.sub("", line) for line in result.stdout.splitlines()]
        return next((line for line in lines if line.startswith("factory")), "")

    def refresh(self) -> subprocess.Popen[str]:
        script = str(self.root / "hooks" / "scripts" / "statusline_factory.sh")
        return subprocess.Popen(
            [BASH, script, "refresh"],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def wait_for_refresh_to_end(self, *, within: float = 8) -> None:
        deadline = time.monotonic() + within
        lock = self.cache_dir / "refresh.lock"
        while time.monotonic() < deadline:
            if self.cache_dir.exists() and not lock.is_symlink() and (self.cache_dir / "cache").exists():
                return
            time.sleep(0.05)
        pytest.fail(f"the refresh did not end within {within}s; cache dir: {list(self.cache_dir.glob('*'))}")

    def cached(self) -> dict[str, str]:
        rows = (self.cache_dir / "cache").read_text().splitlines()
        return dict(row.split("=", 1) for row in rows)


@pytest.fixture
def laptop(tmp_path: Path) -> Iterator[Laptop]:
    machine = Laptop(tmp_path)
    machine.opt_in()
    machine.answer_with(_wire(_figures()))
    yield machine
    pid_file = Path(f"{machine.log}.pid")
    if pid_file.exists():
        _kill(int(pid_file.read_text(encoding="utf-8").strip()))


def test_a_fresh_cache_renders_all_six_figures_with_the_age_of_the_reading(laptop: Laptop) -> None:
    laptop.seed_cache()

    line = laptop.factory_line()

    assert re.fullmatch(
        r"factory: seats 4/6 · queue 7 · mem 12/24G · disk 200/500G · load 2\.5/8 · age (30|31|32|33)s", line
    ), line
    assert laptop.requests == []


def test_the_age_is_the_factory_s_measurement_time_not_the_cache_s(laptop: Laptop) -> None:
    laptop.seed_cache(age=2, figures=_figures(measured_at=int(time.time()) - 300))

    assert laptop.factory_line().endswith("age 5m")


def test_one_unreadable_figure_shows_a_question_mark_for_that_figure_alone(laptop: Laptop) -> None:
    laptop.seed_cache(figures=_figures(disk_used_gib=None, disk_total_gib=None))

    line = laptop.factory_line()

    assert "disk ?" in line
    assert "seats 4/6 · queue 7 · mem 12/24G" in line
    assert not line.startswith("factory ?")


@pytest.mark.parametrize("state", ["unreachable", "signed-out", "refused", "no-tool", "error", "no-curl", "no-helper"])
def test_a_failed_refresh_shows_factory_question_mark_with_its_reason(laptop: Laptop, state: str) -> None:
    laptop.seed_cache(state=state)

    assert laptop.factory_line() == f"factory ? {state}"


def test_a_cache_older_than_ten_minutes_shows_factory_question_mark_stale(laptop: Laptop) -> None:
    laptop.seed_cache(age=601)

    assert laptop.factory_line() == "factory ? stale"


@pytest.mark.parametrize("unsafe", ["readable-by-others", "symlink"])
def test_an_unsafe_cache_directory_is_neither_read_nor_used_for_sign_in(laptop: Laptop, unsafe: str) -> None:
    laptop.seed_cache()
    if unsafe == "symlink":
        target = laptop.tmp / "other-cache"
        laptop.cache_dir.rename(target)
        laptop.cache_dir.symlink_to(target, target_is_directory=True)
    else:
        laptop.cache_dir.chmod(0o755)
    sign_in = laptop.log.with_name("sign-in.log")
    laptop.env["FAKE_GCLOUD_LOG"] = str(sign_in)
    stored = (laptop.cache_dir / "cache").read_bytes()

    shown = laptop.factory_line()
    laptop.refresh().communicate(timeout=10)

    assert shown == "factory ? unsafe-cache"
    assert (laptop.cache_dir / "cache").read_bytes() == stored
    assert not sign_in.exists()
    assert laptop.requests == []


def test_the_first_render_shows_pending_and_the_refresh_it_starts_fills_the_cache(laptop: Laptop) -> None:
    assert laptop.factory_line() == "factory ? pending"
    laptop.wait_for_refresh_to_end()

    assert len(laptop.requests) == 1
    shown = laptop.factory_line()
    assert re.search(r"seats 4/6 · queue 7 · mem 12/24G · disk 200/500G · load 2\.5/8 · age \d+s", shown), shown


def test_the_request_is_the_bare_stateless_call_with_the_token_off_the_command_line(laptop: Laptop) -> None:
    laptop.render()
    laptop.wait_for_refresh_to_end()

    args, stdin = laptop.log.read_text().splitlines()[:2]
    assert FACTORY_URL in args
    assert '"method":"tools/call"' in args
    assert '"name":"factory_figures"' in args
    assert "Accept: application/json" in args
    assert "fake-identity-token" not in args
    assert stdin == 'STDIN header = "Authorization: Bearer fake-identity-token"'


def test_the_url_a_person_configured_wins_over_the_plugin_default(laptop: Laptop) -> None:
    configured = {"pluginConfigs": {"t3@some-marketplace": {"options": {"mcp_url": "https://own.example.test/mcp"}}}}
    (laptop.config / "settings.json").write_text(json.dumps(configured))

    laptop.render()
    laptop.wait_for_refresh_to_end()

    assert "https://own.example.test/mcp" in laptop.requests[0]
    assert FACTORY_URL not in laptop.requests[0]


def test_no_url_anywhere_shows_no_url_and_starts_no_refresh_and_writes_no_cache(laptop: Laptop) -> None:
    (laptop.root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "t3"}))

    assert laptop.factory_line() == "factory ? no-url"
    time.sleep(0.5)

    assert laptop.requests == []
    assert not laptop.cache_dir.exists()


@pytest.mark.parametrize(
    ("code", "body", "state"),
    [
        (401, "", "signed-out"),
        (403, "", "refused"),
        (502, "", "unreachable"),
        (200, _wire({}, is_error=True, text="factory_figures refused: only an admin may use it."), "refused"),
        (
            200,
            _wire({}, is_error=True, text="factory_figures refused: it has no entry in the access table."),
            "no-tool",
        ),
        (200, _wire({}, is_error=True, text="Error executing tool factory_figures: RuntimeError: boom"), "error"),
        (200, '{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"Method not found"}}', "error"),
        (200, "not json at all", "bad-reply"),
    ],
)
def test_each_way_the_server_can_answer_ends_in_its_own_state(laptop: Laptop, code: int, body: str, state: str) -> None:
    laptop.answer_with(body, code=code)

    laptop.refresh().communicate(timeout=10)

    assert laptop.cached()["state"] == state


def test_a_curl_that_fails_is_unreachable(laptop: Laptop) -> None:
    laptop.answer_with("", code=0, FAKE_CURL_EXIT="7")

    laptop.refresh().communicate(timeout=10)

    assert laptop.cached()["state"] == "unreachable"


def test_a_helper_that_cannot_sign_in_is_signed_out_and_no_request_is_sent(laptop: Laptop) -> None:
    laptop.env["FAKE_GCLOUD_FAIL"] = "1"

    laptop.refresh().communicate(timeout=10)

    assert laptop.cached()["state"] == "signed-out"
    assert laptop.requests == []


def test_a_missing_sign_in_helper_preserves_the_status_line(laptop: Laptop) -> None:
    laptop.opt_in()
    (laptop.root / "hooks/scripts/mcp_sign_in_header.sh").unlink()

    laptop.refresh().communicate(timeout=10)

    assert "factory ? no-helper" in laptop.factory_line()
    assert laptop.requests == []


def test_a_machine_without_gcloud_or_curl_says_which_is_missing(tmp_path: Path) -> None:
    no_gcloud = Laptop(tmp_path / "a", with_tools=("curl",))
    no_curl = Laptop(tmp_path / "b", with_tools=("gcloud",))
    for machine in (no_gcloud, no_curl):
        machine.opt_in()
        for tool in ("date", "mkdir", "mv", "rm", "sleep", "cat", "ln", "readlink", "chmod", "ls", "mktemp", "rmdir"):
            found = shutil.which(tool, path="/usr/bin:/bin")
            if found:
                (machine.bin / tool).symlink_to(found)
        machine.env["PATH"] = str(machine.bin)
        machine.refresh().communicate(timeout=10)

    assert no_gcloud.cached()["state"] == "no-helper"
    assert no_curl.cached()["state"] == "no-curl"


def test_a_server_that_never_answers_costs_the_render_nothing_and_the_refresh_ends_at_its_bound(laptop: Laptop) -> None:
    gate = laptop.tmp / "server"
    ready, resume = gate.with_suffix(".ready"), gate.with_suffix(".resume")
    os.mkfifo(ready)
    os.mkfifo(resume)
    laptop.env.update(FAKE_CURL_MODE="hang", GATE=str(gate))
    timer = laptop.bin / "sleep"
    timer.write_text("""#!/bin/bash
if [ "$1" = "$FACTORY_FACTORY_REFRESH_BUDGET" ]; then read -r -t 10 _ <> "$GATE.resume"; fi
exec /bin/sleep "$@"
""")
    timer.chmod(0o755)
    with (
        os.fdopen(os.open(ready, os.O_RDWR), "rb", buffering=0) as observed,
        os.fdopen(os.open(resume, os.O_RDWR), "wb", buffering=0) as release,
    ):
        try:
            first = laptop.render(timeout=5)
            assert first.returncode == 0
            assert "factory ? pending" in _ANSI.sub("", first.stdout)
            assert select.select([observed], [], [], 5)[0]
            pid = int(observed.readline())
            assert _alive(pid)
        finally:
            release.write(b"go\n")
    laptop.wait_for_refresh_to_end(within=8)
    assert laptop.cached()["state"] == "unreachable"
    assert not _alive(pid)


def test_a_finished_request_leaves_no_watchdog_timer_behind(laptop: Laptop) -> None:
    timers = laptop.tmp / "timers"
    os.mkfifo(timers)
    timer = laptop.bin / "sleep"
    timer.write_text('#!/bin/bash\nexec 3>"$TIMERS"\necho ready >&3\nexec /bin/sleep 30\n')
    timer.chmod(0o755)
    laptop.env["TIMERS"] = str(timers)
    script = laptop.root / "hooks" / "scripts" / "statusline.sh"
    with os.fdopen(os.open(timers, os.O_RDONLY | os.O_NONBLOCK), "rb", buffering=0) as reader:
        refresh = subprocess.Popen(
            [BASH, "-c", f'. "{script}" bounded; _run_bounded 30 /dev/null cat'],
            env=laptop.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert select.select([reader], [], [], 10)[0]
            assert reader.readline() == b"ready\n"
        finally:
            refresh.communicate(timeout=10)
        assert refresh.returncode == 0
        assert select.select([reader], [], [], 1)[0], "the timer still holds the pipe open"
        assert reader.read() == b""


@contextmanager
def _paused_refresh(laptop: Laptop, *, tool: str, slot: str) -> Iterator[None]:
    """Pause just after lock acquisition or the first observation of a stale lock."""
    original = shutil.which(tool, path="/usr/bin:/bin")
    assert original is not None
    wrapper = laptop.bin / tool
    if not wrapper.exists():
        wrapper.write_text(f"""#!/bin/bash
result=$("{original}" "$@") || exit $?
PAUSE="$PAUSE_{tool}"
if [ -n "$PAUSE" ] && mkdir "$PAUSE.once" 2>/dev/null; then
    echo ready > "$PAUSE.ready"
    read -r -t 10 _ < "$PAUSE.resume" || exit 1
fi
printf '%s\n' "$result"
""")
        wrapper.chmod(0o755)
    pause = laptop.tmp / slot
    ready = pause.with_suffix(".ready")
    resume = pause.with_suffix(".resume")
    os.mkfifo(ready)
    os.mkfifo(resume)
    with (
        os.fdopen(os.open(ready, os.O_RDWR), "rb", buffering=0) as observed,
        os.fdopen(os.open(resume, os.O_RDWR), "wb", buffering=0) as release,
    ):
        laptop.env[f"PAUSE_{tool}"] = str(pause)
        refresh = laptop.refresh()
        del laptop.env[f"PAUSE_{tool}"]
        try:
            assert select.select([observed], [], [], 10)[0]
            assert observed.readline() == b"ready\n"
            yield
        finally:
            release.write(b"go\n")
            _, error = refresh.communicate(timeout=10)
        assert refresh.returncode == 0, error


def test_two_concurrent_refreshes_send_one_request(laptop: Laptop) -> None:
    with _paused_refresh(laptop, tool="ln", slot="owner"):
        laptop.refresh().communicate(timeout=10)
        assert laptop.requests == []
    assert len(laptop.requests) == 1


@pytest.mark.skipif(BASH_MAJOR < 4, reason="bash 3.2 has no BASHPID, so a child cannot tell its pid from the refresh's")
def test_the_exit_trap_run_in_a_subshell_leaves_the_refresh_its_lock_and_work_dir(laptop: Laptop) -> None:
    probe = (
        f'. "{laptop.root / "hooks" / "scripts" / "statusline_factory.sh"}"'
        ' && mkdir -p -m 700 "$_factory_dir" && cd "$_factory_dir" && _factory_dir=. && _factory_lock'
        " && _factory_refresh_tmp=$(mktemp -d ./refresh.XXXXXXXX) && ( BASH_SUBSHELL=0; _factory_unlock ) && ls -A"
    )

    left = set(
        subprocess.run([BASH, "-c", probe], env=laptop.env, capture_output=True, text=True, check=True).stdout.split()
    )

    assert "refresh.lock" in left
    assert len({name for name in left if name.startswith("refresh.")} - {"refresh.lock"}) == 1


def test_a_lock_a_minute_old_is_recovered_and_a_fresh_one_is_respected(laptop: Laptop) -> None:
    laptop.cache_dir.mkdir(mode=0o700)
    lock = laptop.cache_dir / "refresh.lock"

    lock.symlink_to(f"999999:{int(time.time()) - 5}")
    laptop.refresh().communicate(timeout=10)
    assert laptop.requests == []
    lock.unlink()

    lock.symlink_to(f"999999:{int(time.time()) - 120}")
    laptop.refresh().communicate(timeout=10)
    assert len(laptop.requests) == 1


def test_two_refreshes_that_both_observe_the_same_stale_lock_send_one_request(laptop: Laptop) -> None:
    laptop.cache_dir.mkdir(mode=0o700)
    stale = f"999999:{int(time.time()) - 120}"
    (laptop.cache_dir / "refresh.lock").symlink_to(stale)
    with ExitStack() as winner:
        with _paused_refresh(laptop, tool="readlink", slot="stale"):
            winner.enter_context(_paused_refresh(laptop, tool="mktemp", slot="owner"))
            replacement = (laptop.cache_dir / "refresh.lock").readlink()
            assert str(replacement) != stale
        assert (laptop.cache_dir / "refresh.lock").readlink() == replacement
        assert laptop.requests == []
    assert len(laptop.requests) == 1
    assert laptop.cached()["state"] == "ok"


def test_a_cache_inside_the_two_minute_interval_starts_no_refresh(laptop: Laptop) -> None:
    laptop.seed_cache(age=60)

    laptop.render()
    time.sleep(1)

    assert laptop.requests == []


def test_an_expired_cache_starts_a_refresh_that_replaces_it(laptop: Laptop) -> None:
    laptop.seed_cache(age=300, figures=_figures(seats_busy=1))
    laptop.answer_with(_wire(_figures(seats_busy=5)))

    laptop.render()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and laptop.cached().get("seats_busy") != "5":
        time.sleep(0.05)

    assert laptop.cached()["seats_busy"] == "5"


def test_a_figure_the_server_reports_as_null_is_never_cached_as_zero(laptop: Laptop) -> None:
    laptop.answer_with(_wire(_figures(load=None, queued=None)))

    laptop.refresh().communicate(timeout=10)

    cached = laptop.cached()
    assert cached["state"] == "ok"
    assert "load" not in cached
    assert "queued" not in cached
    line = laptop.factory_line()
    assert re.fullmatch(r"factory: seats 4/6 · queue \? · mem 12/24G · disk 200/500G · load \? · age \d+s", line), line


def test_the_helper_prints_the_bearer_header_for_the_identity_token_it_is_signed_in_with(laptop: Laptop) -> None:
    result = subprocess.run(
        [BASH, str(laptop.root / "hooks" / "scripts" / "mcp_sign_in_header.sh")],
        capture_output=True,
        text=True,
        env=laptop.env,
        check=False,
    )

    assert json.loads(result.stdout) == {"Authorization": "Bearer fake-identity-token"}
