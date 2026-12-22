# test-path: cross-cutting — scans every module under src/teatree for forge writes; the pool is one transport it names.
import ast
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

import teatree.forge_client.pool

ROOT = Path(__file__).resolve().parents[2]
SCANNED = (ROOT / "src/teatree",)
HTTP_CLIENT_NAMES = {"httpx", "pooled_http"}
WRITE_ATTRS = {"post", "put", "delete", "patch"}
SENDING_ATTRS = {"request", "stream"}
CLI_WRITES = {
    "glab": {"create", "update", "note", "merge", "approve", "close", "reopen", "delete", "rebase", "subscribe"},
    "gh": {"create", "edit", "comment", "merge", "review", "close", "reopen", "delete", "ready", "lock", "transfer"},
}
CLI_RESOURCES = {"glab": {"mr", "issue"}, "gh": {"pr", "issue"}}
API_WRITE_FLAGS = {"--method", "-X", "-f", "-F", "--field", "--raw-field", "--input"}
# A file that names neither forge nor one of the pooled transports writes through none of them.
FORGE_NEEDLES = ("gitlab", "glab", "github", '"gh"', "'gh'", "forge_pool", teatree.forge_client.pool.__name__)

GUARDED = "src/teatree/backends/gitlab/http_client.py"
ALLOWED: dict[tuple[str, str], str] = {
    (GUARDED, "GitLabHTTPClient._post"): "it routes it through ForgeWriteGuard",
    (GUARDED, "GitLabHTTPClient._put"): "it routes it through ForgeWriteGuard",
    (GUARDED, "GitLabHTTPClient._delete"): "it routes it through ForgeWriteGuard",
    (GUARDED, "GitLabHTTPClient.graphql"): "it routes a mutation through ForgeWriteGuard",
    (GUARDED, "GitLabHTTPClient.upload_file"): "it routes it through ForgeWriteGuard",
    (
        "src/teatree/core/push/fast_push.py",
        "GlabForge.create_pr",
    ): "it routes it through guarded_glab",
    (
        "src/teatree/core/operator_auth/github_app_setup.py",
        "_NewApp.redeem",
    ): "redeems the one-use code of the instance's own new sign-in app, not a write to a repository or issue",
    (
        "src/teatree/core/operator_auth/operator_oauth.py",
        "_token_response",
    ): "the OAuth token endpoint of an operator sign-in or refresh, not a write to a repository or issue",
    (
        "src/teatree/core/operator_auth/operator_oauth.py",
        "_revoke_gitlab_tokens",
    ): "revokes the operator's own OAuth grant, not a write to a repository or issue",
    (
        "src/teatree/core/operator_auth/operator_oauth.py",
        "_revoke_github_grant",
    ): "revokes the operator's own OAuth grant, not a write to a repository or issue",
    (
        "src/teatree/backends/github/api.py",
        "_request",
    ): (
        "the GitHub transport; api_write sends every repository write through ForgeWriteGuard, "
        "api_graphql refuses a mutation, the rest are reads and the App's own calls"
    ),
    (
        "src/teatree/backends/github/api.py",
        "_anonymous_post",
    ): "exchanges an App manifest's one-time code, not a write to a repository or issue",
    ("src/teatree/backends/slack/http.py", "SlackHttpClient"): "the Slack API, not GitLab",
    (
        "src/teatree/forge_client/pool/api.py",
        "request",
    ): "the shared transport; its write callers are guarded or accounted for here",
    ("src/teatree/forge_client/pool/api.py", "stream"): "the shared transport's streaming verb, scanned at its callers",
    (
        "src/teatree/forge_client/gitlab_client.py",
        "gitlab_request",
    ): "the one transport; its only write caller is below",
    ("src/teatree/forge_client/gitlab_issues.py", "GitLabIssues.update"): "the send handed to ForgeWriteGuard.write",
    (
        "src/teatree/forge_writer/relay.py",
        "ForgeWriterRelay._request",
    ): "the socket call ForgeWriteGuard sends a product write over",
    (
        "src/teatree/forge_writer/transport.py",
        "PinnedSender._call",
    ): "the writer's one call to GitLab, behind its own LedgerGuard",
    (
        "src/teatree/forge_writer/transport.py",
        "PinnedSender.upload",
    ): "the writer's one upload call to GitLab, behind its own LedgerGuard",
}


@dataclass(frozen=True)
class Writer:
    file: str
    line: int
    where: str
    what: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line} {self.where} {self.what}"


class _Finder(ast.NodeVisitor):
    def __init__(self, file: str) -> None:
        self.file = file
        self.scope: list[str] = []
        self.found: list[Writer] = []

    def _add(self, node: ast.AST, what: str) -> None:
        self.found.append(Writer(self.file, getattr(node, "lineno", 0), ".".join(self.scope), what))

    def _scoped(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scoped(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scoped(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scoped(node)

    def visit_Call(self, node: ast.Call) -> None:
        function = node.func
        if isinstance(function, ast.Attribute):
            if (
                function.attr in WRITE_ATTRS
                and isinstance(function.value, ast.Name)
                and function.value.id in HTTP_CLIENT_NAMES
            ):
                self._add(node, f"{function.value.id}.{function.attr}")
            if function.attr in SENDING_ATTRS and node.args and not _is_literal(node.args[0], "GET"):
                self._add(node, f"{function.attr} with a method other than GET")
        if isinstance(function, ast.Name) and function.id == "gitlab_request" and not _is_literal(node.args[0], "GET"):
            self._add(node, "gitlab_request with a method other than GET")
        self.generic_visit(node)

    def visit_List(self, node: ast.List) -> None:
        words = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if (cli := words[0] if words else "") in CLI_WRITES and len(words) > 2:
            if words[1] in CLI_RESOURCES[cli] and words[2] in CLI_WRITES[cli]:
                self._add(node, f"{cli} {words[1]} {words[2]}")
            if words[1] == "api" and API_WRITE_FLAGS & set(words):
                self._add(node, f"{cli} api with a write flag")
        self.generic_visit(node)


def _is_literal(node: ast.expr, value: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == value


def writers_in(path: Path, base: Path) -> list[Writer]:
    text = path.read_text(encoding="utf-8")
    if not any(needle in text.lower() for needle in FORGE_NEEDLES):
        return []
    finder = _Finder(path.relative_to(base).as_posix())
    finder.visit(ast.parse(text))
    return finder.found


def python_files(roots: Sequence[Path]) -> Iterator[Path]:
    for root in roots:
        yield from (path for path in sorted(root.rglob("*.py")) if "migrations" not in path.parts)


def unguarded_writers(roots: Sequence[Path], base: Path) -> list[Writer]:
    return [
        writer
        for path in python_files(roots)
        for writer in writers_in(path, base)
        if not any(writer.file == file and writer.where.startswith(where) for file, where in ALLOWED)
    ]


def test_every_forge_writer_in_core_and_the_overlay_is_guarded_or_accounted_for() -> None:
    assert [str(writer) for writer in unguarded_writers(SCANNED, ROOT)] == []


def test_the_scan_names_a_planted_unguarded_httpx_put_and_glab_update(tmp_path: Path) -> None:
    (tmp_path / "rogue.py").write_text(
        "import httpx\n\n\n"
        "def retitle() -> None:\n"
        '    httpx.put("https://gitlab.com/api/v4/projects/1/issues/2", json={})\n\n\n'
        "def redescribe(run) -> None:\n"
        '    run(["glab", "mr", "update", "5", "--description", "x"])\n',
        encoding="utf-8",
    )

    found = [str(writer) for writer in unguarded_writers([tmp_path], tmp_path)]

    assert found == ["rogue.py:5 retitle httpx.put", "rogue.py:9 redescribe glab mr update"]


def test_the_scan_names_a_direct_github_api_write_beside_the_one_write_entry(tmp_path: Path) -> None:
    (tmp_path / "rogue.py").write_text(
        "import httpx\n\n\n"
        "def open_pull(token: str) -> None:\n"
        '    httpx.post("https://api.github.com/repos/example/widget/pulls", json={}, headers={"token": token})\n',
        encoding="utf-8",
    )

    found = [str(writer) for writer in unguarded_writers([tmp_path], tmp_path)]

    assert found == ["rogue.py:5 open_pull httpx.post"]


def test_the_scan_names_a_github_cli_write_and_leaves_its_reads(tmp_path: Path) -> None:
    (tmp_path / "rogue.py").write_text(
        "def write(run) -> None:\n"
        '    run(["gh", "pr", "create", "--title", "x"])\n'
        '    run(["gh", "api", "-X", "POST", "repos/example/widget/issues"])\n\n\n'
        "def read(run) -> None:\n"
        '    run(["gh", "pr", "view", "5"])\n'
        '    run(["gh", "api", "repos/example/widget"])\n',
        encoding="utf-8",
    )

    found = [str(writer) for writer in unguarded_writers([tmp_path], tmp_path)]

    assert found == ["rogue.py:2 write gh pr create", "rogue.py:3 write gh api with a write flag"]


def test_the_scan_names_a_planted_gitlab_request_that_writes(tmp_path: Path) -> None:
    (tmp_path / "rogue.py").write_text(
        "from gitlab_client import gitlab_request\n\n\n"
        "def close(path) -> None:\n"
        '    gitlab_request("PUT", path, client=None, body={"state_event": "close"})\n',
        encoding="utf-8",
    )

    found = [str(writer) for writer in unguarded_writers([tmp_path], tmp_path)]

    assert found == ["rogue.py:5 close gitlab_request with a method other than GET"]


def test_a_gitlab_read_is_not_a_writer(tmp_path: Path) -> None:
    (tmp_path / "reader.py").write_text(
        'import httpx\n\n\ndef read() -> None:\n    httpx.get("https://gitlab.com/api/v4/user")\n',
        encoding="utf-8",
    )

    assert unguarded_writers([tmp_path], tmp_path) == []


def test_the_scan_names_a_pooled_stream_only_when_it_writes(tmp_path: Path) -> None:
    (tmp_path / "rogue.py").write_text(
        "from teatree.forge_client.pool import api as pooled_http\n\n"
        "def mutate():\n    pooled_http.stream('POST', 'https://forge.test/api/v4/projects/1')\n\n"
        "def read():\n    pooled_http.stream('GET', 'https://forge.test/api/v4/projects/1')\n"
    )

    found = [str(writer) for writer in unguarded_writers([tmp_path], tmp_path)]

    assert found == ["rogue.py:4 mutate stream with a method other than GET"]


@pytest.mark.parametrize("method", ["post", "put", "delete", "patch"])
def test_the_scan_names_an_unguarded_pooled_writer(tmp_path: Path, method: str) -> None:
    (tmp_path / "rogue.py").write_text(
        "from teatree.forge_client.pool import api as pooled_http\n\n"
        f"def mutate():\n    pooled_http.{method}('https://forge.test/api/v4/projects/1')\n"
    )
    assert len(unguarded_writers([tmp_path], tmp_path)) == 1
