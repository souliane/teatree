import base64
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from django.test import SimpleTestCase

from teatree.merge_gates.merge_gates import GateState
from teatree.merge_gates.resurrected_tests import Resurrection, check_resurrected, resurrected_tests
from teatree.utils.pr_ref import PrRef
from tests._git_forge_fixtures import GitForge

_X = "def test_x():\n    assert 1\n\n\n"
_Y = "def test_y():\n    assert 2\n"
_BOTH = _X + _Y
_ONLY_Y = _Y
_X_EDITED = _X.replace("assert 1", "assert 11") + _Y
_PATH = "tests/test_a.py"
_TOKEN = "not-a-real-credential"
_STUB = "tests/idcheck/provider_stub.py"
_NEWER_INTERPRETER_STUB = (
    "def _parsed(raw):\n    try:\n        return int(raw)\n    except ValueError, KeyError:\n        return None\n\n\n"
)


def _flagged(clone: Path, target: str, head: str) -> list[str]:
    return list(resurrected_tests(clone, target, head).tests)


class _Challenge:
    def __init__(self) -> None:
        self.authorizations: list[str] = []
        self.port = 0


def _serve_a_basic_auth_challenge(case: SimpleTestCase) -> _Challenge:
    seen = _Challenge()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if (authorization := self.headers.get("Authorization")) is None:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="forge"')
            else:
                seen.authorizations.append(authorization)
                self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    seen.port = server.server_address[1]
    Thread(target=server.serve_forever, daemon=True).start()
    case.addCleanup(server.server_close)
    case.addCleanup(server.shutdown)
    return seen


class _Repo(SimpleTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.forge = GitForge(self.root / "clone")

    def _branch_off(self, files: dict[str, str | None]) -> None:
        self.forge.commit(files)
        self.forge.checkout("feature", new=True)

    def _head(self) -> str:
        return self.forge.head


class TestATestTheTargetRemovedThatTheBranchBroughtBack(_Repo):
    def test_a_conflict_resolved_by_keeping_the_test_is_flagged(self) -> None:
        self._branch_off({_PATH: _BOTH})
        self.forge.commit({_PATH: _X_EDITED})
        self.forge.checkout("main")
        self.forge.commit({_PATH: _ONLY_Y}, "main removes test_x")
        self.forge.checkout("feature")

        head = self.forge.merge_resolving("main", {_PATH: _X_EDITED})

        assert _flagged(self.forge.root, "main", head) == [f"{_PATH}::test_x"]

    def test_a_test_deleted_on_both_sides_is_not_flagged(self) -> None:
        self._branch_off({_PATH: _BOTH})
        self.forge.commit({_PATH: _ONLY_Y}, "branch removes test_x too")
        self.forge.checkout("main")
        self.forge.commit({_PATH: _ONLY_Y}, "main removes test_x")
        self.forge.checkout("feature")

        head = self.forge.merge_resolving("main", {_PATH: _ONLY_Y})

        assert _flagged(self.forge.root, "main", head) == []

    def test_a_name_removed_before_the_fork_is_not_flagged(self) -> None:
        self.forge.commit({_PATH: _BOTH})
        self.forge.commit({_PATH: _ONLY_Y}, "main removed test_x long ago")
        self.forge.checkout("feature", new=True)
        self.forge.commit({_PATH: _BOTH}, "the branch adds a test named test_x")

        assert _flagged(self.forge.root, "main", self._head()) == []

    def test_a_removal_the_branch_has_not_merged_yet_is_not_a_resurrection(self) -> None:
        self._branch_off({_PATH: _BOTH})
        self.forge.commit({_PATH: _X_EDITED})
        self.forge.checkout("main")
        self.forge.commit({_PATH: _ONLY_Y}, "main removes test_x")

        assert _flagged(self.forge.root, "main", "feature") == []

    def test_a_test_main_added_and_later_removed_is_not_flagged_when_the_branch_merged_only_the_add(self) -> None:
        self.forge.commit({_PATH: _ONLY_Y})
        self.forge.checkout("feature", new=True)
        self.forge.commit({"app.py": "x = 1\n"})
        self.forge.checkout("main")
        self.forge.commit({_PATH: _BOTH}, "main adds test_x")
        self.forge.checkout("feature")
        head = self.forge.merge_resolving("main", {})
        self.forge.checkout("main")
        self.forge.commit({_PATH: _ONLY_Y}, "main removes test_x again")

        assert _flagged(self.forge.root, "main", head) == []

    def test_a_test_module_the_branch_added_is_not_an_error(self) -> None:
        self._branch_off({_PATH: _BOTH})
        head = self.forge.commit({"tests/test_new.py": _X})

        assert _flagged(self.forge.root, "main", head) == []

    def test_a_test_module_the_branch_deleted_is_not_an_error(self) -> None:
        self._branch_off({_PATH: _BOTH})
        head = self.forge.commit({_PATH: None})

        assert _flagged(self.forge.root, "main", head) == []

    def test_a_branch_main_already_contains_has_nothing_to_flag(self) -> None:
        self.forge.commit({_PATH: _BOTH})

        assert _flagged(self.forge.root, "main", self._head()) == []


class TestTheCheckIsLoudButNeverBlocksWhenItCannotRun(_Repo):
    _REF = PrRef(slug="example-group/tooling/billingapi", pr_id=7, host_kind="gitlab")

    def _check(self, head: str) -> object:
        return check_resurrected(self._REF, target_branch="main", head=head, workspace=self.root)

    def test_a_missing_clone_is_unchecked_with_its_path(self) -> None:
        result = self._check("a" * 40)

        assert result.state is GateState.UNCHECKED
        assert str(self.root / "billingapi") in result.detail

    def test_a_fetch_that_fails_is_unchecked_with_git_s_reason(self) -> None:
        GitForge(self.root / "billingapi").commit({_PATH: _BOTH})

        result = self._check("a" * 40)

        assert result.state is GateState.UNCHECKED
        assert "fetch" in result.detail

    def test_a_fetch_that_times_out_is_unchecked_not_raised(self) -> None:
        GitForge(self.root / "billingapi").commit({_PATH: _BOTH})

        with patch(
            "teatree.merge_gates.resurrected_tests.run_allowed_to_fail",
            side_effect=subprocess.TimeoutExpired("git", 60),
        ):
            result = self._check("a" * 40)

        assert result.state is GateState.UNCHECKED
        assert "timed out" in result.detail

    def test_the_fetch_authenticates_with_the_given_token_before_any_stored_credential(self) -> None:
        seen = _serve_a_basic_auth_challenge(self)
        GitForge(self.root / "billingapi")._git(
            "remote", "add", "origin", f"http://127.0.0.1:{seen.port}/billingapi.git"
        )
        (self.root / "credentials").write_text(f"http://oauth2:stale@127.0.0.1:{seen.port}\n", encoding="utf-8")
        (self.root / "gitconfig").write_text(
            f"[credential]\n\thelper = store --file {self.root / 'credentials'}\n", encoding="utf-8"
        )
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.root / "gitconfig")}))

        result = check_resurrected(self._REF, target_branch="main", head="a" * 40, workspace=self.root, token=_TOKEN)

        assert seen.authorizations == [f"Basic {base64.b64encode(f'oauth2:{_TOKEN}'.encode()).decode()}"]
        assert result.state is GateState.UNCHECKED
        assert _TOKEN not in result.detail

    def test_a_clone_with_an_origin_serving_the_merge_request_head_is_checked(self) -> None:
        origin = GitForge(self.root / "origin")
        origin.commit({_PATH: _BOTH})
        origin.checkout("feature", new=True)
        origin.commit({_PATH: _X_EDITED})
        origin.checkout("main")
        origin.commit({_PATH: _ONLY_Y}, "main removes test_x")
        origin.checkout("feature")
        head = origin.merge_resolving("main", {_PATH: _X_EDITED})
        origin._git("update-ref", "refs/merge-requests/7/head", head)
        GitForge(self.root / "billingapi")._git("remote", "add", "origin", str(origin.root))

        result = self._check(head)

        assert result.state is GateState.MISSING
        assert result.tests == (f"{_PATH}::test_x",)

    def test_the_head_a_merge_request_serves_but_the_clone_lacks_is_unchecked(self) -> None:
        origin = GitForge(self.root / "origin")
        origin.commit({_PATH: _BOTH})
        origin._git("update-ref", "refs/merge-requests/7/head", origin.head)
        GitForge(self.root / "billingapi")._git("remote", "add", "origin", str(origin.root))

        result = self._check("b" * 40)

        assert result.state is GateState.UNCHECKED


class TestAChangedTestModuleThatDoesNotParse(_Repo):
    _REF = PrRef(slug="example-group/tooling/billingapi", pr_id=7, host_kind="gitlab")

    def _served(self, origin: GitForge, head: str) -> str:
        origin._git("update-ref", "refs/merge-requests/7/head", head)
        GitForge(self.root / "billingapi")._git("remote", "add", "origin", str(origin.root))
        return head

    def _check(self, head: str) -> Resurrection:
        return check_resurrected(self._REF, target_branch="main", head=head, workspace=self.root)

    def test_leaves_the_check_unchecked_naming_the_module_and_the_head(self) -> None:
        for name, source in (("newer", _NEWER_INTERPRETER_STUB), ("conflict", "<<<<<<< HEAD\ndef test_x():\n")):
            with self.subTest(name):
                self.root = Path(self.enterContext(TemporaryDirectory()))
                origin = GitForge(self.root / "origin")
                origin.commit({_PATH: _BOTH, _STUB: source})
                origin.checkout("feature", new=True)
                head = self._served(origin, origin.commit({_STUB: f"{source}# the branch edits it\n"}))

                result = self._check(head)

                assert result.state is GateState.UNCHECKED
                assert result.detail == f"{_STUB} at {head[:8]} does not parse"

    def test_a_removed_test_the_branch_brought_back_is_found_by_its_definition_text(self) -> None:
        origin = GitForge(self.root / "origin")
        origin.commit({_PATH: _NEWER_INTERPRETER_STUB + _BOTH})
        origin.checkout("feature", new=True)
        origin.commit({_PATH: _NEWER_INTERPRETER_STUB + _X_EDITED})
        origin.checkout("main")
        origin.commit({_PATH: _NEWER_INTERPRETER_STUB + _ONLY_Y}, "main removes test_x")
        origin.checkout("feature")
        head = self._served(origin, origin.merge_resolving("main", {_PATH: _NEWER_INTERPRETER_STUB + _X_EDITED}))

        result = self._check(head)

        assert result.state is GateState.MISSING
        assert result.tests == (f"{_PATH}::test_x",)
