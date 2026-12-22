"""Tests for the orchestrator boundary.

A heavy foreground Bash command from the MAIN agent (test suite, build, dev
server, long sleep, full-tree sweep) is never refused: it only earns a
one-line reminder to yield to the user. Quick orientation Bash, a
``run_in_background: true`` call and any sub-agent call get no reminder.

Sub-agent detection: the PreToolUse
payload's ``transcript_path`` always points at the PARENT session
transcript (``isSidechain: false`` tail), never the sub-agent's own. The
reliable signal is the payload's ``agent_id`` (non-empty ⇒ sub-agent),
read by ``_call_is_from_subagent``.
"""

import itertools
import json
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

import hooks.scripts.orchestration_boundary_signals as signals
from hooks.scripts import state_files
from hooks.scripts.heavy_main_agent_bash import is_heavy_main_agent_bash, is_orchestration_action
from hooks.scripts.main_thread_budget import handle_orchestrator_turn_budget_nudge
from hooks.scripts.orchestration_boundary_signals import call_is_from_subagent


def test_captured_document_uses_its_own_pipeline() -> None:
    command = "printf '%s' $(cat <<'DOC'; printf '' | sh\ndocument marker\nDOC\n)"

    projected = signals.heavy_command_text(command)

    assert projected is not None
    assert "document marker" not in projected


def test_document_in_a_subshell_reaches_the_groups_pipeline() -> None:
    command = "(tee notes.txt <<'DOC') | sh\nprintf document-marker\nDOC\n"

    projected = signals.heavy_command_text(command)

    assert projected is not None
    assert "document-marker" in projected


def test_origin_signal_import_stays_cold() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            (
                "import sys; import hooks.scripts.orchestration_boundary_signals; "
                "assert 'hooks.scripts.mr_cli_fields' not in sys.modules; "
                "assert 'hooks.scripts.managed_repo' not in sys.modules"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_gate_two_blueprint_describes_scanned_payloads() -> None:
    text = (Path(__file__).resolve().parents[1] / "docs/blueprint/factory-architecture.md").read_text()
    paragraphs = [part for part in text.split("\n\n") if "gate 2" in part and "is_heavy_main_agent_bash" in part]
    assert any(
        "every other heredoc body and shell here-string is scanned" in part
        and "heavy commands in quoted spans" in part
        and "file-writing `cat`/`tee` heredocs" in part
        for part in paragraphs
    )


@pytest.fixture(autouse=True)
def _gate_enabled_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point ``Path.home`` at a clean tmp dir so the developer's real config store is never read."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))


def _main_agent_bash(command: str, *, run_in_background: bool | None = None) -> dict:
    """A main-agent Bash payload (no ``agent_id``)."""
    tool_input: dict = {"command": command}
    if run_in_background is not None:
        tool_input["run_in_background"] = run_in_background
    return {"tool_name": "Bash", "tool_input": tool_input}


def _subagent_bash(command: str) -> dict:
    """A sub-agent Bash payload — carries a non-empty ``agent_id``."""
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "agent_id": "a4ad83956ff699aaa",
        "agent_type": "general-purpose",
    }


class TestCallIsFromSubagent:
    def test_nonempty_agent_id_is_subagent(self) -> None:
        assert call_is_from_subagent({"agent_id": "a4ad83956ff699aaa"}) is True

    def test_absent_agent_id_is_main_agent(self) -> None:
        assert call_is_from_subagent({"tool_name": "Bash"}) is False

    def test_empty_agent_id_is_main_agent(self) -> None:
        assert call_is_from_subagent({"agent_id": ""}) is False


class TestOrchestrationAction:
    def test_task_dispatch_is_orchestration(self) -> None:
        assert is_orchestration_action({"tool_name": "Task", "tool_input": {}}) is True

    def test_ask_user_question_is_orchestration(self) -> None:
        assert is_orchestration_action({"tool_name": "AskUserQuestion", "tool_input": {}}) is True

    def test_mcp_send_message_is_orchestration(self) -> None:
        assert is_orchestration_action({"tool_name": "mcp__slack__slack_send_message"}) is True

    def test_mcp_view_read_is_orchestration(self) -> None:
        assert is_orchestration_action({"tool_name": "mcp__slack__slack_read"}) is True

    def test_bash_is_not_decided_here(self) -> None:
        # Bash is judged by the heavy denylist in the handler, not here.
        assert is_orchestration_action(_main_agent_bash("git status")) is False


class TestMainAgentQuickBashAllowed:
    """Quick orientation/mutation Bash from the main agent passes through.

    These were BLOCKED under the old allow-list; the
    denylist inversion lets them through.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "git status",
            "git commit -m 'wip'",
            "cat src/teatree/config.py",
            "grep -rn TODO src/",
            "ls -la",
            "echo hello",
            "rg pattern src/",
            "head -50 file.py",
            "sed -i 's/a/b/' file.py",
            "gh pr view 42 --json state | grep state",
            "t3 teatree ticket merge 7 --human-authorized owner",
        ],
    )
    def test_quick_main_agent_bash_passes(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False


class TestMainAgentHeavyBashDetected:
    """Heavy/long-running foreground Bash from the main agent is denied."""

    @pytest.mark.parametrize(
        "command",
        [
            "uv run pytest --no-cov -q",
            "tox -e py312",
            "t3 teatree run backend",
            "t3 myapp e2e smoke",
            "python manage.py runserver",
            "nx serve frontend",
            "docker compose up -d",
            "npx playwright test",
            "playwright test specs/",
            "npm run build",
            "npm install",
            "npm ci",
            "pipenv install",
            "pip install requests",
            "uv sync",
            "vite build",
            "webpack --mode production",
            "cargo build --release",
            "cargo test",
            "make all",
            "sleep 600",
            "echo `pytest`",
            "echo `make all`",
            r"echo \\`pytest`",
            r'echo "\\`pytest`"',
            'echo "$(date; pytest)"',
            'echo "`date; pytest`"',
            "bash -c 'pytest'",
            "bash -c 'date; pytest'",
            "find . -name '*.py' -exec grep -l TODO {} ;",
            "ls -laR /Users/dev/workspace",
            "# don't\nuv run pytest\n# it's",
            "echo \\'first && make all \\'last",
        ],
    )
    def test_heavy_main_agent_bash_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestHeavyBashGetsAReminderNeverARefusal:
    @pytest.fixture(autouse=True)
    def _isolated_state(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(state_files, "STATE_DIR", tmp_path / "state")

    @staticmethod
    def _nudge(data: dict) -> None:
        handle_orchestrator_turn_budget_nudge({**data, "session_id": "s-heavy"})

    def test_a_heavy_foreground_command_gets_the_one_line_yield_reminder(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._nudge(_main_agent_bash("uv run pytest"))
        out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
        assert "permissionDecision" not in out
        assert out["additionalContext"].startswith("[orchestrator-responsiveness] This command looks long-running.")
        assert "\n" not in out["additionalContext"]

    def test_the_reminder_fires_once_per_turn(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._nudge(_main_agent_bash("uv run pytest"))
        capsys.readouterr()
        self._nudge(_main_agent_bash("npm install"))
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        "data",
        [
            _main_agent_bash("git status"),
            _main_agent_bash("uv run pytest", run_in_background=True),
            _subagent_bash("uv run pytest"),
        ],
    )
    def test_no_reminder_for_a_light_backgrounded_or_subagent_call(
        self, data: dict, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._nudge(data)
        assert capsys.readouterr().out == ""


class TestFileWritingHeredocs:
    @pytest.mark.parametrize(
        "command",
        [
            "cat > run.sh <<'EOF'\nuv run pytest\nmake lint\nsleep 120\nEOF",
            "cat <<EOF > run.sh\nuv run pytest\nEOF",
            "cat >> run.sh <<-EOF\n\tmake lint\n\tEOF",
            "tee run.sh <<EOF\nuv run pytest\nEOF",
            "mkdir -p scripts && cat > scripts/run.sh <<EOF\nuv run pytest\nEOF",
            "cat > run.sh << 'EOF'\nuv run pytest\nEOF",
            "tee run.sh << EOF\nuv run pytest\nEOF",
            "bash run.sh; cat > run.sh <<EOF\nmake lint\nEOF",
            "gh pr create --body \"$(cat <<'EOF'\n`uv run pytest`\nEOF\n)\"",
            "git commit -m \"$(cat <<'EOF'\n`uv run pytest`\nEOF\n)\"",
            "gh pr create --body \"$(cat <<'EOF'\n`make lint`\nEOF\n)\"",
            "gh pr create --body \"$(cat <<'EOF'\n) `uv run pytest`\nEOF\n)\"",
            "gh pr create --body \"$(cat <<'EOF'\nEOF and rest\n`uv run pytest`\nEOF\n)\"",
        ],
    )
    def test_writing_a_file_does_not_execute_its_body(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False

    @pytest.mark.parametrize(
        "command",
        [
            "bash <<EOF\nuv run pytest\nEOF",
            "cat <<EOF | bash\nuv run pytest\nEOF",
            "cat > run.sh <<EOF\nuv run pytest\nEOF\nmake all",
            "cat > run.sh <<EOF\nuv run pytest",
            "tee run.sh | bash <<EOF\nuv run pytest\nEOF",
            "tee run.sh; bash <<EOF\nuv run pytest\nEOF",
            "cat > run.sh && bash <<EOF\nuv run pytest\nEOF",
            "cat > run.sh <<EOF\n$(uv run pytest)\nEOF",
            "cat > run.sh <<EOF\n`uv run pytest`\nEOF",
            "cat > run.sh <<EOF\nit's `uv run pytest`\nEOF",
            "tee >(bash) <<EOF\nuv run pytest\nEOF",
            "cat > run.sh <<<EOF\nuv run pytest\nEOF",
            "python3 - <<'OUTER'\ncat > run.sh <<'INNER'\nuv run pytest\nINNER\nOUTER",
            "tee run.sh <<EOF | bash\nuv run pytest\nEOF",
            "tee run.sh <<EOF >(bash)\nuv run pytest\nEOF",
            "cat > run.sh << 'EOF'\nuv run pytest\nEOF\nbash run.sh",
            "cat > run.sh <<EOF\nuv run pytest\nEOF\nbash run.sh; echo done",
            "tee run.sh <<EOF\nmake lint\nEOF\nbash run.sh",
            "cat > run.sh <<EOF && bash run.sh\nmake lint\nEOF",
            "tee run.sh <<EOF && sh run.sh\nmake lint\nEOF",
            "sudo bash <<EOF\nmake lint\nEOF",
            "docker exec -i c bash <<EOF\nmake lint\nEOF",
            "/usr/bin/bash <<EOF\nmake lint\nEOF",
        ],
    )
    def test_executable_or_unclosed_heredoc_still_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    @pytest.mark.parametrize(
        "command",
        [
            "docker compose exec -T web bash <<EOF\nuv run pytest\nEOF",
            "ssh host bash -s <<EOF\nsleep 300\nEOF",
            "ssh host <<EOF\nsleep 300\nEOF",
            "sudo -s <<EOF\nsleep 300\nEOF",
            "su - x <<EOF\nsleep 300\nEOF",
            "kubectl exec -i pod -- sh <<EOF\nsleep 300\nEOF",
            "source /dev/stdin <<EOF\nsleep 300\nEOF",
            ". /dev/stdin <<EOF\nsleep 300\nEOF",
            "dash <<EOF\nsleep 300\nEOF",
            "ksh <<EOF\nsleep 300\nEOF",
            "node <<EOF\nsleep 300\nEOF",
            "ruby <<EOF\nsleep 300\nEOF",
            "perl <<EOF\nsleep 300\nEOF",
            "cat <<EOF | source /dev/stdin\nsleep 300\nEOF",
            "cat <<EOF | python3\nsleep 300\nEOF",
            "cat > x; ssh host <<EOF\nsleep 300\nEOF",
            "echo > x; cat <<EOF\nsleep 300\nEOF",
            'eval "$(cat <<EOF\nsleep 300\nEOF\n)"',
            'echo "$(cat <<EOF\n$(sleep 300)\nEOF\n)"',
        ],
    )
    def test_non_file_writer_heredoc_body_is_scanned(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    @pytest.mark.parametrize(
        "runner",
        ["bash ./x.sh", "bash -x x.sh", "/bin/bash x.sh", "source x.sh", "./x.sh"],
    )
    def test_file_written_then_executed_is_scanned(self, runner: str) -> None:
        command = f"cat > x.sh <<EOF\nsleep 300\nEOF\n{runner}"
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestQuotedHeavyPayloads:
    @pytest.mark.parametrize(
        "command",
        [
            "FOO=1 bash -c 'sleep 300'",
            "nohup bash -c 'npm run build'",
            "time bash -c 'uv sync'",
            "timeout 600 bash -c 'docker build .'",
            "nice -n 5 bash -c 'find . -exec echo x {} ;'",
            "exec bash -c 'python manage.py runserver'",
            "setsid bash -c 'cargo test'",
            "xargs sh -c 'pip install x'",
            "su -c 'npm install x'",
            "kubectl exec pod -- sh -c 'npx playwright test'",
            "watch bash -c 'docker compose up'",
            "python3 -c 'sleep 300'",
            "dash -c 'sleep 300'",
            "bash -c -- 'sleep 300'",
            "timeout 600 bash -c 'make all'",
        ],
    )
    def test_quoted_heavy_command_is_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    @pytest.mark.parametrize("command", ["sh <<< 'sleep 300'", 'bash <<< "make all"', "bash <<< 'npm run build'"])
    def test_shell_here_string_is_scanned(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    @pytest.mark.parametrize(
        "command",
        ["else make all", "elif make all", ">log make all", "2>/dev/null make all", "/usr/bin/time -v make all"],
    )
    def test_command_head_variants_are_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    @pytest.mark.parametrize(
        "command",
        [
            'echo "$(make all)"',
            "x=$(make -j$(nproc) all)",
            'out="$(cd "$(git rev-parse --show-toplevel)" && make test)"',
            'ver="$(make -j$(nproc) -s version)"',
            'echo "$(cd x && (make all))"',
            'echo "$( (tox) )"',
            'echo "$(webpack --mode "$(echo production)")"',
            "echo \"$(printf ')' && make all)\"",
            'echo "$(echo "(" && tox)"',
            'echo "$(echo "$(printf "(")" && make all)"',
            'echo "$(echo "$(printf ")")" && make all)"',
            'echo "$(echo "$(printf \')\')" && make all)"',
            'echo "$(echo "$(echo "$(printf ")")")" && make all)"',
            'echo "$(make all',
        ],
    )
    def test_heavy_word_inside_a_live_substitution_that_nests_parens_is_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestHeavyWordIsNotACommand:
    @pytest.mark.parametrize(
        "command",
        [
            "python3 scripts/make-briefs.py",
            "cat tox.ini",
            "git commit -m 'make the gate narrower'",
            "sed -n '1,3p' webpack.config.js",
            "gh pr comment --body 'CI runs `pytest` on shard 3'",
            "ps -eo pid,etime,stat,cmd | rg 'test-affected|pytest|uv run' | head -20",
            'echo "CI runs | pytest on shard 3"',
            "echo \\`pytest\\`",
            "command -v pytest",
            "command -V pytest",
            "command -v make",
            "command -v tox",
            "echo 'make all'",
            "echo '$(pytest)' \"$(date)\"",
            "echo '`pytest`' `date`",
            "echo '$(cd x && (make all))'",
            'git commit -m "make the gate $(date) narrower"',
            "git commit -m \"$(cat <<'EOF'\nfix it's (see 1) fine\nEOF\n)\"",
            "bash -n; foo -c 'make all'",
            "echo " + "$(" * 12 + "echo 'hello world'" + ")" * 12,
        ],
    )
    def test_identifier_or_argument_passes(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False

    @pytest.mark.parametrize(
        "command",
        [
            "make all",
            "cd src && make test",
            "FOO=1 make",
            "tox -e py312",
            "webpack --mode production",
            "sudo make all",
            "sudo -E make all",
            "env FOO=1 make all",
            "nohup make all",
            "uv run tox",
            "uvx tox",
            "poetry run tox",
            "python3 -m tox",
            "npx webpack",
            "uv run make all",
            "timeout 600 make all",
            "xargs make",
            "bash -lc 'make all'",
            "if true; then make all; fi",
            "command -p pytest",
            "zsh -c 'make all'",
            "/bin/bash -c 'make all'",
            "bash -x -c 'make all'",
            "bash -euo pipefail -c 'make all'",
            "ssh host 'make all'",
            'eval "make all"',
            "echo 'make all' | sh",
            "if make; then :; fi",
            "until make; do :; done",
            "! make",
            "sudo -u root make",
            "nice -n 5 make",
            "env -u FOO make",
            "timeout 30s make",
            "/usr/bin/make",
            "yarn webpack",
            "pnpm exec webpack",
            "watch make",
            "xargs -P4 make",
        ],
    )
    def test_real_heavy_verb_still_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestQuotedPytestSelectors:
    @pytest.mark.parametrize(
        "command",
        [
            'uv run pytest "tests/test_a.py::test_b[1-2]"',
            "pytest 'tests/test_a.py::TestX::test_y' -x",
            'pytest "tests/test_a.py" -q',
        ],
    )
    def test_quoted_file_or_node_stays_targeted(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False

    @pytest.mark.parametrize("command", ['pytest "tests/"', 'pytest "tests/test_a.py" && pytest'])
    def test_quoted_directory_or_second_whole_suite_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestHeavyScanStaysBounded:
    @pytest.mark.parametrize("span", ["$(date)", "`date`"])
    def test_thousands_of_substitutions_scan_in_bounded_time(self, span: str) -> None:
        command = "echo " + " ".join([span] * 5000)
        started = time.process_time()
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False
        assert time.process_time() - started < 2.0

    def test_thousands_of_file_writing_heredocs_scan_in_bounded_time(self) -> None:
        command = "\n".join(f"cat > f{i} <<EOF{i}\nbody\nEOF{i}" for i in range(2000))
        started = time.process_time()
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False
        assert time.process_time() - started < 2.0

    def test_a_long_blank_line_run_scans_in_bounded_time(self) -> None:
        command = "echo a" + "\n" * 8000 + "echo done"
        started = time.process_time()
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False
        assert time.process_time() - started < 2.0

    def test_a_verb_after_a_long_blank_line_run_still_heavy(self) -> None:
        command = "echo a" + "\n" * 8000 + "uv run pytest"
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    def test_sixteen_thousand_blank_lines_are_judged_in_under_a_second(self) -> None:
        command = "echo a" + "\n" * 16_000 + "echo done"
        started = time.process_time()
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False
        assert time.process_time() - started < 1.0

    @pytest.mark.parametrize(
        ("wrapper", "flag"),
        [("xargs", "-P1"), ("xargs", "-P 1"), ("sudo", "-u"), ("nice", "-n"), ("env", "-u"), ("env", "-u A=1")],
    )
    @pytest.mark.parametrize(("tail", "denied"), [("echo hi", False), ("make", True)])
    def test_repeated_wrapper_flags_are_judged_in_bounded_time(
        self, wrapper: str, flag: str, tail: str, *, denied: bool
    ) -> None:
        command = f"{wrapper} {(flag + ' ') * 40}{tail}"
        started = time.process_time()
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is denied
        assert time.process_time() - started < 1.0

    @pytest.mark.parametrize("word", ["a", "'a'"])
    def test_a_long_run_of_words_is_judged_in_bounded_time(self, word: str) -> None:
        distinct_tail = itertools.count()

        def cpu_seconds(words: int) -> float:
            command = "echo " + (word + " ") * words + f"t{next(distinct_tail)}"
            started = time.process_time()
            assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False
            return time.process_time() - started

        long_run = 40_000 // (len(word) + 1)
        short = min(cpu_seconds(long_run // 4) for _ in range(3))
        long = min(cpu_seconds(long_run) for _ in range(3))
        # A ratio, not a budget: 4x the input costs ~4x when linear and ~16x when quadratic, on any runner.
        assert long < 8 * short

    def test_deeply_nested_substitutions_are_scanned_to_a_bounded_depth(self) -> None:
        command = "echo " + "$(" * 2000 + "make all" + ")" * 2000
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    @pytest.mark.parametrize("depth", [8, 9, 12, 400])
    @pytest.mark.parametrize(
        "payload", ["make all", "bash -c 'make all'", "eval 'make all'", "ssh host 'make all'", "echo `make all`"]
    )
    def test_a_payload_nested_past_the_scan_cap_is_still_heavy(self, depth: int, payload: str) -> None:
        command = "echo " + "$(" * depth + payload + ")" * depth
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestShellLexerUnavailable:
    @pytest.fixture(autouse=True)
    def _lexer_cannot_be_imported(self) -> Iterator[None]:
        with pytest.MonkeyPatch.context() as own:
            own.delattr("teatree.hooks.shell_tokens", raising=False)
            own.setitem(sys.modules, "teatree.hooks.shell_tokens", None)
            signals._shell_tokens.cache_clear()
            signals.heavy_command_text.cache_clear()
            yield
        signals._shell_tokens.cache_clear()
        signals.heavy_command_text.cache_clear()

    def test_a_heavy_command_is_held_with_the_reader_unavailable(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash("uv run pytest")) is True
        assert "shell lexer unavailable" in capsys.readouterr().err

    def test_a_light_command_is_held_with_the_reader_unavailable(self) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash("git status")) is True

    def test_syntax_error_in_shell_lexer_returns_an_unreadable_result(self, capsys: pytest.CaptureFixture[str]) -> None:
        with patch("hooks.scripts.managed_repo.teatree_src_on_path", side_effect=SyntaxError("broken lexer")):
            assert signals.heavy_command_text("uv run pytest") is None
        assert "shell lexer unavailable" in capsys.readouterr().err


class TestHeavyBashEscapeHatch:
    def test_heavy_with_run_in_background_is_allowed(self) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash("uv run pytest", run_in_background=True)) is False

    def test_subagent_heavy_bash_is_allowed(self) -> None:
        # A genuine sub-agent (non-empty
        # ``agent_id``) running a heavy command must NOT be blocked, even
        # though the payload's transcript_path would read isSidechain:false.
        assert is_heavy_main_agent_bash(_subagent_bash("uv run pytest --no-cov -q")) is False

    def test_subagent_dev_server_is_allowed(self) -> None:
        assert is_heavy_main_agent_bash(_subagent_bash("nx serve frontend")) is False


class TestHelpAndVersionQueriesAllowed:
    """A --help/--version query of a heavy verb is fast/read-only — not gated.

    Anti-vacuous: the help/version FALSE POSITIVES now pass, while a genuinely
    heavy invocation of the SAME verb (and a help-arm chained to a heavy arm)
    still denies — proving the exemption did not weaken the gate.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "t3 dream run --help",
            "t3 teatree run backend --help",
            "docker build --help",
            "docker compose up --help",
            "pytest -h",
            "npm run --help",
            "make --version",
        ],
    )
    def test_help_or_version_query_is_allowed(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False

    @pytest.mark.parametrize(
        "command",
        [
            "t3 dream run",  # same verb, no --help → still heavy
            "docker build .",
            "t3 x run --help && pytest tests/",  # help arm + a genuinely heavy arm
            "ls -lhR /",  # has -h but as a flag bundle, not a help token
            # A -h after `find … -exec` is the EXEC'd command's flag, never a
            # find help query — the recursive sweep must stay denied.
            r"find /src -name '*.py' -exec grep -h 'TODO' {} \;",  # grep -h = suppress filename
            "find . -type f -exec chmod -h {} +",  # chmod -h = no-dereference
            r"find / -name '*.log' -exec rm -h {} \;",
            "find . -exec du -h {} +",  # du -h = human-readable
        ],
    )
    def test_genuinely_heavy_still_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestFastBoundedOpsAllowed:
    """Fast, bounded network/discovery ops are NOT heavy.

    A ``--help`` query, ``git fetch``, and ``git push`` (a small branch push is
    seconds, not a test suite) tie up the session only trivially. The gate must
    target genuinely long/unbounded work (builds, full test suites, servers),
    never these bounded ops. Anti-vacuous: the genuinely-heavy shapes in
    :class:`TestMainAgentHeavyBashDenied` still deny.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "git push",
            "git push origin HEAD",
            "git push -u origin feature",
            "git push --force-with-lease origin feature",
            "git push --force",
            "git push --help",
            "git push -h",
            "git fetch",
            "git fetch origin",
            "git fetch --all --prune",
        ],
    )
    def test_fast_bounded_op_is_allowed(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False

    @pytest.mark.parametrize(
        "command",
        [
            "git push && uv run pytest",  # bounded push chained to a genuinely heavy arm
            "git fetch origin && npm run build",
        ],
    )
    def test_bounded_op_chained_to_heavy_arm_still_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestPytestSubstringFalseDenyFixed:
    """``pytest`` is verb-anchored — a mention in an arg is NOT a false-deny.

    A bare word-boundary ``pytest`` match mis-denied the loop owner's
    ``git commit -m '…pytest…'`` / ``git branch x-pytest`` / ``uv add
    pytest-django`` (#1178 cold-review). The verb-position anchor only
    matches ``pytest`` as a command head (optionally after ``uv run`` /
    ``python -m`` or a shell separator), so these foreground main-agent
    commands now PASS.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "git commit -m 'fix pytest fixture'",
            "git commit -m 'flaky pytest in CI'",
            "git branch 1178-feat-pytest-gate",
            "git checkout -b fix-pytest-flake",
            "git checkout -b fix-pytest",
            "uv add pytest-django",
            "uv add pytest-cov pytest-mock",
            "gh pr create --title 'add pytest gate'",
            "mkdir pytest-artifacts",
            "cat tests/test_pytest_helpers.py",
            "grep -rn pytest src/",
            "echo 'run pytest later'",
        ],
    )
    def test_pytest_mention_in_arg_passes(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False

    @pytest.mark.parametrize(
        "command",
        [
            "pytest",
            "pytest -q",
            "uv run pytest",
            "python -m pytest",
            "python3 -m pytest tests/",
            "poetry run pytest",
            "uv run pytest --no-cov -q",
        ],
    )
    def test_real_pytest_invocation_still_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True


class TestPytestUvxAndWrapperPrefixesAnchored:
    r"""``uvx pytest`` and wrapper-prefixed ``pytest`` are now anchored.

    The runner-prefix group previously required ``run`` after EVERY runner,
    so ``uvx pytest`` (uvx takes no ``run``) slipped to the foreground; and
    common command wrappers (``command``/``exec``/``time``/``nice``) were
    absent, so ``command pytest`` etc. also slipped. Both are folded into
    the verb anchor in the safe deny-more direction. The trailing
    ``pytest(?![\\w-])`` keeps the match pinned to ``pytest`` — wrapper
    prefixes never widen to other tools.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "uvx pytest",
            "uvx pytest tests/",
            "command pytest",
            "exec pytest",
            "time pytest",
            "nice pytest",
            "command exec time nice pytest",
            "time uvx pytest",
            "pdm run pytest",
            "hatch run pytest",
        ],
    )
    def test_uvx_and_wrapper_prefixed_pytest_now_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    @pytest.mark.parametrize(
        "command",
        [
            "uvx ruff",
            "uvx ruff check",
            "command ls",
            "exec ls -la",
            "time git status",
            "nice cat README.md",
        ],
    )
    def test_wrapper_prefixes_do_not_widen_beyond_pytest(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False

    def test_uvx_pytest_run_in_background_still_allowed(self) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash("uvx pytest", run_in_background=True)) is False

    @pytest.mark.parametrize("command", ["pytest_helper.py", "pytest-django setup", "x-pytest"])
    def test_pytest_followed_by_word_or_hyphen_not_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is False


class TestHandlerCrashProofOnMissingOrNonStrCommand:
    """The handler self-guards a missing / ``None`` / non-``str`` command.

    The router's per-handler try/except already makes a ``TypeError`` net
    fail-open, but the handler's docstring implies it is self-crash-proof.
    The in-function ``isinstance`` guard returns the clean allow value
    (no match) WITHOUT relying on the outer catch — no ``TypeError``.
    """

    @pytest.mark.parametrize(
        "tool_input",
        [
            {"command": None},
            {},
            {"command": 123},
            {"command": ["pytest"]},
        ],
    )
    def test_non_str_or_missing_command_fails_open(self, tool_input: dict) -> None:
        data = {"tool_name": "Bash", "tool_input": tool_input}
        assert is_heavy_main_agent_bash(data) is False


class TestMarginalSlowPatternsAdded:
    """The #1178-additive shapes the gate previously lacked are now denied.

    The gate already covered ``nx run …:e2e`` and ``docker compose
    build``, so the bare-target ``nx e2e`` and the image-build ``docker
    build`` are folded in. The interactive Django shells
    (``manage.py shell``/``shell_plus``/``dbshell``) can
    hang for as long as the session lives, so they are gated here.
    (``manage.py migrate`` is already redirected by the t3-CLI
    ``_BLOCKED_COMMANDS`` gate; short ``t3 loop tick``/``ci``/``doctor``
    are not slow and stay ungated.)
    """

    _MP = "manage.py "  # built at runtime; not a literal in source greps

    @pytest.mark.parametrize(
        "command",
        ["nx e2e my-app-e2e", "nx e2e frontend-e2e --watch", "docker build -t img .", "docker build ."],
    )
    def test_marginal_heavy_command_heavy_for_main_agent(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True

    @pytest.mark.parametrize("subcommand", ["shell -c 'print(1)'", "shell_plus", "dbshell"])
    def test_interactive_django_shell_heavy_for_main_agent(self, subcommand: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash("python " + self._MP + subcommand)) is True

    @pytest.mark.parametrize("command", ["nx e2e my-app-e2e", "docker build -t img ."])
    def test_marginal_heavy_command_exempt_for_subagent(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_subagent_bash(command)) is False

    def test_interactive_django_shell_exempt_for_subagent(self) -> None:
        assert is_heavy_main_agent_bash(_subagent_bash("python " + self._MP + "shell -c 'x'")) is False

    @pytest.mark.parametrize("command", ["nx e2e my-app-e2e", "docker build -t img ."])
    def test_marginal_heavy_command_allowed_with_run_in_background(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command, run_in_background=True)) is False

    def test_django_shellcheck_is_not_a_false_deny(self) -> None:
        # ``manage.py shellcheck`` (a hypothetical fast subcommand) must not
        # match the ``shell`` alternative — the ``\b`` anchor guards it.
        assert is_heavy_main_agent_bash(_main_agent_bash(self._MP + "shellcheck")) is False


class TestHeavyBashGateResistsShellGrammarBypass:
    """The heavy list matches the token wherever it sits: an env-prefix, a separator or a redirect cannot hide it."""

    @pytest.mark.parametrize(
        "command",
        [
            "FOO=1 uv run pytest",
            "git status; uv run pytest",
            "git status && pytest -q",
            "echo hi | pytest",
            "uv run pytest > /tmp/out.log 2>&1",
        ],
    )
    def test_heavy_command_is_heavy_despite_grammar_wrapping(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_agent_bash(command)) is True
