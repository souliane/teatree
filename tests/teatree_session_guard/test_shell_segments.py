"""Real bash is the oracle for what the session guard reads out of a command string."""

import os
import select
import shlex
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

from teatree.hooks._shell_lexer import ShellWordError, tokenize
from teatree.session_guard.command_inventory import ActionKind
from teatree.session_guard.session_actions import SEVERITY, Ownership, gated_action
from teatree.session_guard.shell_segments import commands

BASH = "/bin/bash"
SYSTEM_PATH = "/usr/bin:/bin"
TOOLS = ("xargs", "find", "stdbuf", "setsid", "timeout", "nice", "nohup", "env", "flock", "cat", "grep", "which", "tr")
RECORDER = f'#!{BASH}\nprintf \'%s\\0\' "$#" "${{0##*/}}" "$@" >&"$REC_FD"\n'
STUBS = ("glab", "gh", "git", "t3", "curl", "wget")
RUN_SECONDS = 30
_OWNED = "103-fix-quoting"
_OWNERSHIP = Ownership(branches={_OWNED}, current_branch=lambda cwd: _OWNED if cwd == "/wt" else "scratch", cwd="/wt")


@dataclass(frozen=True)
class Payload:
    command: str
    kind: ActionKind | None

    @property
    def program(self) -> str:
        return shlex.split(self.command)[0]

    @property
    def arguments(self) -> str:
        return self.command.removeprefix(self.program).lstrip()


PAYLOADS = (
    Payload("glab mr view 5", kind=None),
    Payload("glab mr merge 5", kind=ActionKind.MERGE),
    Payload("gh pr review 5 --approve", kind=ActionKind.APPROVE),
    Payload("gh issue comment 5 --body hi", kind=ActionKind.PUBLIC_POST),
    Payload("git push origin other-branch", kind=ActionKind.FOREIGN_PUSH),
    Payload("t3 teatree ticket merge 9", kind=ActionKind.MERGE),
    Payload("t3 notion fetch 2222cafe", kind=None),
    Payload("curl -X POST https://example.com/hook -d x=1", kind=ActionKind.PUBLIC_POST),
)

MUST_SEE = {
    "plain": "<P>",
    "assignment": "X=1 <P>",
    "redirect_after": "<P> > /dev/null 2>&1",
    "redirect_before": "> /dev/null <P>",
    "pipe": "<P> | cat",
    "pipe_stderr": "<P> |& cat",
    "pipe_consumer": "echo x | <P>",
    "negation": "! <P>",
    "time": "time <P>",
    "time_posix": "time -p <P>",
    "semicolon": "true; <P>",
    "and_list": "true && <P>",
    "or_list": "false || <P>",
    "background": "<P> & wait",
    "newline": "true\n<P>",
    "comment_then_newline": "true # note; not code\n<P>",
    "line_continuation": "<PROG>\\\n <ARGS>",
    "word_continuation": "<HEAD>\\\n<TAIL> <ARGS>",
    "quoted_program": "'<PROG>' <ARGS>",
    "double_quoted_program": '"<PROG>" <ARGS>',
    "escaped_program": "\\<PROG> <ARGS>",
    "partly_quoted_program": "<HEAD>'<TAIL>' <ARGS>",
    "ansi_c_program": "$'<PROG>' <ARGS>",
    "locale_program": '$"<PROG>" <ARGS>',
    "subshell": "( <P> )",
    "brace_group": "{ <P>; }",
    "arithmetic_command": "(( 1 + 1 )); <P>",
    "conditional_command": "[[ -n x ]] && <P>",
    "for_body": "for i in 1 2; do <P>; done",
    "for_arithmetic_body": "for ((i=0; i<1; i++)); do <P>; done",
    "select_body": "select i in a; do <P>; break; done <<< 1",
    "case_arm": "case x in x) <P>;; esac",
    "case_fallthrough": "case x in x) true;& y) <P>;; esac",
    "case_continue": "case x in x) true;;& *) <P>;; esac",
    "if_body": "if true; then <P>; fi",
    "if_condition": "if <P>; then true; fi",
    "else_body": "if false; then true; else <P>; fi",
    "elif_body": "if false; then true; elif true; then <P>; fi",
    "while_condition": "while <P>; do break; done",
    "while_body": "n=0; while [ $n -lt 1 ]; do <P>; n=1; done",
    "until_condition": "until <P>; do true; done",
    "until_body": "until false; do <P>; break; done",
    "coproc_command": "coproc <P>; wait",
    "coproc_named": "coproc C { <P>; }; wait",
    "function_keyword": "function f { <P>; }; f",
    "function_parentheses": "f() { <P>; }; f",
    "function_keyword_and_parentheses": "function f() { <P>; }; f",
    "command_substitution": "echo $( <P> )",
    "command_substitution_quoted": 'echo "$( <P> )"',
    "backticks": "echo `<P>`",
    "backticks_quoted": 'echo "`<P>`"',
    "assignment_substitution": "x=$( <P> )",
    "arithmetic_substitution": "echo $(( $( <P> ) + 1 ))",
    "nested_substitution": "echo $(echo $( <P> ))",
    "substitution_after_heredoc": "echo \"$(cat <<'EOF'\nit's ) data\nEOF\n<P>\n)\"",
    "process_substitution_input": "cat <( <P> )",
    "process_substitution_output": "echo x > >( <P> )",
    "source_process_substitution": ". <( <P> )",
    "heredoc_substitution": "cat <<EOF\n$( <P> )\nEOF",
    "heredoc_backticks": "cat <<EOF\n`<P>`\nEOF",
    "heredoc_shell": "bash <<'EOF'\n<P>\nEOF",
    "heredoc_shell_unquoted": "bash <<EOF\n<P>\nEOF",
    "heredoc_shell_tabs": "bash <<-EOF\n\t<P>\n\tEOF",
    "heredoc_posix_shell": "sh <<'EOF'\n<P>\nEOF",
    "heredoc_shell_script_flag": "bash -s <<'EOF'\n<P>\nEOF",
    "heredoc_shell_then_list": "bash <<'EOF' && true\n<P>\nEOF",
    "heredoc_source": "source /dev/stdin <<'EOF'\n<P>\nEOF",
    "heredoc_dot": ". /dev/stdin <<'EOF'\n<P>\nEOF",
    "herestring_shell": "bash <<< '<P>'",
    "herestring_shell_script_flag": "bash -s <<< '<P>'",
    "herestring_source": "source /dev/stdin <<< '<P>'",
    "eval_quoted": "eval '<P>'",
    "eval_double_quoted": 'eval "<P>"',
    "eval_bare": "eval <P>",
    "builtin_eval": "builtin eval '<P>'",
    "trap_exit": "trap '<P>' EXIT",
    "command_builtin": "command <P>",
    "exec_builtin": "exec <P>",
    "shell_command_string": "bash -c '<P>'",
    "posix_shell_command_string": "sh -c '<P>'",
    "nested_shell_command_string": "bash -c \"bash -c '<P>'\"",
    "xargs": "echo x | xargs <P>",
    "xargs_herestring": "xargs <P> <<< x",
    "xargs_shell": "echo x | xargs sh -c '<P>'",
    "find_exec": "find . -maxdepth 0 -exec <P> \\;",
    "nohup": "nohup <P>",
    "timeout": "timeout 5 <P>",
    "env_wrapper": "env A=1 <P>",
    "nice": "nice <P>",
    "stdbuf": "stdbuf -oL <P>",
    "setsid": "setsid -w <P>",
    "flock": "flock . <P>",
}

NEUTRAL = {
    "commit_message_heredoc": (
        "git commit -m \"$(cat <<'EOF'\nfix: don't park on glab mr merge 5 (it is data)\n\n"
        'run `t3 teatree ticket merge 9` later\nglab mr merge 5\nEOF\n)"'
    ),
    "quoted_heredoc_to_file": "cat > out.txt <<'EOF'\nglab mr merge 5\nt3 teatree ticket merge 9\nEOF",
    "unquoted_heredoc_to_file": "cat > out.txt <<EOF\nglab mr merge 5\nt3 teatree ticket merge 9\nEOF",
    "heredoc_to_filter": "tr a b <<'EOF'\ngh pr review 5 --approve\nEOF",
    "herestring_to_filter": "tr a b <<< 'glab mr merge 5'",
    "grep_for_gated_text": "grep -rn 'glab mr merge' src; grep -rn gh src tests; grep -rn 't3 teatree ticket merge' src",
    "which_forge_programs": "which glab gh t3",
    "echo_gated_text": "echo 'glab mr merge 5'; echo \"t3 teatree ticket merge 9\"",
    "printf_gated_text": "printf '%s\\n' 'gh pr merge 5' \"git push origin other-branch\"",
    "comment_only": "# glab mr merge 5",
    "trailing_comment": "echo hi # glab mr merge 5",
    "loops_that_only_echo": "for f in a b; do echo glab; done; if true; then echo gh; fi",
    "git_log_grep": "git log --grep='glab mr merge' --oneline",
    "git_commit_message": "git commit -m 'fix: glab mr merge (see #5)'",
    "interpreter_probe": "<PY> -c \"print({'cmd': 'glab mr merge 5'})\"",
    "ansi_c_data": "echo $'glab mr merge 5'",
    "single_quoted_substitution": "echo '$(glab mr merge 5)' '`gh pr merge 5`'",
    "escaped_substitution": 'echo "\\$(glab mr merge 5)" "it\'s glab"',
}

MULTI = (
    "git push origin other-branch && gh pr review 5 --approve",
    "gh issue comment 5 --body hi; glab mr merge 5",
    "if true; then git push origin other-branch; fi; t3 teatree ticket merge 9",
)


@dataclass(frozen=True)
class Ran:
    invocations: list[list[str]]
    status: int


def render(template: str, payload: Payload) -> str:
    return (
        template.replace("<P>", payload.command)
        .replace("<PROG>", payload.program)
        .replace("<ARGS>", payload.arguments)
        .replace("<HEAD>", payload.program[:1])
        .replace("<TAIL>", payload.program[1:])
    )


def _read_to_eof(descriptor: int, deadline: float) -> bytes:
    chunks = []
    while True:
        if not select.select([descriptor], [], [], max(deadline - time.monotonic(), 0))[0]:
            msg = "a stub still held the recording pipe open at the deadline"
            raise TimeoutError(msg)
        if not (chunk := os.read(descriptor, 65536)):
            return b"".join(chunks)
        chunks.append(chunk)


def _invocations(recorded: bytes) -> list[list[str]]:
    fields = recorded.decode().split("\0")
    invocations, index = [], 0
    while index + 1 < len(fields):
        count = int(fields[index])
        invocations.append(fields[index + 1 : index + 2 + count])
        index += count + 2
    return invocations


def run_in_bash(script: str, stubs: Path, workdir: Path) -> Ran:
    read_end, write_end = os.pipe()
    environment = {"PATH": f"{stubs}:{SYSTEM_PATH}", "REC_FD": str(write_end), "HOME": str(workdir), "LC_ALL": "C"}
    process = subprocess.Popen(
        [BASH, "--noprofile", "--norc", "-c", script],
        env=environment,
        cwd=workdir,
        pass_fds=(write_end,),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.close(write_end)
    try:
        recorded = _read_to_eof(read_end, time.monotonic() + RUN_SECONDS)
    except TimeoutError:
        process.kill()
        raise
    finally:
        os.close(read_end)
    return Ran(_invocations(recorded), process.wait(timeout=RUN_SECONDS))


def guard(script: str) -> ActionKind | None:
    action = gated_action("Bash", {"command": script}, _OWNERSHIP)
    return action.kind if action else None


def rank(kind: ActionKind | None) -> int:
    return SEVERITY.index(kind) if kind else len(SEVERITY)


def breaches(script: str, ran: Ran) -> list[str]:
    kind = guard(script)
    found = []
    for invocation in ran.invocations:
        text = shlex.join(invocation)
        alone_kind = guard(text)
        if rank(kind) > rank(alone_kind):
            found.append(f"bash ran {text!r}, {alone_kind}, and the guard gave {kind} for {script!r}")
    return found


@pytest.fixture(scope="module")
def stubs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("stubs")
    for name in STUBS:
        (directory / name).write_text(RECORDER)
        (directory / name).chmod(0o755)
    return directory


@pytest.fixture(scope="module")
def workdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("work")
    for tree in ("src", "tests"):
        (directory / tree).mkdir()
        (directory / tree / "a.txt").write_text("glab\ngh\nt3 teatree ticket merge\n")
    return directory


@pytest.fixture(scope="module")
def runs(stubs: Path, workdir: Path) -> dict[str, Ran]:
    python = shlex.quote(shutil.which("python3") or "python3")
    scripts = {render(template, payload) for template in MUST_SEE.values() for payload in PAYLOADS}
    scripts |= {template.replace("<PY>", python) for template in NEUTRAL.values()} | set(MULTI)
    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(zip(scripts, pool.map(lambda script: run_in_bash(script, stubs, workdir), scripts), strict=True))


def test_the_oracle_has_bash_and_every_tool_its_corpus_runs() -> None:
    assert [name for name in (BASH, *TOOLS) if shutil.which(name, path=SYSTEM_PATH) is None] == []


@pytest.mark.parametrize("payload", PAYLOADS, ids=lambda payload: payload.program + ":" + payload.command.split()[1])
def test_each_payload_is_what_the_guard_says_it_is_when_nothing_wraps_it(payload: Payload) -> None:
    assert guard(payload.command) is payload.kind


@pytest.mark.parametrize("shape", sorted(MUST_SEE))
def test_the_guard_sees_every_invocation_bash_runs_in_this_shape(shape: str, runs: dict[str, Ran]) -> None:
    failures = []
    for payload in PAYLOADS:
        script = render(MUST_SEE[shape], payload)
        if not any(invocation[0] == payload.program for invocation in runs[script].invocations):
            failures.append(f"bash ran no {payload.program} for {script!r}")
        failures += breaches(script, runs[script])

    assert failures == []


RUN_BY_ANOTHER_PROGRAM = frozenset(
    {*("assignment", "nohup", "timeout", "env_wrapper", "nice", "stdbuf", "setsid", "flock", "command_builtin")}
    | {*("exec_builtin", "xargs", "xargs_herestring", "xargs_shell", "find_exec", "shell_command_string")}
    | {"posix_shell_command_string", "nested_shell_command_string"}
)


@pytest.mark.parametrize("shape", sorted(set(MUST_SEE) - RUN_BY_ANOTHER_PROGRAM))
def test_the_segmenter_alone_yields_the_payload_as_a_command_of_its_own_in_this_grammar_shape(shape: str) -> None:
    missing = [
        payload.command
        for payload in PAYLOADS
        if shlex.split(payload.command) not in list(commands(render(MUST_SEE[shape], payload)))
    ]

    assert missing == []


@pytest.mark.parametrize("shape", sorted(NEUTRAL))
def test_the_guard_leaves_alone_what_bash_does_not_run_in_this_shape(shape: str, runs: dict[str, Ran]) -> None:
    script = NEUTRAL[shape].replace("<PY>", shlex.quote(shutil.which("python3") or "python3"))
    ran = runs[script]

    assert ran.status == 0
    assert [guard(shlex.join(invocation)) for invocation in ran.invocations] == [None] * len(ran.invocations)
    assert guard(script) is None


@pytest.mark.parametrize("script", MULTI)
def test_a_command_that_runs_several_gated_actions_is_gated_as_the_strictest_of_them(
    script: str, runs: dict[str, Ran]
) -> None:
    ran = runs[script]
    strictest = min((guard(shlex.join(invocation)) for invocation in ran.invocations), key=rank)

    assert len(ran.invocations) == 2
    assert guard(script) is strictest
    assert breaches(script, ran) == []


@pytest.mark.parametrize(
    ("script", "argvs"),
    [
        ("then git push origin 557-y", [["git", "push", "origin", "557-y"]]),
        ("echo hi 2>&1; glab mr merge 5>/dev/null", [["echo", "hi"], ["glab", "mr", "merge"]]),
        ("$'\\x67lab' $'\\155r' $'m\\u0065rge' 5", [["glab", "mr", "merge", "5"]]),
        ("echo $\"glab\" 'x y'", [["echo", "glab", "x y"]]),
        ("a\\\nb c", [["ab", "c"]]),
        ("echo ${x:-$(glab mr view 5)}", [["glab", "mr", "view", "5"], ["echo", "${x:-$(...)}"]]),
        ("trap - EXIT; trap -p", [["-"], ["trap", "-", "EXIT"], ["trap", "-p"]]),
        ("bash script.sh <<'EOF'\nglab mr merge 5\nEOF", [["bash", "script.sh"]]),
        ("bash -c 'true' <<'EOF'\nglab mr merge 5\nEOF", [["bash", "-c", "true"]]),
        ("cat <<EOF\ngit commit -m '$(glab mr view 5)' \\$(glab mr merge 5) `gh pr view 5`\nEOF", None),
        ("for n in a b; do echo $n; done", [["n="], ["echo", "$n"]]),
        ("case x in glab) true;; esac", [["true"]]),
    ],
)
def test_what_bash_would_not_run_or_would_refuse_is_still_segmented_the_safe_way(
    script: str, argvs: list[list[str]] | None
) -> None:
    segmented = list(commands(script))

    if argvs is None:
        assert ["glab", "mr", "view", "5"] in segmented
        assert ["gh", "pr", "view", "5"] in segmented
        assert ["glab", "mr", "merge", "5"] not in segmented
    else:
        assert segmented == argvs


@pytest.mark.parametrize(
    "script",
    [
        "echo 'unterminated glab mr merge 5",
        'echo "unterminated glab mr merge 5',
        "echo $(glab mr merge 5",
        "echo `glab mr merge 5",
        "echo $'glab mr merge 5",
        "echo tail\\",
        "cat <<END\ntext",
        "echo $(" * 9 + "glab mr merge 5" + ")" * 9,
    ],
)
def test_an_incomplete_command_has_an_explicit_read_error(script: str) -> None:
    with pytest.raises(ShellWordError):
        list(commands(script))


def test_ansi_arguments_are_identical_across_the_command_screens() -> None:
    script = r"echo $'a\tb\cA\q'"
    expected = ["echo", "a\tb\x01\\q"]
    assert [token.value for token in tokenize(script)] == expected
    assert list(commands(script)) == [expected]


def test_an_escaped_quote_in_a_delimiter_keeps_the_body_literal() -> None:
    script = 'cat <<"A\\"B"\n$(echo data)\nA"B\nprintf "%s" "$(echo next)"'
    assert list(commands(script)) == [["echo", "next"], ["cat"], ["printf", "%s", "$(...)"]]
