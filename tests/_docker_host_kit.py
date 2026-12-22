"""A stateful stand-in for the ``docker`` CLI on a host, for scripts that list, inspect and remove images.

The store is a JSON file the test controls. Each image has an ID, a digest, a created label and one record
per reference, the way a containerd image store keeps them: a digest-only image is a record whose tag is
``<none>``. Only the commands the host scripts use are answered; any other verb or flag is logged and
refused, so a script that grows a prune, a force or a volume command turns its test red.
"""

import hashlib
import json
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

FACTORY_REPOSITORY = "registry.gitlab.com/example-group/tooling/example-factory"
LIST_FORMAT = "{{.ID}} {{.Repository}} {{.Tag}} {{.Digest}}"
BUILDX_HELP = (
    "      --all                     Remove all unused build cache\n"
    "      --max-used-space bytes    Maximum amount of disk space allowed to keep for cache\n"
)
CLASSIC_HELP = (
    "      --all                     Remove all unused build cache\n"
    "      --keep-storage bytes      Amount of disk space to keep for cache\n"
)
NO_CAP_HELP = "      --all     Remove all unused build cache\n"

_STUB = r"""#!__PYTHON__
import json, sys, time
state_path = "__STATE__"
state = json.load(open(state_path))
args = sys.argv[1:]
with open(state["log"], "a") as log:
    log.write(json.dumps(args) + "\n")
if state.get("daemon_down"):
    sys.stderr.write("Cannot connect to the Docker daemon\n")
    sys.exit(1)

def save():
    json.dump(state, open(state_path, "w"))

def find(ref):
    for image in state["images"]:
        if ref == image["id"]:
            return image
        for record in image["refs"]:
            if ref in (record["repo"] + ":" + record["tag"], record["repo"] + "@" + image["digest"]):
                return image
    return None

if args[:3] == ["builder", "prune", "--help"]:
    print(state["builder_help"])
    sys.exit(0)
if args[:2] == ["builder", "prune"]:
    sys.exit(state.get("builder_prune_rc", 0))
if args[:2] == ["image", "ls"]:
    if args[-2:] != ["--format", "__LIST_FORMAT__"]:
        sys.exit(98)
    for image in state["images"]:
        for record in image["refs"]:
            print(image["id"], record["repo"], record["tag"], image["digest"])
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    template, ref = args[3], args[4]
    image = find(ref)
    if image is None:
        sys.stderr.write("Error: No such image: " + ref + "\n")
        sys.exit(1)
    print(image["id"] if template == "{{.Id}}" else image.get("created", ""))
    sys.exit(0)
if args[:2] == ["ps", "-aq"]:
    for container in state["containers"]:
        print(container["id"])
    sys.exit(0)
if args[:1] == ["ps"] and "--filter" in args:
    wanted = [args[index + 1] for index, arg in enumerate(args) if arg == "--filter"]
    if args[-2:] != ["--format", "{{.Names}}"]:
        sys.exit(98)
    for container in reversed(state["containers"]):
        facts = {"status=" + container.get("status", "running")}
        facts |= {"label=" + key + "=" + value for key, value in container.get("labels", {}).items()}
        if container.get("name") and all(item in facts for item in wanted):
            print(container["name"])
    sys.exit(0)
if args[:2] == ["exec", "-i"]:
    names = {container.get("name") for container in state["containers"] if container.get("status", "running") == "running"}
    if args[2] not in names:
        sys.stderr.write("Error response from daemon: No such container: " + args[2] + "\n")
        sys.exit(1)
    state.setdefault("exec_stdin", []).append(sys.stdin.read())
    stdout = state.get("exec_stdout", "")
    for needle, answers in state.get("exec_answers", {}).items():
        if needle in args[-1] and answers:
            stdout = answers.pop(0)
            break
    save()
    sys.stdout.write(stdout)
    sys.exit(next((code for needle, code in state.get("exec_exits", {}).items() if needle in args[-1]), 0))
if args[:1] == ["cp"] and len(args) == 3:
    name = args[1].split(":", 1)[0]
    if name not in {container.get("name") for container in state["containers"]}:
        sys.stderr.write("Error response from daemon: No such container: " + name + "\n")
        sys.exit(1)
    sys.exit(0)
if args[:1] == ["inspect"]:
    for container in state["containers"]:
        if container["id"] in args[3:]:
            print(container["image"])
    sys.exit(0)
if args[:2] == ["image", "rm"] and len(args) == 3 and not args[2].startswith("-"):
    image = find(args[2])
    if image is None:
        sys.exit(1)
    if any(container["image"] == image["id"] for container in state["containers"]):
        sys.stderr.write("conflict: unable to delete, image is being used by a container\n")
        sys.exit(1)
    kept = []
    for record in image["refs"]:
        by_tag = args[2] == record["repo"] + ":" + record["tag"]
        by_digest = args[2] == record["repo"] + "@" + image["digest"] and record["tag"] == "<none>"
        if not (by_tag or by_digest or args[2] == image["id"]):
            kept.append(record)
    image["refs"] = kept
    state["images"] = [candidate for candidate in state["images"] if candidate["refs"]]
    save()
    sys.exit(0)
if args[:2] == ["system", "df"]:
    time.sleep(state.get("df_sleep_seconds", 0))
    print("Build Cache|" + state.get("build_cache_size", "0B"))
    sys.exit(0)
sys.stderr.write("fake docker: refusing " + " ".join(args) + "\n")
sys.exit(99)
"""


def _hex(kind: str, name: str) -> str:
    return "sha256:" + hashlib.sha256(f"{kind}-{name}".encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Image:
    name: str
    id: str
    digest: str
    repository: str

    @property
    def ref(self) -> str:
        return f"{self.repository}@{self.digest}"


@dataclass
class DockerHost:
    root: Path

    @property
    def bin_dir(self) -> Path:
        return self.root / "docker-bin"

    @property
    def state_path(self) -> Path:
        return self.root / "docker-state.json"

    @property
    def log_path(self) -> Path:
        return self.root / "docker-argv.log"

    def _load(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _save(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def install(self, *, builder_help: str = BUILDX_HELP, **flags: object) -> None:
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        stub = self.bin_dir / "docker"
        stub.write_text(
            _STUB.replace("__PYTHON__", sys.executable)
            .replace("__STATE__", str(self.state_path))
            .replace("__LIST_FORMAT__", LIST_FORMAT),
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.log_path.touch()
        state = self._load() if self.state_path.exists() else {"images": [], "containers": []}
        self._save({**state, "log": str(self.log_path), "builder_help": builder_help, **flags})

    def add_image(
        self, name: str, *, created: str = "", tags: tuple[str, ...] = (), repository: str = FACTORY_REPOSITORY
    ) -> Image:
        image = Image(name=name, id=_hex("id", name), digest=_hex("digest", name), repository=repository)
        records = [{"repo": repository, "tag": tag} for tag in ("<none>", *tags)]
        state = self._load()
        state["images"].append({"id": image.id, "digest": image.digest, "created": created, "refs": records})
        self._save(state)
        return image

    def run_container(self, image: Image) -> None:
        state = self._load()
        state["containers"].append({"id": f"container-{len(state['containers'])}", "image": image.id})
        self._save(state)

    def add_service_container(
        self, name: str, *, service: str, project: str = "example-factory", status: str = "running"
    ) -> None:
        labels = {"com.docker.compose.project": project, "com.docker.compose.service": service}
        state = self._load()
        state["containers"].append(
            {
                "id": f"container-{len(state['containers'])}",
                "image": "",
                "name": name,
                "labels": labels,
                "status": status,
            }
        )
        self._save(state)

    def answer_exec_with(self, stdout: str) -> None:
        self._save({**self._load(), "exec_stdout": stdout})

    def answer_exec_for(self, needle: str, *answers: str) -> None:
        state = self._load()
        self._save({**state, "exec_answers": {**state.get("exec_answers", {}), needle: list(answers)}})

    def exec_exits_with(self, needle: str, status: int) -> None:
        state = self._load()
        self._save({**state, "exec_exits": {**state.get("exec_exits", {}), needle: status}})

    def exec_stdin(self) -> list[str]:
        return self._load().get("exec_stdin", [])

    def references(self) -> set[str]:
        return {
            record["repo"] + (":" + record["tag"] if record["tag"] != "<none>" else "@" + image["digest"])
            for image in self._load()["images"]
            for record in image["refs"]
        }

    def argv(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
