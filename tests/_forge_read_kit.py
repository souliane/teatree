import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
import psycopg2
from django.db import connection
from psycopg2 import sql

from teatree.agent_sandbox.bridge import BridgeConfig, BridgeServer
from teatree.agent_sandbox.grants import GrantScope
from teatree.forge_writer.fingerprint import fingerprint
from teatree.utils.env import RUN_TASK_ENV
from tests._database_url import database_url_of
from tests._private_database_url import private_database_url
from tests._real_core_kit import RealCore
from tests._test_home import home_under

PROJECT = "example/other"
TOKEN = "fake-read-token-0001"
FIXTURES = Path(__file__).parent / "fixtures" / "moved" / "forge_reads"
JOB_LOG = b"\x1b[0;32m$ prek run\x1b[0m\nall hooks passed\n"
ARTIFACT = b"PK\x05\x06" + b"\x00" * 18
SNIPPET = b"# Plan\n\n- first step\n"
STORAGE = "https://storage.example-cdn.net/artifacts/702.zip"
REDIRECTS = {
    "/api/v4/projects/example%2Fother/jobs/702/artifacts": STORAGE,
    "/api/v4/projects/example%2Fother/jobs/703/artifacts": "https://gitlab.com/api/v4/projects/123/members",
}


def install_transport() -> None:
    def answer(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        with Path(os.environ["FAKE_FORGE_REQUESTS"]).open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "method": request.method,
                        "url": str(request.url),
                        "fingerprint": fingerprint(request.headers.get("PRIVATE-TOKEN", "")),
                    }
                )
                + "\n"
            )
        assert request.method == "GET"
        if str(request.url) == STORAGE:
            return httpx.Response(200, content=ARTIFACT)
        assert str(request.url).startswith("https://gitlab.com/api/v4/")
        if os.environ.get("FAKE_FORGE_ANSWER") == "crash":
            msg = f"transport failed while holding {request.headers['PRIVATE-TOKEN']}"
            raise RuntimeError(msg)
        if request.headers.get("PRIVATE-TOKEN") != TOKEN:
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        path = request.url.path
        if path.endswith("/user"):
            return httpx.Response(200, json={"id": 42, "username": "example-bot"})
        if "/members/all/" in path:
            return httpx.Response(200, json={"access_level": 20})
        if any(kind in path for kind in ("/pipelines/", "/jobs/", "/snippets/")):
            return _pipeline_answer(path) if "/pipelines/" in path else _raw_answer(request)
        if path.startswith("/api/v4/projects/"):
            return httpx.Response(200, json={"id": 123, "path_with_namespace": PROJECT})
        msg = f"unexpected forge read: {request.url}"
        raise AssertionError(msg)

    httpx.HTTPTransport.handle_request = answer


def _raw_answer(request: httpx.Request) -> httpx.Response:
    if "/snippets/" in request.url.path:
        return httpx.Response(200, content=SNIPPET)
    if location := REDIRECTS.get(request.url.raw_path.decode()):
        return httpx.Response(302, headers={"Location": location})
    return httpx.Response(200, content=JOB_LOG if request.url.path.endswith("/trace") else ARTIFACT)


def _pipeline_answer(path: str) -> httpx.Response:
    if os.environ.get("FAKE_FORGE_ANSWER") == "large":
        return httpx.Response(200, stream=httpx.ByteStream(b'"' + b"x" * (1024 * 1024 + 1) + b'"'))
    if os.environ.get("FAKE_FORGE_ANSWER") == "redirect":
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/answer"})
    pipeline = path.split("/pipelines/", 1)[1].split("/", 1)[0]
    return httpx.Response(200, content=(FIXTURES / f"pipeline_{pipeline}_jobs.json").read_bytes())


SEED = """
import django, json, os, pathlib, sys
django.setup()
from teatree.ops.models import GitLabProject, Operator
from teatree.seam_default import overlay_settings
from teatree.secret_store import secret_registry
from teatree.core.models import ConfigSetting
Operator.objects.all().delete()
ConfigSetting.objects.set_value('overlays', {'t3-teatree': {}})
from tests._declared_repos import entry, merged
ConfigSetting.objects.set_value('repos', merged([entry('other', 'example/other', actions=['read'])]))
kind = sys.argv[1]
if kind == 'bot':
    container = secret_registry.cluster_id(overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY)
    pathlib.Path(os.environ['FACTORY_SECRET_DIR'], container).write_text('fake-read-token-0001\\n')
GitLabProject.objects.learn(123, 'example/other')
"""


def copy_test_core(root: Path) -> RealCore:
    (root / "loop").mkdir()
    launcher = root / "core-t3"
    launcher.write_text(f"#!{sys.executable}\nfrom t3_bootstrap import main\nmain()\n")
    launcher.chmod(0o755)
    return RealCore(root, launcher, database_url_of(connection.settings_dict))


@dataclass
class Reader:
    root: Path
    database_url: str
    env: dict[str, str]
    config: BridgeConfig
    token: str
    bridged: bool

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        if not self.bridged:
            return subprocess.run(
                [sys.executable, "-m", "teatree", "forge_read", *args],
                cwd=self.config.cwd_root / "ticket",
                env={**self.env, RUN_TASK_ENV: "727"},
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        return subprocess.run(
            [sys.executable, "-m", "teatree.agent_sandbox.t3_shim", "teatree", "forge_read", *args],
            cwd=self.config.cwd_root / "ticket",
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": self.env["PYTHONPATH"].split(os.pathsep, 1)[1],
                "FACTORY_AGENT_BRIDGE_DIR": str(self.config.directory),
                "FACTORY_AGENT_RUN_TOKEN": self.token,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def rows(self, table: str) -> list[dict[str, object]]:
        with closing(psycopg2.connect(self.database_url)) as database, database.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT row_to_json(t) FROM {} AS t ORDER BY id").format(sql.Identifier(table)))
            return [row for (row,) in cursor.fetchall()]

    def lines(self, name: str) -> list[dict[str, object]]:
        path = self.root / name
        if name == "logs":  # each overlay the worker runs under keeps its own log directory
            return [
                json.loads(line[line.index("{") :])
                for log in sorted((self.root / "xdg" / "teatree").glob("*/logs/teatree-*.log"))
                for line in log.read_text().splitlines()
                if "{" in line
                and any(
                    logger in line for logger in ("teatree.forge_client.forge_read ", "teatree.forge_identity.grants ")
                )
            ]
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@contextmanager
def reading_worker(
    root: Path, core: RealCore, kind: str = "bot", answer: str = "", *, bridged: bool = False
) -> Iterator[Reader]:
    with private_database_url() as database_url:
        home = home_under(root)
        (root / "secrets").mkdir()
        support = root / "support"
        support.mkdir()
        (support / "sitecustomize.py").write_text(
            "import logging\nlogging.basicConfig(level=logging.ERROR)\n"
            "from tests._forge_read_kit import install_transport\ninstall_transport()\n"
        )
        own_core = replace(core, database_url=database_url)
        environment = {
            **own_core.env,
            # The project settings: the worker's audit lines are read back from the dated log file they configure.
            "DJANGO_SETTINGS_MODULE": "teatree.settings",
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "XDG_DATA_HOME": str(root / "xdg"),
            "FACTORY_SECRET_DIR": str(root / "secrets"),
            "FACTORY_ROLE": "worker",
            "PYTHONPATH": str(support) + os.pathsep + own_core.env["PYTHONPATH"],
            "FAKE_FORGE_REQUESTS": str(root / "requests"),
            "FAKE_FORGE_ANSWER": answer,
        }
        subprocess.run(
            [sys.executable, "-c", SEED, kind], env=environment, check=True, capture_output=True, text=True, timeout=30
        )
        workspaces = root / "workspaces"
        (workspaces / "ticket").mkdir(parents=True)
        config = BridgeConfig(
            directory=Path(tempfile.mkdtemp(prefix="fr-", dir="/tmp")),
            src_dir=root,
            t3_command=(str(core.launcher),),
            python=sys.executable,
            env=environment,
            cwd_root=workspaces,
        )
        token = config.grants.mint(
            task_id=727,
            mcp_flags=(),
            lifetime_seconds=600,
            scope=GrantScope(("example/ticket-project#727",)),
            env={},
        )
        server = None
        try:
            if bridged:
                server = BridgeServer(config, config.grants)
            yield Reader(root, database_url, environment, config, token, bridged)
        finally:
            if server is not None:
                server.stop()
            shutil.rmtree(config.directory)
