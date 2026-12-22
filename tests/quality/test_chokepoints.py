"""Conformance ledger for the chokepoint registry (call-site authorization).

Sibling of ``test_catalog.py`` / ``test_regression_rules.py``. The green-on-tree
assertion is what lets the checker be a trusted blocking gate and keeps main
green: a real violation on ``src/teatree`` turns it red. The anti-vacuous suite
proves the gate actually bites. The reachability ledger proves no entry can cite
a symbol/module that does not exist. The Tier-2 self-maintenance assertion pins
the subprocess coverage so the registry can never regress below the deleted
``check_subprocess_ban.py``.
"""

import ast
import importlib.util
import inspect
from pathlib import Path
from typing import Protocol

import pytest

import scripts.hooks.check_chokepoints as checker
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.merge import execution
from teatree.quality.chokepoints import Chokepoint, ChokepointError, load_registry, registry_path
from tests._factory_owned import core_files
from tests._merge_paths import builds_a_merge_path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src"

_HISTORICAL_SUBPROCESS_ATTRS = frozenset({"run", "Popen", "check_output", "check_call", "call"})


@pytest.fixture(scope="module")
def registry() -> tuple[Chokepoint, ...]:
    return load_registry()


@pytest.fixture
def src_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "src" / "teatree" / "feature" / "mod.py"
    target.parent.mkdir(parents=True)
    return target


class TestSchemaInvariants:
    def test_registry_is_non_empty(self, registry: tuple[Chokepoint, ...]) -> None:
        assert registry

    def test_ids_are_unique_and_kebab(self, registry: tuple[Chokepoint, ...]) -> None:
        ids = [e.id for e in registry]
        assert len(ids) == len(set(ids))
        assert all("-" not in i or i.islower() for i in ids)

    def test_match_kind_in_enum(self, registry: tuple[Chokepoint, ...]) -> None:
        assert all(e.match_kind in {"module_attr", "method"} for e in registry)

    def test_attrs_and_allowed_modules_non_empty(self, registry: tuple[Chokepoint, ...]) -> None:
        for entry in registry:
            assert entry.protected_attrs, f"{entry.id}: empty protected_attrs"
            assert entry.allowed_modules, f"{entry.id}: empty allowed_modules"

    def test_protected_symbol_present_iff_module_attr(self, registry: tuple[Chokepoint, ...]) -> None:
        for entry in registry:
            if entry.match_kind == "module_attr":
                assert entry.protected_symbol
            else:
                assert entry.protected_symbol == ""


class TestReachabilityLedger:
    def test_every_allowed_module_resolves_to_a_real_file(self, registry: tuple[Chokepoint, ...]) -> None:
        for entry in registry:
            for module in entry.allowed_modules:
                rel = Path(*module.split(".")).with_suffix(".py")
                pkg = _SRC / Path(*module.split(".")) / "__init__.py"
                assert (_SRC / rel).is_file() or pkg.is_file(), (
                    f"{entry.id}: allowed_module {module!r} resolves to no file under src/"
                )

    def test_module_attr_symbol_is_importable(self, registry: tuple[Chokepoint, ...]) -> None:
        for entry in registry:
            if entry.match_kind != "module_attr":
                continue
            assert importlib.util.find_spec(entry.protected_symbol) is not None, (
                f"{entry.id}: protected_symbol {entry.protected_symbol!r} is not importable"
            )

    def test_on_behalf_attrs_are_real_backend_methods(self, registry: tuple[Chokepoint, ...]) -> None:
        by_id = {e.id: e for e in registry}
        routed = by_id["on-behalf-routed-egress"]
        for attr in routed.protected_attrs:
            assert callable(getattr(SlackBotBackend, attr, None)), f"SlackBotBackend has no {attr}"
            assert hasattr(MessagingBackend, attr), f"MessagingBackend protocol has no {attr}"
        colleague = by_id["on-behalf-colleague-primitives"]
        for attr in colleague.protected_attrs:
            assert callable(getattr(SlackBotBackend, attr, None)), f"SlackBotBackend has no {attr}"


class TestCheckerBehavior:
    def test_green_on_real_tree(self) -> None:
        assert checker.main([path.relative_to(_REPO_ROOT).as_posix() for path in core_files(_SRC / "teatree")]) == 0

    def test_flags_subprocess_run_outside_allowed(self, src_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
        src_file.write_text("import subprocess\nsubprocess.run(['ls'], check=False)\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 1
        err = capsys.readouterr().err
        assert "subprocess.run(...)" in err
        assert "subprocess-egress" in err

    def test_allows_subprocess_in_wrapper_module(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "src" / "teatree" / "utils" / "run.py"
        target.parent.mkdir(parents=True)
        target.write_text("import subprocess\nsubprocess.run(['ls'], check=False)\n", encoding="utf-8")
        assert checker.main([str(target)]) == 0

    def test_subprocess_annotations_and_except_not_flagged(self, src_file: Path) -> None:
        src_file.write_text(
            "import subprocess\n"
            "procs: list[subprocess.Popen[str]] = []\n"
            "try:\n"
            "    pass\n"
            "except subprocess.CalledProcessError:\n"
            "    pass\n",
            encoding="utf-8",
        )
        assert checker.main([str(src_file)]) == 0

    def test_os_system_not_flagged(self, src_file: Path) -> None:
        src_file.write_text("import os\nos.system('ls')\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 0

    def test_flags_post_routed_outside_egress(self, src_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
        src_file.write_text("backend.post_routed(channel='c', text='t')\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 1
        assert "on-behalf-routed-egress" in capsys.readouterr().err

    def test_allows_post_routed_inside_egress(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "src" / "teatree" / "core" / "on_behalf_egress.py"
        target.parent.mkdir(parents=True)
        target.write_text("self._messaging.post_routed(channel='c', text='t')\n", encoding="utf-8")
        assert checker.main([str(target)]) == 0

    def test_flags_own_message_edits_outside_their_egress(
        self, src_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        src_file.write_text(
            "backend.change_own_routed(channel='c', ts='1', text='t')\n"
            "backend.remove_own_reaction_routed(channel='c', ts='1', emoji='eyes')\n",
            encoding="utf-8",
        )
        assert checker.main([str(src_file)]) == 1
        err = capsys.readouterr().err
        assert err.count("on-behalf-own-message-egress") == 2

    def test_allows_own_message_edits_inside_their_egress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "src" / "teatree" / "core" / "publishing" / "own_message_egress.py"
        target.parent.mkdir(parents=True)
        target.write_text(
            "self._messaging.change_own_routed(channel='c', ts='1', text='t')\n"
            "self._messaging.remove_own_reaction_routed(channel='c', ts='1', emoji='eyes')\n",
            encoding="utf-8",
        )
        assert checker.main([str(target)]) == 0

    def test_method_definition_not_flagged(self, src_file: Path) -> None:
        src_file.write_text("def post_routed(self, *, channel, text):\n    return {}\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 0

    def test_flags_raw_backend_react(self, src_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
        src_file.write_text("backend.react(channel='c', ts='1', emoji='eyes')\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 1
        assert "on-behalf-colleague-primitives" in capsys.readouterr().err

    def test_egress_receiver_react_is_exempt(self, src_file: Path) -> None:
        src_file.write_text(
            "egress.react(channel='c', ts='1', emoji='eyes')\n"
            "OnBehalfSlackEgress(backend).react(channel='c', ts='1', emoji='eyes')\n",
            encoding="utf-8",
        )
        assert checker.main([str(src_file)]) == 0

    def test_allows_post_message_at_documented_sink(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "src" / "teatree" / "core" / "notify.py"
        target.parent.mkdir(parents=True)
        target.write_text("backend.post_message(channel='c', text='t', thread_ts='')\n", encoding="utf-8")
        assert checker.main([str(target)]) == 0

    def test_flags_django_setup_outside_bootstrap(self, src_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
        src_file.write_text("import django\ndjango.setup()\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 1
        err = capsys.readouterr().err
        assert "django.setup(...)" in err
        assert "django-setup-bootstrap" in err

    def test_allows_django_setup_inside_bootstrap(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "src" / "teatree" / "utils" / "django_bootstrap.py"
        target.parent.mkdir(parents=True)
        target.write_text("import django\ndjango.setup()\n", encoding="utf-8")
        assert checker.main([str(target)]) == 0

    def test_tests_directory_never_scanned(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "tests" / "test_thing.py"
        target.parent.mkdir(parents=True)
        target.write_text("import subprocess\nsubprocess.run(['ls'])\n", encoding="utf-8")
        assert checker.main([str(target)]) == 0

    def test_flags_close_issue_outside_the_forge_write_seam(
        self, src_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        src_file.write_text("host.close_issue(issue_url='u', comment='leak Contoso')\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 1
        err = capsys.readouterr().err
        assert "close_issue(...)" in err
        assert "forge-comment-write-seam" in err

    def test_flags_post_pr_comment_outside_the_forge_write_seam(
        self, src_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        src_file.write_text("host.post_pr_comment(repo='o/r', pr_iid=1, body='raw')\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 1
        assert "forge-comment-write-seam" in capsys.readouterr().err

    def test_flags_create_issue_outside_the_issue_filing_seam(
        self, src_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        src_file.write_text("host.create_issue(repo='o/r', title='t', body='b')\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 1
        assert "issue-filing-seam" in capsys.readouterr().err

    def test_allows_forge_write_inside_a_scrubbing_seam_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "src" / "teatree" / "loops" / "dream" / "umbrella_ledger.py"
        target.parent.mkdir(parents=True)
        target.write_text("host.update_issue(issue_url='u', body=clean)\n", encoding="utf-8")
        assert checker.main([str(target)]) == 0

    def test_forge_write_method_definition_not_flagged(self, src_file: Path) -> None:
        src_file.write_text("def close_issue(self, *, issue_url, comment=''):\n    return {}\n", encoding="utf-8")
        assert checker.main([str(src_file)]) == 0

    def test_flags_bound_merge_outside_the_merge_message_seam(
        self, src_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        src_file.write_text(
            "host.merge_pr_squash_bound(slug='o/r', pr_id=1, expected_head_oid='x', message=m)\n", encoding="utf-8"
        )
        assert checker.main([str(src_file)]) == 1
        assert "merge-message-seam" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("module", "expected_rc"),
        [
            ("core/merge/execution.py", 0),
            ("backends/gitlab/client.py", 0),
            ("loop/scanners/pr_sweep.py", 1),
            ("loop/scanners/pr_sweep_gitlab.py", 1),
        ],
    )
    def test_only_execute_bound_merge_and_the_forge_clients_may_call_the_bound_merge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, expected_rc: int
    ) -> None:
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "src" / "teatree" / module
        target.parent.mkdir(parents=True)
        target.write_text(
            "host.merge_pr_squash_bound(slug='o/r', pr_id=1, expected_head_oid='x', message=m)\n", encoding="utf-8"
        )
        assert checker.main([str(target)]) == expected_rc


_MERGE_MESSAGE_METHODS = frozenset({"merge_pr_squash_bound"})

_FORGE_WRITE_BODY_METHODS = frozenset(
    {
        "post_pr_comment",
        "submit_pr_review",
        "update_pr_comment",
        "post_issue_comment",
        "update_issue_comment",
        "close_issue",
        "update_issue",
        "edit_issue_labels",
    }
)
_ISSUE_FILING_METHODS = frozenset({"create_issue", "create_sub_issue"})

#: The reviewed allowlist of NON-content parameter names — every parameter a
#: ``CodeHostBackend`` method may carry that does NOT ferry outbound colleague-
#: visible body text (identifiers, slugs, filters, upload handles). A method is
#: body-bearing when its signature carries ANY parameter outside this set, so a
#: NEW parameter name is treated as content by default: the guard fails closed —
#: adding a body-shaped parameter (or a whole new forge-write method) turns the
#: seam test red the moment it lands, even if nobody remembered to register it.
#: Documented exclusions that are content-free by construction: ``create_pr``
#: carries its body inside a ``PullRequestSpec`` (``spec``), ``search_open_issues``
#: takes a ``query`` filter, and ``upload_file`` takes a ``filepath`` — none is a
#: colleague-visible message body.
_NON_CONTENT_PARAMS = frozenset(
    {
        "self",
        "issue_url",
        "repo",
        "repo_slugs",
        "parent_url",
        "comment_id",
        "thread_id",
        "marker",
        "slug",
        "pr_id",
        "pr_iid",
        "pr_url",
        "reviewer",
        # ``by_hand`` filters which submitted reviews name a reviewer: a read filter, never a body.
        "by_hand",
        "login",
        "assignee",
        "author",
        # Singular ``label`` is a READ-query scope (``list_labeled_issues``), like
        # ``author``/``assignee``. The plural ``labels`` — what a write SETS — is
        # deliberately absent, so a labelling write still enumerates as content.
        "label",
        "updated_after",
        # ``since`` is the READ-query time scope of ``list_merged_prs_since``, the same
        # shape as ``updated_after``: it bounds WHICH rows come back and ferries no
        # outbound colleague-visible text. Registering the method as a forge WRITE
        # instead would be a false statement about what it does.
        "since",
        # ``enrich`` shapes how much of a READ is fetched (``list_my_prs`` skipping the
        # per-PR CI lookup); a bool cannot ferry outbound text in either position.
        "enrich",
        # ``branch`` is the READ-query scope of ``fetch_open_pr_url_for_branch`` — a git
        # ref name that selects WHICH open PR is looked up and ferries no outbound
        # colleague-visible text. Same shape as ``since``/``updated_after``: registering
        # that read at the forge WRITE seam would be a false statement about what it does.
        # It is the only ``CodeHostBackend`` parameter of that name — a write
        # that carries a branch does so inside ``PullRequestSpec`` (``spec``).
        "branch",
        "prefix",
        "state",
        "query",
        "expected_head_oid",
        # ``squash`` picks the keystone merge's mode (``ticket merge --no-squash``); a bool carries no text.
        "squash",
        "child_type",
        "spec",
        "filepath",
        "upload",
        # ``head`` is the commit whose files ``upload_file`` looks *filepath* up in on a forge without uploads.
        "head",
        # ``head_sha`` is the READ-query scope of ``fetch_workflow_runs_at_head`` — a
        # commit SHA that selects WHICH head's Actions runs come back, the same shape
        # as ``since``/``branch``. It ferries no outbound colleague-visible text.
        "head_sha",
    }
)


def _protocol_body_bearing_methods(protocol: type) -> set[str]:
    """Every ``protocol`` method whose signature carries a non-allowlisted (body-bearing) parameter."""
    found: set[str] = set()
    for name in dir(protocol):
        if name.startswith("_"):
            continue
        attr = getattr(protocol, name)
        if not callable(attr):
            continue
        try:
            params = inspect.signature(attr).parameters
        except (TypeError, ValueError):
            continue
        if set(params) - _NON_CONTENT_PARAMS:
            found.add(name)
    return found


class TestSelfMaintenance:
    def test_subprocess_attrs_cover_historical_ban(self, registry: tuple[Chokepoint, ...]) -> None:
        entry = next(e for e in registry if e.id == "subprocess-egress")
        assert set(entry.protected_attrs) >= _HISTORICAL_SUBPROCESS_ATTRS

    def test_forge_write_seam_registers_every_body_bearing_protocol_method(
        self, registry: tuple[Chokepoint, ...]
    ) -> None:
        """Every body-bearing protocol method sits at one of the scanned seams.

        This is the anti-false-assurance guard: it ENUMERATES the CodeHostBackend
        protocol and derives "body-bearing" from each method's signature, so a NEW
        colleague-visible forge-write method (any method taking body/title/comment/
        labels/description/message) that is added to the protocol but NOT registered
        at the comment seam or the merge-message seam turns this test RED — the exact
        way ``create_sub_issue`` slipped through a hardcoded-list check. The registry,
        the local constants, and the live protocol enumeration must all agree.
        """
        by_id = {e.id: set(e.protected_attrs) for e in registry}
        registered = _FORGE_WRITE_BODY_METHODS | _MERGE_MESSAGE_METHODS | _ISSUE_FILING_METHODS
        enumerated = _protocol_body_bearing_methods(CodeHostBackend)
        assert enumerated, "protocol enumeration found no body-bearing methods — the heuristic is broken"
        assert enumerated == registered, (
            "protocol body-bearing methods drifted from the registered set: "
            f"unregistered={sorted(enumerated - registered)}, "
            f"stale={sorted(registered - enumerated)}"
        )
        assert by_id["forge-comment-write-seam"] == _FORGE_WRITE_BODY_METHODS
        assert by_id["merge-message-seam"] == _MERGE_MESSAGE_METHODS
        assert by_id["issue-filing-seam"] >= _ISSUE_FILING_METHODS

    def test_new_body_bearing_method_is_flagged_by_default(self) -> None:
        """A method carrying an un-allowlisted parameter is flagged — the fail-closed teeth.

        The allowlist inversion means any NEW parameter name (here ``message``) is
        body-bearing by default, so a forge-write method added to the protocol
        without touching the registry is caught automatically.
        """

        class _Probe(Protocol):
            def announce(self, *, repo: str, message: str) -> None: ...

        assert _protocol_body_bearing_methods(_Probe) == {"announce"}


class TestLoaderValidation:
    def _load(self, tmp_path: Path, body: str) -> tuple[Chokepoint, ...]:
        path = tmp_path / "chokepoints.yaml"
        path.write_text(body, encoding="utf-8")
        return load_registry(path)

    def test_real_registry_loads(self) -> None:
        assert registry_path().is_file()
        assert load_registry()

    def test_bad_match_kind_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  name: X\n  concern: c\n  match_kind: regex\n"
            "  protected_attrs: [run]\n  allowed_modules: [teatree.utils.run]\n"
        )
        with pytest.raises(ChokepointError, match="match_kind must be one of"):
            self._load(tmp_path, body)

    def test_duplicate_id_rejected(self, tmp_path: Path) -> None:
        one = (
            "- id: dup\n  name: X\n  concern: c\n  match_kind: method\n"
            "  protected_attrs: [react]\n  allowed_modules: [teatree.core.notify]\n"
        )
        with pytest.raises(ChokepointError, match="duplicate id"):
            self._load(tmp_path, one + one)

    def test_non_kebab_id_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: Not_Kebab\n  name: X\n  concern: c\n  match_kind: method\n"
            "  protected_attrs: [react]\n  allowed_modules: [teatree.core.notify]\n"
        )
        with pytest.raises(ChokepointError, match="kebab slug"):
            self._load(tmp_path, body)

    def test_empty_allowed_modules_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  name: X\n  concern: c\n  match_kind: method\n"
            "  protected_attrs: [react]\n  allowed_modules: []\n"
        )
        with pytest.raises(ChokepointError, match="allowed_modules must be a non-empty list"):
            self._load(tmp_path, body)

    def test_empty_protected_attrs_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  name: X\n  concern: c\n  match_kind: method\n"
            "  protected_attrs: []\n  allowed_modules: [teatree.core.notify]\n"
        )
        with pytest.raises(ChokepointError, match="protected_attrs must be a non-empty list"):
            self._load(tmp_path, body)

    def test_module_attr_without_symbol_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  name: X\n  concern: c\n  match_kind: module_attr\n"
            "  protected_attrs: [run]\n  allowed_modules: [teatree.utils.run]\n"
        )
        with pytest.raises(ChokepointError, match="requires a non-empty protected_symbol"):
            self._load(tmp_path, body)

    def test_method_with_symbol_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  name: X\n  concern: c\n  match_kind: method\n  protected_symbol: foo\n"
            "  protected_attrs: [react]\n  allowed_modules: [teatree.core.notify]\n"
        )
        with pytest.raises(ChokepointError, match="protected_symbol is forbidden on a method entry"):
            self._load(tmp_path, body)

    def test_bad_module_path_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  name: X\n  concern: c\n  match_kind: method\n"
            "  protected_attrs: [react]\n  allowed_modules: ['src/teatree/core/notify.py']\n"
        )
        with pytest.raises(ChokepointError, match="not a dotted module path"):
            self._load(tmp_path, body)

    def test_malformed_yaml_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ChokepointError):
            self._load(tmp_path, "- id: x\n  name: [unterminated\n")

    def test_top_level_not_a_list_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ChokepointError, match="top-level YAML list"):
            self._load(tmp_path, "id: x\nname: X\n")

    def test_empty_list_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ChokepointError, match="top-level YAML list"):
            self._load(tmp_path, "[]\n")

    def test_non_mapping_entry_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ChokepointError, match="each entry must be a mapping"):
            self._load(tmp_path, "- just-a-string\n")

    def test_scalar_str_list_field_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  name: X\n  concern: c\n  match_kind: method\n"
            "  protected_attrs: react\n  allowed_modules: [teatree.core.notify]\n"
        )
        with pytest.raises(ChokepointError, match="must be a list of strings"):
            self._load(tmp_path, body)

    def test_non_string_list_element_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  name: X\n  concern: c\n  match_kind: method\n"
            "  protected_attrs: [3]\n  allowed_modules: [teatree.core.notify]\n"
        )
        with pytest.raises(ChokepointError, match="must be a list of non-empty strings"):
            self._load(tmp_path, body)

    def test_missing_required_field_rejected(self, tmp_path: Path) -> None:
        body = (
            "- id: x\n  concern: c\n  match_kind: method\n"
            "  protected_attrs: [react]\n  allowed_modules: [teatree.core.notify]\n"
        )
        with pytest.raises(ChokepointError, match="required string field missing or empty: 'name'"):
            self._load(tmp_path, body)


_PUT_MERGE_SEAMS = frozenset({"teatree/backends/gitlab/merge_rpc.py", "teatree/backends/github/merge_reads.py"})
#: The table both the writer and the guard match a request against; it sends nothing.
_WRITE_ROUTE_TABLE = "teatree/utils/forge_write_routes.py"


def _calls_in_order(source: str, function: str) -> list[str]:
    body = next(
        node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.FunctionDef) and node.name == function
    )
    calls = [node for node in ast.walk(body) if isinstance(node, ast.Call)]
    names = (call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "") for call in calls)
    return [name for _, name in sorted(zip(((c.lineno, c.col_offset) for c in calls), names, strict=True))]


def _asks_the_admin_before_the_forge(source: str) -> bool:
    calls = _calls_in_order(source, "execute_bound_merge")
    return "assert_merge_approved" in calls and calls.index("assert_merge_approved") < calls.index(
        "_attempt_bound_merge"
    )


class TestEveryMergeWaitsForTheAdminDecision:
    def test_the_bound_merge_asks_for_the_admin_decision_before_the_forge_call(self) -> None:
        assert _asks_the_admin_before_the_forge(inspect.getsource(execution))

    def test_a_bound_merge_that_skips_the_admin_decision_is_caught(self) -> None:
        planted = "def execute_bound_merge():\n    assert_ci_not_failed(q)\n    _attempt_bound_merge(q)\n"
        late = "def execute_bound_merge():\n    _attempt_bound_merge(q)\n    assert_merge_approved(r, h)\n"

        assert not _asks_the_admin_before_the_forge(planted)
        assert not _asks_the_admin_before_the_forge(late)

    def test_only_the_forge_merge_rpcs_build_a_put_merge_path_and_only_the_bound_merge_calls_them(
        self, registry: tuple[Chokepoint, ...]
    ) -> None:
        building = {
            path.relative_to(_SRC).as_posix()
            for path in core_files(_SRC / "teatree")
            if path.suffix == ".py" and builds_a_merge_path(path.read_text(encoding="utf-8"))
        }
        seam = next(entry for entry in registry if entry.id == "merge-message-seam")

        assert building == _PUT_MERGE_SEAMS | {_WRITE_ROUTE_TABLE}
        assert not builds_a_merge_path((_SRC / _WRITE_ROUTE_TABLE).read_text(encoding="utf-8"), outside_routes=True)
        assert set(seam.allowed_modules) == {
            "teatree.backends.github.client",
            "teatree.backends.gitlab.client",
            "teatree.core.merge.bound_token",
            "teatree.core.merge.execution",
        }

    def test_the_route_table_names_the_merge_path_only_as_a_route_template(self) -> None:
        table = 'ROUTES = (Route("PUT", MERGE, "{mr}/merge", _P),)\n'

        assert not builds_a_merge_path(table, outside_routes=True)
        assert builds_a_merge_path(f'{table}SENT = "pulls/1/merge"\n', outside_routes=True)

    def test_a_new_module_building_a_put_merge_path_is_caught(self) -> None:
        assert builds_a_merge_path('client.put(f"projects/{slug}/merge_requests/{iid}/merge")\n')
        assert builds_a_merge_path('ENDPOINT = "pulls/1/merge"\n')
        assert not builds_a_merge_path('client.put(f"projects/{slug}/merge_requests/{iid}/notes")\n')

    def test_a_regex_over_merged_result_refs_is_not_a_merge_path_but_a_path_beside_it_still_is(self) -> None:
        pattern = 'REF = re.compile(r"refs/merge-requests/\\d+/merge")\n'

        assert not builds_a_merge_path(pattern)
        assert builds_a_merge_path(pattern + 'client.put(f"projects/{slug}/merge_requests/{iid}/merge")\n')
