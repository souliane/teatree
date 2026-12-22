# test-path: cross-cutting
# Exercises the hooks/scripts/verbatim_paste_gate.py handlers wired into
# hook_router.py (no src/teatree mirror), so it spans packages.
"""The publish gate that asks whether a body reproduces the operator.

The anti-vacuous proof this file exists for: with the operator's message in
the session transcript, NO registered PreToolUse handler refused a public issue body that
blockquoted it — a term list cleared it, because a term list has no
token for "this is someone's private message". That case is the first class
below, run against the whole registered chain rather than this gate alone.

The rest pin the postures the refusal rests on: every repository write is in
scope whatever the repository's visibility, UNKNOWN is announced rather than
reported clean, a fault in the gate itself never refuses, a local script fed by
a heredoc is not the published text, and a stored switch row that cannot disarm it.
"""

import ast
import json
from collections.abc import Callable, Iterator
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote_plus

import pytest

import hooks.scripts.hook_router as router
import hooks.scripts.verbatim_paste_gate as gate
from hooks.scripts import owner_prompts, quote_scanner_gate, secret_publish_gate
from hooks.scripts.loop_prompt_shape import LOOP_PROMPT
from teatree import paths
from teatree.generation import GENERATION_ENV
from teatree.hooks import _repo_visibility, verbatim_paste_surface
from teatree.hooks import verbatim_paste as vp
from teatree.paths import ResolvedDataDir, UnverifiedCanonicalDbAccessError
from tests._control_store import ControlStore
from tests._test_home import home_under

_SESSION = "sess-paste-4195"
_OPERATOR_MESSAGE = (
    "Stop pasting my chat messages into public issues verbatim. I want you to "
    "write the summary in your own words every single time, without exception."
)
_PUBLIC_POST = (
    'gh issue create --repo souliane/teatree --title "Post-mortem" '
    f'--body "## Why\n\nThe request was:\n\n> {_OPERATOR_MESSAGE}\n"'
)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "state"))


def _transcript(tmp_path: Path, *prompts: str) -> str:
    path = tmp_path / "transcript.jsonl"
    entries = [
        {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": p}} for p in prompts
    ]
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
    return str(path)


@pytest.fixture
def said(tmp_path: Path) -> str:
    return _transcript(tmp_path, _OPERATOR_MESSAGE)


@pytest.fixture
def private_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """``acme/private-notes`` the forge answers PRIVATE for."""
    monkeypatch.setattr(
        _repo_visibility,
        "probe_visibility",
        lambda slug: "PRIVATE" if slug in {"github.com/acme/private-notes", "gitlab.com/acme/private-notes"} else None,
    )
    return "acme/private-notes"


def _event(command: str, transcript_path: str = "") -> dict:
    return {
        "session_id": _SESSION,
        "transcript_path": transcript_path,
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }


def _run(command: str, transcript_path: str = "") -> tuple[bool, str]:
    out, err = StringIO(), StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        blocked = gate.handle_block_verbatim_operator_paste(_event(command, transcript_path))
    return blocked, err.getvalue()


def _chain_denies(command: str, transcript_path: str) -> bool:
    """True iff ANY registered PreToolUse handler refuses *command*."""
    out, err = StringIO(), StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        return any(handler(_event(command, transcript_path)) for handler in router._HANDLERS["PreToolUse"])


class TestRegisteredChainRefusesTheOperatorPaste:
    def test_some_registered_handler_denies_the_measured_body(self, said: str) -> None:
        assert _chain_denies(_PUBLIC_POST, said) is True

    def test_a_paraphrased_body_passes_the_whole_chain(self, said: str) -> None:
        paraphrased = (
            'gh issue create --repo souliane/teatree --title "Post-mortem" '
            '--body "The operator asked for their chat text to be summarised, never reproduced."'
        )
        assert _chain_denies(paraphrased, said) is False


class TestTheRefusal:
    def test_the_deny_names_the_span(self, said: str) -> None:
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            blocked = gate.handle_block_verbatim_operator_paste(_event(_PUBLIC_POST, said))
        assert blocked is True
        reason = json.loads(out.getvalue().strip())["hookSpecificOutput"]["permissionDecisionReason"]
        assert "pasting my chat messages into public issues" in reason

    def test_the_deny_names_the_offending_line_as_written(self, said: str) -> None:
        blocked, reason = _deny_reason(_PUBLIC_POST, said)
        assert blocked is True
        assert f'starting on this line: "> {_OPERATOR_MESSAGE}"' in reason

    def test_the_deny_names_the_line_where_a_multi_line_run_starts(self, tmp_path: Path) -> None:
        first, second = _OPERATOR_MESSAGE.split(". ", 1)
        body = f"Intro line of my own.\n\n> {first}.\n> {second}\n\nClosing line of my own."
        command = f"git commit -F - <<'EOF'\n{body}\nEOF"
        blocked, reason = _deny_reason(command, _transcript(tmp_path, _OPERATOR_MESSAGE))
        assert blocked is True
        assert f'starting on this line: "> {first}."' in reason

    def test_the_deny_is_recorded(self, said: str, tmp_path: Path) -> None:
        _run(_PUBLIC_POST, said)
        audit = (tmp_path / "state" / "verbatim-paste.jsonl").read_text(encoding="utf-8")
        assert json.loads(audit.strip())["decision"] == "blocked"


def _quoted_body_file(tmp_path: Path) -> Path:
    body = tmp_path / "body.md"
    body.write_text(f"## Why\n\n> {_OPERATOR_MESSAGE}\n", encoding="utf-8")
    return body


_ISSUE_URL = "https://gitlab.com/acme/private-notes/-/issues/7"
_NOTES_API = "https://gitlab.com/api/v4/projects/1/issues/7/notes"


class TestEveryRepositoryWriteIsInScope:
    """A commit message, a raw API write and the ``t3`` writers reach a repository like ``glab issue create``."""

    @pytest.mark.parametrize(
        "command",
        [
            f'git commit -m "> {_OPERATOR_MESSAGE}"',
            f'git -C /tmp commit --message "> {_OPERATOR_MESSAGE}"',
            f'git tag -a v1 -m "> {_OPERATOR_MESSAGE}"',
            f"glab api projects/1/issues/7/notes -X POST -f 'body=> {_OPERATOR_MESSAGE}'",
            f"gh api repos/acme/private-notes/issues/7/comments -f 'body=> {_OPERATOR_MESSAGE}'",
            f"glab mr update 7 --description '> {_OPERATOR_MESSAGE}'",
            f"t3 review post-comment acme/private-notes 7 '> {_OPERATOR_MESSAGE}'",
            f"t3 teatree ticket comment {_ISSUE_URL} --purpose status --body '> {_OPERATOR_MESSAGE}'",
            f"t3 teatree ticket create-sub --parent {_ISSUE_URL} --title t --description '> {_OPERATOR_MESSAGE}'",
        ],
        ids=[
            "commit-m",
            "commit-C-message",
            "tag-m",
            "glab-api",
            "gh-api",
            "glab-mr-update",
            "t3-review",
            "t3-ticket-comment",
            "t3-ticket-create-sub",
        ],
    )
    def test_an_inline_body_that_reproduces_the_owner_is_refused(self, said: str, command: str) -> None:
        assert _run(command, said)[0] is True

    @pytest.mark.parametrize(
        "template",
        [
            "git commit -F {body}",
            "git commit --file={body}",
            "glab issue create -R acme/private-notes --title t --description-file {body}",
            "t3 teatree publish comment " + _ISSUE_URL + " --body-file {body}",
            "t3 teatree publish issue-body " + _ISSUE_URL + " --body-file {body}",
            "t3 teatree ticket comment " + _ISSUE_URL + " --purpose status --body-file {body}",
            "t3 teatree ticket create-sub --parent " + _ISSUE_URL + " --title t --description-file {body}",
        ],
        ids=[
            "commit-F",
            "commit-file",
            "glab-description-file",
            "t3-publish-comment",
            "t3-publish-issue-body",
            "t3-ticket-comment",
            "t3-ticket-create-sub",
        ],
    )
    def test_a_body_file_that_reproduces_the_owner_is_refused(self, said: str, tmp_path: Path, template: str) -> None:
        assert _run(template.format(body=_quoted_body_file(tmp_path)), said)[0] is True

    def test_a_forge_bound_curl_write_is_refused(self, said: str) -> None:
        body = json.dumps({"body": f"> {_OPERATOR_MESSAGE}"})
        url = "https://gitlab.com/api/v4/projects/1/issues/7/notes"
        command = f"curl -X POST {url} -H 'Content-Type: application/json' -d '{body}'"
        assert _run(command, said)[0] is True

    @pytest.mark.parametrize(
        "command",
        [
            f"curl -X POST {_NOTES_API} -d 'body=> {_OPERATOR_MESSAGE}'",
            f"curl --request POST --data-urlencode 'body=> {_OPERATOR_MESSAGE}' {_NOTES_API}",
            f"curl -X POST {_NOTES_API} -d 'body={quote_plus('> ' + _OPERATOR_MESSAGE)}'",
            f"python3 -c \"import requests; requests.post('{_NOTES_API}', data={{'body': '> {_OPERATOR_MESSAGE}'}})\"",
            f"python3 -c \"import requests; requests.post('{_NOTES_API}', json={{'body': '> {_OPERATOR_MESSAGE}'}})\"",
        ],
        ids=["curl-form", "curl-urlencode", "curl-percent-encoded", "python-form", "python-json"],
    )
    def test_a_form_or_script_body_that_reproduces_the_owner_is_refused(self, said: str, command: str) -> None:
        assert _run(command, said)[0] is True

    def test_a_paraphrased_form_body_passes(self, said: str) -> None:
        command = f"curl -X POST {_NOTES_API} -d 'body=> The summary is written in the author voice.'"
        assert _run(command, said)[0] is False

    def test_a_paraphrased_commit_passes(self, said: str) -> None:
        assert _run('git commit -m "fix(hooks): summarise requests in the author voice"', said)[0] is False

    @pytest.mark.parametrize(
        "command",
        [
            f"t3 teatree notify send '> {_OPERATOR_MESSAGE}'",
            f"curl -X POST https://slack.com/api/chat.postMessage -d 'text=> {_OPERATOR_MESSAGE}'",
        ],
        ids=["t3-notify", "slack-curl"],
    )
    def test_a_chat_message_is_not_a_repository_surface(self, said: str, command: str) -> None:
        assert _run(command, said)[0] is False

    def test_a_non_publish_command_is_ignored(self, said: str) -> None:
        assert _run(f'echo "> {_OPERATOR_MESSAGE}"', said)[0] is False

    def test_a_read_that_quotes_a_write_verb_is_ignored(self, said: str) -> None:
        assert _run(f"grep -rn 'git commit -m \"> {_OPERATOR_MESSAGE}\"' .", said)[0] is False

    def test_a_non_bash_tool_is_ignored(self, said: str) -> None:
        payload = {"session_id": _SESSION, "tool_name": "Edit", "tool_input": {"new_string": _OPERATOR_MESSAGE}}
        assert gate.handle_block_verbatim_operator_paste(payload) is False


class TestVisibilityIsNotAnExemption:
    """The owner's words stay off a private repository too; only a term list cares who can read the repo."""

    def test_a_private_target_that_reproduces_the_owner_is_refused(self, said: str, private_repo: str) -> None:
        assert _run(_PUBLIC_POST.replace("souliane/teatree", private_repo), said)[0] is True

    def test_a_private_commit_that_reproduces_the_owner_is_refused(self, said: str, private_repo: str) -> None:
        command = f'git commit -m "> {_OPERATOR_MESSAGE}"'
        with patch.object(_repo_visibility, "slug_for_cwd", return_value=f"gitlab.com/{private_repo}"):
            assert _run(command, said)[0] is True

    def test_the_quote_scanner_leaves_a_private_target_to_this_gate(self, said: str, private_repo: str) -> None:
        post = (
            f"glab issue create -R {private_repo} --title t "
            f"--description 'Context. The user said: \"{_OPERATOR_MESSAGE}\"'"
        )
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            quote_scanner_denied = quote_scanner_gate.handle_quote_scanner_pretool(_event(post, said))

        assert quote_scanner_denied is False
        assert _run(post, said)[0] is True


class TestUnknownIsAnnouncedNotSilent:
    def test_an_unreadable_transcript_allows_but_says_it_could_not_check(self, tmp_path: Path) -> None:
        blocked, stderr = _run(_PUBLIC_POST, str(tmp_path / "missing.jsonl"))
        assert blocked is False
        assert "could NOT check" in stderr

    def test_the_unknown_outcome_is_recorded(self, tmp_path: Path) -> None:
        _run(_PUBLIC_POST, str(tmp_path / "missing.jsonl"))
        audit = (tmp_path / "state" / "verbatim-paste.jsonl").read_text(encoding="utf-8")
        assert json.loads(audit.strip())["outcome"] == vp.UNKNOWN


class TestUnresolvableBodyIsUnknownNotClean:
    """#4195 review finding: a sentinel-carrying payload must not silently scan clean."""

    _UNRESOLVABLE = (
        'gh issue create --repo souliane/teatree --title "Post-mortem" --body-file /nonexistent/does-not-exist.md'
    )

    def test_a_missing_body_file_is_unknown_not_a_silent_clean(self, said: str) -> None:
        blocked, stderr = _run(self._UNRESOLVABLE, said)
        assert blocked is False
        assert "could NOT check" in stderr

    def test_the_unresolvable_body_outcome_is_recorded_as_unknown(self, said: str, tmp_path: Path) -> None:
        _run(self._UNRESOLVABLE, said)
        audit = (tmp_path / "state" / "verbatim-paste.jsonl").read_text(encoding="utf-8")
        assert json.loads(audit.strip())["outcome"] == vp.UNKNOWN


class TestEscapes:
    def test_the_env_prefix_override_cannot_pass_a_private_target_and_is_never_printed(
        self, said: str, private_repo: str
    ) -> None:
        private_post = _PUBLIC_POST.replace("souliane/teatree", private_repo)
        out, err = StringIO(), StringIO()

        with patch("sys.stdout", out), patch("sys.stderr", err):
            blocked = gate.handle_block_verbatim_operator_paste(_event(f"ALLOW_VERBATIM_PASTE=1 {private_post}", said))

        assert blocked is True
        assert "ALLOW_VERBATIM_PASTE" not in out.getvalue() + err.getvalue()

    def test_the_env_prefix_override_cannot_publish_publicly(self, said: str, tmp_path: Path) -> None:
        blocked, stderr = _run(f"ALLOW_VERBATIM_PASTE=1 {_PUBLIC_POST}", said)
        assert blocked is True
        assert "ALLOW_VERBATIM_PASTE" not in stderr
        audit = (tmp_path / "state" / "verbatim-paste.jsonl").read_text(encoding="utf-8")
        assert json.loads(audit.strip())["decision"] == "blocked"

    def test_process_env_override_cannot_publish_publicly(self, said: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ALLOW_VERBATIM_PASTE", "1")
        assert _run(_PUBLIC_POST, said)[0] is True

    def test_a_stored_false_switch_row_does_not_disable_the_gate(self, said: str, control_store: ControlStore) -> None:
        control_store.set_settings({"verbatim_paste_gate_enabled": False})
        assert _run(_PUBLIC_POST, said)[0] is True


class TestAWriteThatCannotBeEvaluatedIsRefused:
    """A classified repository write the gate fails to judge is refused; any other error passes loudly."""

    @pytest.mark.parametrize(
        "command",
        [_PUBLIC_POST, f"t3 teatree ticket comment {_ISSUE_URL} --purpose status --body x"],
        ids=["glab-issue-create", "t3-ticket-comment"],
    )
    def test_an_error_while_judging_a_repository_write_refuses_it(self, said: str, command: str) -> None:
        with patch.object(vp, "scan_body", side_effect=RuntimeError("boom")):
            blocked, reason = _deny_reason(command, said)

        assert blocked is True
        assert "could not be checked" in reason
        assert "RuntimeError" in reason

    def test_an_error_on_a_command_that_writes_to_no_repository_passes(self, said: str) -> None:
        with patch.object(vp, "scan_body", side_effect=RuntimeError("boom")):
            assert _run("ls -la", said) == (False, "")

    def test_an_error_before_the_command_is_classified_passes_loudly(self, said: str) -> None:
        err = StringIO()
        with (
            patch("sys.stderr", err),
            patch.object(gate, "_run_verbatim_paste_pretool", side_effect=RuntimeError("boom")),
        ):
            blocked = gate.handle_block_verbatim_operator_paste(_event(_PUBLIC_POST, said))

        assert blocked is False
        assert "NOT a clean scan" in err.getvalue()


class TestALocalScriptIsNotThePublishedText:
    """A heredoc fed to a local interpreter is the script that edits files, not text a repository receives."""

    _QUOTED_SENTENCE = "That file is the only list of colours for the parcel labels and every open shelf"

    def _owner(self, tmp_path: Path) -> str:
        return _transcript(tmp_path, f"Read this line again: {self._QUOTED_SENTENCE}. Point it at the table.")

    def _edit_then_commit(self, interpreter: str) -> str:
        return (
            f"{interpreter} - <<'EOF'\n"
            "from pathlib import Path\n"
            'p = Path("SKILL.md")\n'
            f'p.write_text(p.read_text().replace("{self._QUOTED_SENTENCE}", "The table is the source"))\n'
            "EOF\n"
            'git commit -q -m "docs: the changelog is the generated file" && '
            'gh pr create --title "docs: the changelog is the generated file" --body "The skill pointed at a file."'
        )

    @pytest.mark.parametrize("interpreter", ["/usr/bin/python3 -I", "uv run python", "cd /tmp && python3"])
    def test_a_file_editing_script_before_a_commit_passes(self, tmp_path: Path, interpreter: str) -> None:
        assert _run(self._edit_then_commit(interpreter), self._owner(tmp_path))[0] is False

    def test_a_plain_local_script_with_nothing_else_passes(self, tmp_path: Path) -> None:
        command = (
            f"python3 - <<'EOF'\nprint('{self._QUOTED_SENTENCE}')\nEOF\n"
            'git commit -m "docs: the changelog is the generated file"'
        )
        assert _run(command, self._owner(tmp_path))[0] is False

    _SCRIPT = f'print("> {_OPERATOR_MESSAGE}")'
    _INLINE_COMMIT = 'git commit -m "docs: x"'
    _KEPT = (
        pytest.param("printf x | python3 - <<'EOF'\n{script}\nEOF\n" + _INLINE_COMMIT, id="piped-into-the-script"),
        pytest.param("git commit -m \"$(python3 - <<'EOF'\n{script}\nEOF\n)\"", id="substituted"),
        pytest.param("python3 - <<'EOF'\n{script}\nEOF\ngit commit -F -", id="stdin-body"),
        pytest.param("python3 - <<'EOF'\n{script}\nEOF\ngit commit -F-", id="stdin-body-attached"),
        pytest.param("python3 - <<'EOF'\n{script}\nEOF\ngit commit -F /tmp/m.txt", id="file-body"),
        pytest.param("python3 - <<'EOF'\n{script}\nEOF\ngit commit -Fm.txt", id="file-body-attached"),
        pytest.param("python3 - <<'EOF'\n{script}\nEOF\ngit commit -qF m.txt", id="file-body-clustered"),
        pytest.param(
            "python3 - <<'EOF'\n{script}\nEOF\ngh pr create --title t --body-file=/tmp/b.md", id="body-file-equals"
        ),
        pytest.param(
            "python3 - <<'EOF'\n{script}\nEOF\ngh api repos/a/b/issues/1/comments -F body=@/tmp/b.md",
            id="api-field-from-a-file",
        ),
        pytest.param(
            "python3 - <<'EOF'\n{script}\nEOF\ngh api repos/a/b/issues/1/comments --field body=x", id="api-field"
        ),
        pytest.param(
            "python3 - <<'EOF'\n{script}\nEOF\ngh issue create -R a/b --title t --template bug.md", id="template"
        ),
        pytest.param(
            "python3 - <<'EOF'\n{script}\nEOF\ngh issue create -R acme/private-notes --title t --body \"$BODY\"",
            id="variable-body",
        ),
        pytest.param(
            "python3 - <<'EOF'\nimport subprocess\n{script}\nEOF\n" + _INLINE_COMMIT, id="script-starts-a-process"
        ),
        pytest.param("python3 - <<'EOF'\nimport os\nos.system('x')\n{script}\nEOF\n" + _INLINE_COMMIT, id="os-system"),
        pytest.param(
            "python3 - <<'EOF'\nimport urllib.request\n{script}\nEOF\n" + _INLINE_COMMIT, id="script-opens-a-connection"
        ),
        pytest.param(
            "node - <<'EOF'\nrequire('child_process')\n{script}\nEOF\n" + _INLINE_COMMIT, id="node-child-process"
        ),
        pytest.param("ruby - <<'EOF'\n`date`\n{script}\nEOF\n" + _INLINE_COMMIT, id="ruby-backtick"),
        pytest.param("bash -s <<'EOF'\n{script}\nEOF\n" + _INLINE_COMMIT, id="shell-script"),
    )

    @pytest.mark.parametrize("command", _KEPT)
    def test_a_script_whose_output_can_reach_a_repository_write_stays_in_the_scan(self, command: str) -> None:
        command = command.format(script=self._SCRIPT)
        assert verbatim_paste_surface._without_local_scripts(command) == command

    @pytest.mark.parametrize(
        "command",
        [
            pytest.param("python3 - <<'EOF'\n{script}\nEOF\ngit commit -F -", id="stdin-body"),
            pytest.param("python3 - <<'EOF'\n{script}\nEOF\ngit commit -Fm.txt", id="file-body-attached"),
            pytest.param(
                "python3 - <<'EOF'\nimport subprocess\n{script}\nEOF\n" + _INLINE_COMMIT,
                id="script-starts-a-process",
            ),
        ],
    )
    def test_a_kept_script_carrying_the_operators_words_is_refused(self, said: str, command: str) -> None:
        assert _run(command.format(script=self._SCRIPT), said)[0] is True

    def test_a_commit_message_fed_by_heredoc_is_still_refused(self, said: str) -> None:
        assert _run(f"git commit -F - <<'EOF'\nfix: x\n\n> {_OPERATOR_MESSAGE}\nEOF", said)[0] is True

    def test_a_commit_message_built_from_a_heredoc_substitution_is_still_refused(self, said: str) -> None:
        command = f"git commit -m \"$(cat <<'EOF'\nfix: x\n\n> {_OPERATOR_MESSAGE}\nEOF\n)\""
        assert _run(command, said)[0] is True

    def test_only_the_local_script_is_left_out_beside_a_heredoc_commit_message(self, said: str) -> None:
        command = (
            "python3 - <<'EOF'\nprint('editing files')\nEOF\n"
            f"git commit -F - <<'MSG'\nfix: x\n\n> {_OPERATOR_MESSAGE}\nMSG"
        )
        assert _run(command, said)[0] is True


def _attended(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_AGENT_SDK_VERSION", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("CLAUDECODE", "1")


def _worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_AGENT_SDK_VERSION", "0.1.0")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-py")
    monkeypatch.delenv("CLAUDECODE", raising=False)


_LANES = pytest.mark.parametrize("lane", [_attended, _worker], ids=["attended", "factory-worker"])


def _deny_reason(command: str, transcript_path: str) -> tuple[bool, str]:
    out, err = StringIO(), StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        blocked = gate.handle_block_verbatim_operator_paste(_event(command, transcript_path))
    payload = out.getvalue().strip()
    return blocked, json.loads(payload)["hookSpecificOutput"]["permissionDecisionReason"] if payload else ""


def _unresolvable_audit_home() -> Path:
    raise UnverifiedCanonicalDbAccessError(Path("/unregistered/clone"))


class TestAPluginRunningFromAnUnregisteredCloneStillJudgesTheText:
    """A host session's hooks run from a primary clone no ``FACTORY_CLONE_DIR`` registers, whatever its cwd."""

    _UNKNOWN_COMMIT = "git commit -F /nonexistent/message.txt"

    @pytest.fixture(autouse=True)
    def ledger(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
        clone = tmp_path / "installed-clone"
        (clone / ".git").mkdir(parents=True)
        home = home_under(tmp_path)
        for name in ("T3_DATA_DIR", "XDG_DATA_HOME", "FACTORY_CLONE_DIR", GENERATION_ENV):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(paths, "CODE_REPO_ROOT", clone)
        monkeypatch.delitem(vars(paths), "DATA_DIR", raising=False)
        ResolvedDataDir.reset_cache()
        with pytest.raises(UnverifiedCanonicalDbAccessError):
            _ = paths.DATA_DIR
        yield home / ".local" / "share" / "teatree" / "verbatim-paste.jsonl"
        ResolvedDataDir.reset_cache()

    @_LANES
    def test_ordinary_text_passes(self, said: str, lane: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
        lane(monkeypatch)
        assert _run('git commit -m "fix: the parser keeps trailing spaces"', said) == (False, "")

    @_LANES
    def test_a_body_it_cannot_read_passes_as_unknown_and_is_audited(
        self, said: str, lane: Callable, monkeypatch: pytest.MonkeyPatch, ledger: Path
    ) -> None:
        lane(monkeypatch)
        blocked, stderr = _run(self._UNKNOWN_COMMIT, said)
        assert blocked is False
        assert "could NOT check" in stderr
        assert json.loads(ledger.read_text(encoding="utf-8").strip())["outcome"] == vp.UNKNOWN

    @_LANES
    def test_the_operators_words_are_held_for_what_they_say(
        self, said: str, lane: Callable, monkeypatch: pytest.MonkeyPatch, ledger: Path
    ) -> None:
        lane(monkeypatch)
        blocked, reason = _deny_reason(_PUBLIC_POST, said)
        assert blocked is True
        assert "pasting my chat messages into public issues" in reason
        assert "could not be checked" not in reason
        assert json.loads(ledger.read_text(encoding="utf-8").strip())["decision"] == "blocked"

    @_LANES
    def test_an_audit_home_that_cannot_be_resolved_never_refuses_an_unchecked_commit(
        self, said: str, lane: Callable, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lane(monkeypatch)
        monkeypatch.setattr(vp, "shared_hook_state_root", _unresolvable_audit_home)
        blocked, stderr = _run(self._UNKNOWN_COMMIT, said)
        assert blocked is False
        assert "could NOT check" in stderr

    @_LANES
    def test_an_audit_home_that_cannot_be_resolved_still_refuses_the_operators_words(
        self, said: str, lane: Callable, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lane(monkeypatch)
        monkeypatch.setattr(vp, "shared_hook_state_root", _unresolvable_audit_home)
        blocked, reason = _deny_reason(_PUBLIC_POST, said)
        assert blocked is True
        assert "pasting my chat messages into public issues" in reason


class TestTheOperatorsWordsComeFromTheTranscript:
    def test_a_message_older_than_twenty_five_newer_ones_still_counts(self, tmp_path: Path) -> None:
        newer = [f"filler message number {index} " + " ".join(["pad"] * 10) for index in range(30)]
        assert _run(_PUBLIC_POST, _transcript(tmp_path, _OPERATOR_MESSAGE, *newer))[0] is True

    def test_words_older_than_the_read_window_are_not_history(self, tmp_path: Path) -> None:
        newer = "please keep going with the ticket"
        transcript = _transcript(tmp_path, _OPERATOR_MESSAGE, newer)
        newest_line = len(Path(transcript).read_text(encoding="utf-8").splitlines()[-1]) + 1

        with patch.object(owner_prompts, "OWNER_WORDS_WINDOW_BYTES", newest_line):
            assert _run(_PUBLIC_POST, transcript)[0] is False

    def test_a_message_sent_while_a_turn_ran_counts(self, tmp_path: Path) -> None:
        path = tmp_path / "transcript.jsonl"
        queued = {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "prompt": _OPERATOR_MESSAGE,
                "commandMode": "prompt",
                "origin": {"kind": "human"},
                "humanTurn": True,
            },
        }
        path.write_text(json.dumps(queued) + "\n", encoding="utf-8")

        assert _run(_PUBLIC_POST, str(path))[0] is True

    def test_a_bare_loop_tick_is_not_operator_speech(self, tmp_path: Path) -> None:
        transcript = _transcript(tmp_path, LOOP_PROMPT)
        assert (
            _run(
                f"gh issue create --repo souliane/teatree --title t --body '> {LOOP_PROMPT} {LOOP_PROMPT}'", transcript
            )[0]
            is False
        )

    def test_harness_ambient_context_is_not_the_operators_words(self, tmp_path: Path) -> None:
        ambient = f"<system-reminder>{_OPERATOR_MESSAGE}</system-reminder>\nplease continue with the ticket"
        assert _run(_PUBLIC_POST, _transcript(tmp_path, ambient))[0] is False


_VENDOR_ROOT = Path(__file__).resolve().parents[1]

#: The visibility carve-out and term-list gates. The verbatim gate shares no code with them, so retiring
#: any of them can never switch it off by an import that fails.
_NOT_IMPORTED = frozenset(
    {
        "teatree.hooks.public_visibility",
        "teatree.hooks.leak_policy",
        "teatree.hooks.publish_destination",
        "teatree.hooks.publish_surface",
        "teatree.hooks.quote_scanner",
    }
)


#: Every gate refuses through this one module, whose audited escape and breaker reach far beyond any single gate.
#: Following it would say nothing about this gate.
_NOT_FOLLOWED = frozenset({"hooks.scripts.pretooluse_deny"})


def _module_file(name: str) -> Path | None:
    parts = name.split(".")
    base = _VENDOR_ROOT / "src" if parts[0] == "teatree" else _VENDOR_ROOT
    for candidate in (base.joinpath(*parts).with_suffix(".py"), base.joinpath(*parts, "__init__.py")):
        if candidate.is_file():
            return candidate
    return None


def _imported_names(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _reachable_modules(*roots: str) -> set[str]:
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in seen or name in _NOT_FOLLOWED or (path := _module_file(name)) is None:
            continue
        seen.add(name)
        pending.extend(_imported_names(path))
    return seen


class TestTheGateStandsAlone:
    def test_no_module_it_reaches_belongs_to_the_term_list_or_visibility_gates(self) -> None:
        reached = _reachable_modules("hooks.scripts.verbatim_paste_gate")

        assert "teatree.hooks.verbatim_paste" in reached
        assert reached & _NOT_IMPORTED == set()


#: The names that resolve the data dir from the running code's own checkout identity.
_CHECKOUT_IDENTITY_RESOLVERS = frozenset({"hook_state_root", "data_dir_root", "DATA_DIR", "CODE_REPO_ROOT"})
_RESOLVER_HOMES = frozenset({"teatree.paths", "teatree.hooks._hook_state"})


def _referenced_names(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name.rsplit(".", 1)[-1])
    return names


class TestTheGateResolvesItsAuditHomeOneWay:
    def test_no_module_it_reaches_resolves_the_data_dir_from_its_own_checkout(self) -> None:
        offenders = {
            name: hits
            for name in _reachable_modules("hooks.scripts.verbatim_paste_gate") - _RESOLVER_HOMES
            if (path := _module_file(name)) is not None
            and (hits := _referenced_names(path) & _CHECKOUT_IDENTITY_RESOLVERS)
        }
        assert offenders == {}


class TestWiring:
    def test_the_gate_is_registered(self) -> None:
        assert gate.handle_block_verbatim_operator_paste in router._HANDLERS["PreToolUse"]

    def test_the_gate_runs_after_the_secret_gate(self) -> None:
        chain = router._HANDLERS["PreToolUse"]
        assert chain.index(gate.handle_block_verbatim_operator_paste) > chain.index(
            secret_publish_gate.handle_block_secret_in_publish
        )
