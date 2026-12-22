import io
import json
import os
import shutil
import subprocess
import sys
from http.client import BadStatusLine, CannotSendRequest, IncompleteRead
from pathlib import Path
from types import SimpleNamespace

import pytest

from teatree.config.cold_reader import SettingRead
from teatree.core.push.factory_commit_identity import CommitIdentity
from teatree.hooks import bot_push_gate, forge_account
from teatree.hooks.remote_holds import RemoteHoldings


def _the_bot_signs() -> None:
    return None


def _git(repo: Path, *args: str) -> str:
    executable = shutil.which("git") or "/usr/bin/git"
    return subprocess.run(
        [executable, "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _push_repo(repo: Path, *, author: str, base_author: str = "build-bot") -> tuple[str, str]:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", base_author)
    _git(repo, "config", "user.email", f"{base_author}@users.noreply.github.com")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", "user.name", author)
    _git(repo, "config", "user.email", f"{author}@users.noreply.github.com")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "new")
    return base, _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "case",
    [
        ("https://github.com/build-bot/engine.git", "build-bot", "build-bot", 0),
        ("https://github.com/build-bot/engine.git", "build-bot", "person", 1),
        ("https://github.com/build-bot/engine.git", "person", "build-bot", 1),
        ("https://github.com/team/engine.git", "person", "person", 0),
        ("https://github.com/build-bot/engine.git", "build-bot", "", 1),
    ],
)
def test_a_push_to_a_bot_namespace_needs_the_bot_credential_and_the_bot_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: tuple[str, str, str, int]
) -> None:
    remote, author, login, refused = case
    base, head = _push_repo(tmp_path, author=author)
    monkeypatch.setattr(
        bot_push_gate.cold_reader,
        "read_setting_confirmed",
        lambda key: SettingRead({"github.com": ["build-bot"]}, readable=True),
    )
    monkeypatch.setattr(bot_push_gate, "_credential_login", lambda forge, host, url, token, **kwargs: login)
    monkeypatch.setattr(
        bot_push_gate,
        "remote_holdings",
        lambda repo, remote_url, remote_name, reported_shas, env_override, forge: RemoteHoldings(
            tips=(base,), listed=True
        ),
    )

    error = bot_push_gate.bot_push_error(
        repo=tmp_path, remote=("origin", remote), refs=([(head, base)], False), signer=_the_bot_signs
    )

    assert bool(error) == bool(refused), error


def test_the_command_line_checks_only_the_ambient_credential(capsys: pytest.CaptureFixture[str]) -> None:
    assert bot_push_gate.main(["origin", _BOT_REMOTE]) == 2
    assert "--verify-ambient" in capsys.readouterr().err


def test_proposed_commit_requires_bot_author_and_committer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _push_repo(tmp_path, author="build-bot")
    _arm_bot_gate(monkeypatch)
    assert bot_push_gate.bot_proposed_commit_error(tmp_path, _BOT_REMOTE, signer=_the_bot_signs) == ""
    _git(tmp_path, "config", "user.name", "person")
    assert "must be authored and committed as the bot login build-bot" in bot_push_gate.bot_proposed_commit_error(
        tmp_path, _BOT_REMOTE, signer=_the_bot_signs
    )


def test_proposed_commit_takes_the_given_signer_in_place_of_the_bot_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _push_repo(tmp_path, author="build-bot")
    _git(tmp_path, "config", "user.name", "An Owner")
    _git(tmp_path, "config", "user.email", "an.owner@work.example.test")
    _arm_bot_gate(monkeypatch)
    owner = CommitIdentity.parse("An Owner <an.owner@work.example.test>")
    assert bot_push_gate.bot_proposed_commit_error(tmp_path, _BOT_REMOTE, signer=lambda: owner) == ""
    assert "must be authored and committed as the bot login build-bot" in bot_push_gate.bot_proposed_commit_error(
        tmp_path, _BOT_REMOTE, signer=_the_bot_signs
    )
    _git(tmp_path, "config", "user.name", "person")
    assert f"must be authored and committed as {owner}" in bot_push_gate.bot_proposed_commit_error(
        tmp_path, _BOT_REMOTE, signer=lambda: owner
    )


@pytest.mark.parametrize(
    "case",
    [
        ("https://github.com/build-bot/engine.git", "github.com", "github", "GH_TOKEN"),
        ("https://gitlab.example.test/build-bot/engine.git", "gitlab.example.test", "gitlab", "GITLAB_TOKEN"),
    ],
)
def test_routed_bot_token_lists_private_remote_before_scanning_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: tuple[str, str, str, str]
) -> None:
    remote, host, forge, token_name = case
    base, head = _push_repo(tmp_path, author="build-bot", base_author="person")
    monkeypatch.setattr(
        bot_push_gate.cold_reader,
        "read_setting_confirmed",
        lambda key: SettingRead({host: ["build-bot"]}, readable=True),
    )

    def credential_login(actual_forge: str, actual_host: str, url: str, token: str, *, repo: Path) -> str:
        assert (actual_forge, actual_host, url, token) == (forge, host, remote, "bot-key")
        assert repo == tmp_path
        return "build-bot"

    monkeypatch.setattr(bot_push_gate, "_credential_login", credential_login)

    def holdings(
        repo: Path,
        *,
        remote_url: str,
        remote_name: str,
        reported_shas: tuple[str, ...],
        env_override: dict[str, str],
        forge: object,
    ) -> RemoteHoldings:
        assert env_override == {token_name: "bot-key"}
        return RemoteHoldings(tips=(base,), listed=True)

    monkeypatch.setattr(bot_push_gate, "remote_holdings", holdings)

    assert (
        bot_push_gate.bot_push_error(
            repo=tmp_path,
            remote=("origin", remote),
            refs=([(head, "")], True),
            signer=_the_bot_signs,
            token="bot-key",
        )
        == ""
    )


def test_credential_probe_uses_the_username_in_the_push_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    helper = tmp_path / "credential-helper"
    helper.write_text(
        "#!/bin/sh\n"
        '[ "$1" = get ] || exit 1\n'
        'case "$(cat)" in\n'
        "  *username=oauth2*) printf 'username=oauth2\\npassword=bot-key\\n' ;;\n"
        "  *) printf 'username=person\\npassword=person-key\\n' ;;\n"
        "esac\n"
    )
    helper.chmod(0o755)
    _git(tmp_path, "config", "credential.helper", str(helper))
    logins = {"Bearer bot-key": "build-bot", "Bearer person-key": "person"}
    monkeypatch.setattr(forge_account, "HTTPSConnection", _fake_connection(200, [], logins=logins))
    monkeypatch.chdir(tmp_path)

    assert (
        bot_push_gate._credential_login(
            "github",
            "github.com",
            "https://oauth2@github.com/build-bot/engine.git",  # privacy-scan:allow synthetic URL userinfo
        )
        == "build-bot"
    )
    assert (
        bot_push_gate._credential_login(
            "github",
            "github.com",
            "https://person:person-key@github.com/build-bot/engine.git",  # privacy-scan:allow synthetic URL userinfo
            "bot-key",
        )
        == ""
    )


def _fake_connection(
    status: int,
    observed: list[tuple[str, float, str, dict[str, str]]],
    *,
    error: Exception | None = None,
    logins: dict[str, str] | None = None,
) -> type:
    class FakeConnection:
        def __init__(self, host: str, *, timeout: float) -> None:
            self.host = host
            self.timeout = timeout

        def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
            observed.append((self.host, self.timeout, path, headers))
            self.login = (logins or {}).get(headers["Authorization"], "build-bot")

        def getresponse(self) -> SimpleNamespace:
            if error is not None:
                raise error
            body = io.BytesIO(json.dumps({"username": self.login, "login": self.login}).encode())
            return SimpleNamespace(status=status, read=body.read)

        def close(self) -> None:
            pass

    return FakeConnection


@pytest.mark.parametrize(
    ("forge", "host", "asked"),
    [
        ("gitlab", "gitlab.example.test", ("gitlab.example.test", "/api/v4/user")),
        ("github", "github.com", ("api.github.com", "/user")),
        ("github", "github.example.test", ("github.example.test", "/api/v3/user")),
    ],
)
def test_the_credential_probe_asks_the_forge_s_own_api_and_starts_no_program(
    monkeypatch: pytest.MonkeyPatch, forge: str, host: str, asked: tuple[str, str]
) -> None:
    def no_program(argv: list[str], **kwargs: object) -> object:
        raise AssertionError(argv)

    observed: list[tuple[str, float, str, dict[str, str]]] = []
    monkeypatch.setattr(bot_push_gate, "run_allowed_to_fail", no_program)
    monkeypatch.setattr(forge_account, "HTTPSConnection", _fake_connection(200, observed))

    login = bot_push_gate._credential_login(forge, host, f"https://{host}/build-bot/engine.git", "bot-key")

    assert login == "build-bot"
    [(api, timeout, path, headers)] = observed
    assert (api, path) == asked
    assert timeout == forge_account.PROBE_TIMEOUT_SECONDS
    assert headers["Authorization"] == "Bearer bot-key"


def test_gitlab_credential_probe_refuses_failed_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forge_account, "HTTPSConnection", _fake_connection(401, []))

    assert (
        bot_push_gate._credential_login(
            "gitlab", "gitlab.example.test", "https://gitlab.example.test/build-bot/engine.git", "bot-key"
        )
        == ""
    )


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("connection refused"),
        TimeoutError("timed out"),
        BadStatusLine("garbage"),
        IncompleteRead(b"{"),
        CannotSendRequest("busy"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_gitlab_credential_probe_refuses_a_transport_failure(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    monkeypatch.setattr(forge_account, "HTTPSConnection", _fake_connection(200, [], error=error))

    assert (
        bot_push_gate._credential_login(
            "gitlab", "gitlab.example.test", "https://gitlab.example.test/build-bot/engine.git", "bot-key"
        )
        == ""
    )


def test_bot_push_gate_imports_without_third_party_packages() -> None:
    src = Path(bot_push_gate.__file__).resolve().parents[2]
    probe = (
        "import sys\n"
        "sys.modules['httpx'] = None\n"
        "sys.modules['django'] = None\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import teatree.hooks.bot_push_gate\n"
        "print('imported')\n"
    )

    result = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(src)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={"PATH": "/usr/bin:/bin"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "imported"


@pytest.mark.parametrize(("login", "expected"), [("build-bot", 0), ("person", 1), ("", 1)])
def test_ambient_gitlab_token_must_authenticate_as_a_declared_bot(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], login: str, expected: int
) -> None:
    monkeypatch.setenv("GITLAB_TOKEN", "ambient-key")
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example.test")
    monkeypatch.setattr(bot_push_gate, "_bot_logins", lambda host: frozenset({"build-bot"}))
    monkeypatch.setattr(bot_push_gate, "_credential_login", lambda forge, host, url, token: login)

    assert bot_push_gate.main(["--verify-ambient"]) == expected
    if expected:
        assert "bot credential" in capsys.readouterr().err


def test_ambient_gitlab_token_refuses_unreadable_bot_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITLAB_TOKEN", "ambient-key")
    monkeypatch.setattr(bot_push_gate, "_bot_logins", lambda host: None)

    assert bot_push_gate.main(["--verify-ambient"]) == 1


_BOT_REMOTE = "https://github.com/build-bot/engine.git"
_NOREPLY = "@users.noreply.github.com"
_NOT_THE_BOT = f"person{_NOREPLY}"


def _arm_bot_gate(monkeypatch: pytest.MonkeyPatch, *, base: str = "", login: str = "build-bot") -> None:
    monkeypatch.setattr(
        bot_push_gate.cold_reader,
        "read_setting_confirmed",
        lambda key: SettingRead({"github.com": ["build-bot"]}, readable=True),
    )
    monkeypatch.setattr(bot_push_gate, "_credential_login", lambda forge, host, url, token, **kwargs: login)
    monkeypatch.setattr(
        bot_push_gate,
        "remote_holdings",
        lambda repo, remote_url, remote_name, reported_shas, env_override, forge: RemoteHoldings(
            tips=(base,), listed=True
        ),
    )


@pytest.mark.parametrize(
    "identity",
    [
        {"GIT_AUTHOR_NAME": "person"},
        {"GIT_COMMITTER_NAME": "person"},
        {"GIT_AUTHOR_EMAIL": _NOT_THE_BOT},
        {"GIT_COMMITTER_EMAIL": _NOT_THE_BOT},
    ],
    ids=["author-name", "committer-name", "author-email", "committer-email"],
)
def test_a_pushed_commit_needs_the_bot_in_every_identity_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: dict[str, str]
) -> None:
    base, _ = _push_repo(tmp_path, author="build-bot")
    for name, value in identity.items():
        monkeypatch.setenv(name, value)
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "mixed identity")
    _arm_bot_gate(monkeypatch, base=base)

    error = bot_push_gate.bot_push_error(
        repo=tmp_path,
        remote=("origin", _BOT_REMOTE),
        refs=([(_git(tmp_path, "rev-parse", "HEAD"), "")], True),
        signer=_the_bot_signs,
    )

    assert error.endswith(
        "not authored and committed as the bot login build-bot, with an address whose local part is build-bot or "
        "<id>+build-bot"
    )


@pytest.mark.parametrize(
    "remote", ["http://github.com/build-bot/engine.git", "https://evil.example/build-bot/engine.git"]
)
def test_credential_probe_refuses_a_remote_that_is_not_https_on_the_declared_host(
    monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    monkeypatch.setattr(forge_account, "HTTPSConnection", _fake_connection(200, []))

    assert bot_push_gate._credential_login("github", "github.com", remote, "bot-key") == ""


def test_unreadable_bot_identity_configuration_refuses_the_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, head = _push_repo(tmp_path, author="person")
    monkeypatch.setattr(
        bot_push_gate.cold_reader, "read_setting_confirmed", lambda key: SettingRead(None, readable=False)
    )

    error = bot_push_gate.bot_push_error(
        repo=tmp_path, remote=("origin", _BOT_REMOTE), refs=([(head, "")], True), signer=_the_bot_signs
    )

    assert "could not be read" in error


def test_a_push_whose_new_commits_cannot_be_listed_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base, _ = _push_repo(tmp_path, author="build-bot")
    _arm_bot_gate(monkeypatch, base=base)

    error = bot_push_gate.bot_push_error(
        repo=tmp_path, remote=("origin", _BOT_REMOTE), refs=([("1" * 40, "")], True), signer=_the_bot_signs
    )

    assert "could not be read" in error


def test_proposed_commit_refuses_a_non_bot_committer_under_a_bot_author(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _push_repo(tmp_path, author="build-bot")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "person")
    _arm_bot_gate(monkeypatch)

    assert "must be authored and committed as the bot login build-bot" in bot_push_gate.bot_proposed_commit_error(
        tmp_path, _BOT_REMOTE, signer=_the_bot_signs
    )


def test_proposed_commit_refuses_when_git_cannot_name_the_committer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.useConfigOnly", "true")
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    _arm_bot_gate(monkeypatch)

    assert "must be authored and committed as the bot login build-bot" in bot_push_gate.bot_proposed_commit_error(
        tmp_path, _BOT_REMOTE, signer=_the_bot_signs
    )


def test_a_listed_commit_git_cannot_show_is_not_taken_for_the_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, head = _push_repo(tmp_path, author="build-bot")
    _arm_bot_gate(monkeypatch, base=base)
    monkeypatch.setattr(bot_push_gate, "new_commits", lambda repo, local_sha, held: ["1" * 40])

    error = bot_push_gate.bot_push_error(
        repo=tmp_path, remote=("origin", _BOT_REMOTE), refs=([(head, "")], True), signer=_the_bot_signs
    )

    assert "not authored and committed as the bot login build-bot" in error


@pytest.mark.parametrize(
    ("local", "is_the_bot"), [("build-bot", True), ("12345+build-bot", True), ("12345+person", False)]
)
def test_a_noreply_email_names_the_bot_with_or_without_its_numeric_id(local: str, *, is_the_bot: bool) -> None:
    assert bot_push_gate._bot_email(f"{local}{_NOREPLY}", "build-bot") is is_the_bot
