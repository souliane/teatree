"""Leak-gated fast push: stage → scan → commit → push → PR opened when none is.

The escape hatch for session hand-offs and token exhaustion: everything the
hook chain runs is skipped EXCEPT the leak gates, which are re-enforced
in-process here so bypassing the hooks never bypasses leak protection. The content
gate is the canonical privacy scan (credentials, opaque ids and the personal and host
shapes), and it reads the pushed branch name as well as the content. A push to a proven-private remote skips the
email, home-path, IP and host-name detectors; credentials are scanned on every push. The push names its destination
explicitly (``<scanned commit>:refs/heads/x``, ``--no-follow-tags``): a
``remote.origin.push`` remap and ``push.followTags`` would each otherwise publish a
ref the scan never saw.

The gates run over the PUSH RANGE, not the staged delta. ``git push`` here bypasses the
hook chain, so it delivers every committed-but-unpushed commit on the branch, and the
content gates read all of them. :mod:`teatree.core.push.push_range` computes the
set the remote does not hold, including merge-forward handling, so a merge-forward push
is not refused for commits the target already holds.

Any finding is a hard refusal: nothing is committed, nothing is pushed. So is a range
nothing can bound — fail closed, exactly as ``_branch_guard_finding`` already does for an
unresolvable default branch.

The empty-delta guard is re-enforced in-process for the same reason the leak gates are, and nothing at the pre-push
stage performs this check. It gates pull-request CREATION alone — the push still lands, because a withheld pull
request must never strand the work it was checkpointing. ``pr_from_branch_would_be_empty`` fails CLOSED, so an
unreadable probe opens the pull request rather than suppressing one the branch genuinely owes. The guard-rail
ratchet gates pull-request creation the same way: a branch that shrinks a guard rail pushes, but no agent opens its
pull request. So does what the branch's owner waits for (``BranchOwnership.opening_wait``), the same answer
``ensure-pr`` reads before it opens one.
"""

import json
import sys
import tempfile
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Final, Protocol

import httpx

from teatree.config.closed_projects import ProjectWriteRefusedError, refuse_write
from teatree.config.repos_row import RemoteRepository
from teatree.core.authoring_credential import (
    UnapprovableAuthorError,
    authoring_credential_for_remote,
    authorized_pr_host,
    unapprovable_author_refusal,
)
from teatree.core.backend_protocols import BackendResolutionError, CodeHostBackend, PullRequestSpec
from teatree.core.forge_host_factory import code_host_for_writing
from teatree.core.forge_pr_probe import PrProbe, probe_open_pr
from teatree.core.forge_push_refs import BranchRef
from teatree.core.gates.privacy_gate import remote_is_proven_private
from teatree.core.modelkit.checkout_tree import stage_carried
from teatree.core.overlay_ownership import with_instance_labels
from teatree.core.overlays.forge_write_hook import forge_write_hook
from teatree.core.push.commit_trailers import banned_trailer_refusal
from teatree.core.push.factory_commit_identity import own_namespace_signer, ship_as_factory
from teatree.core.push.judged_push import PushExecution, PushRefusal, checked_forge, push_judged
from teatree.core.push.new_merge_request import new_merge_request
from teatree.core.push.pr_withheld import (
    PR_PROJECT_REFUSAL,
    PR_REFUSALS,
    PR_TEXT_PR_REFUSAL,
    UNAPPROVABLE_AUTHOR_PR_REFUSAL,
)
from teatree.core.push.push_range import PushRange, diff_line_paths, path_for_line
from teatree.core.send_proxy import OutboundBlockedError
from teatree.forge_credentials import ForgeTokenState, resolve_repo_token
from teatree.hooks.bot_push_gate import bot_proposed_commit_error, bot_push_error
from teatree.hooks.pushed_text import PRIVACY_FINDINGS_EXIT_CODE
from teatree.hooks.remote_holds import RemoteHoldings
from teatree.utils import git, git_remote
from teatree.utils.default_branches import default_branch_refusal
from teatree.utils.env import environ
from teatree.utils.forge import forge_from_remote
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import read_only_diff
from teatree.utils.gitlab_project_path import canonical_project_path, read_project_path
from teatree.utils.run import CommandFailedError, run_allowed_to_fail, run_checked

LEAK_GATES: Final[tuple[str]] = ("secret-scan",)

_MESSAGE_PATH = "<commit-message>"
_RANGE_MESSAGE_PATH = "<unpushed-commit-messages>"
_RANGE_OBJECT_PATH = "<unpushed-commit-objects>"
_REF_NAME_PATH = "<ref-name>"


@dataclass(frozen=True, slots=True)
class LeakFinding:
    gate: str
    path: str
    detail: str


@dataclass(slots=True)
class FastPushOutcome:
    ok: bool
    branch: str
    executed_gates: tuple[str, ...] = ()
    findings: list[LeakFinding] = field(default_factory=list)
    committed: bool = False
    pushed: bool = False
    pr_url: str = ""
    pr_action: str = ""
    pr_skip_reason: str = ""
    message: str = ""

    @property
    def pr_refusal(self) -> str:
        return self.pr_skip_reason if self.pr_action in PR_REFUSALS else ""

    def refused(self, finding: LeakFinding) -> "FastPushOutcome":
        self.ok = False
        self.findings.append(finding)
        return self


class ForgeClient(Protocol):
    def open_pr(self, *, branch: str) -> PrProbe: ...  # pragma: no branch

    def create_pr(self, *, branch: str, title: str, body: str) -> str: ...  # pragma: no branch


@dataclass(frozen=True, slots=True)
class _GlabIdentity:
    repo: Path
    env: dict[str, str]
    hostname: str

    def _get_json(self, endpoint: str) -> object:
        return json.loads(
            run_checked(["glab", "api", endpoint, "--hostname", self.hostname], cwd=self.repo, env=self.env).stdout
        )

    def project_path(self, project: str) -> str:
        msg = f"GitLab project {project} could not be resolved to a path"
        try:
            path = read_project_path(project, self._get_json)
        except (CommandFailedError, ValueError) as exc:
            raise ProjectWriteRefusedError(msg) from exc
        if not path:
            raise ProjectWriteRefusedError(msg)
        return path

    def current_user(self) -> str:
        account = self._get_json("user")
        return str(account.get("username") or "") if isinstance(account, dict) else ""


class GlabForge:
    def __init__(self, repo: Path) -> None:
        self._repo = repo

    def open_pr(self, *, branch: str) -> PrProbe:
        return probe_open_pr(self._repo, branch)

    def create_pr(self, *, branch: str, title: str, body: str) -> str:
        remote = git.remote_url(repo=str(self._repo))
        origin = git_remote.web_base_from_remote(remote)
        if not origin or not (named := canonical_project_path(git_remote.slug_from_remote(remote))):
            msg = "the git remote does not name a GitLab project"
            raise ProjectWriteRefusedError(msg)
        credential = authoring_credential_for_remote(remote, fallback=self._owner_token)
        if credential.refusal:
            raise UnapprovableAuthorError(credential.refusal)
        env = self._env(credential.token)
        if env is None:
            return ""
        identity = _GlabIdentity(self._repo, env, httpx.URL(origin).netloc.decode())
        project = identity.project_path(named)
        refuse_write(project)
        destination = f"{origin}/{project}"
        if named != project:
            canonical_credential = authoring_credential_for_remote(destination, fallback=self._owner_token)
            if canonical_credential != credential:
                msg = (
                    f"{destination} uses a different authoring credential. Update the git remote before opening its MR"
                )
                raise UnapprovableAuthorError(canonical_credential.refusal or msg)
        else:
            destination = remote
        if refusal := unapprovable_author_refusal(identity, destination):
            raise UnapprovableAuthorError(refusal)

        def create(fields: dict[str, str]) -> str:
            result = run_checked(
                [
                    "glab",
                    "mr",
                    "create",
                    "--source-branch",
                    branch,
                    "--title",
                    fields["title"],
                    "--description",
                    fields["description"],
                    *(("--label", fields["labels"]) if fields.get("labels") else ()),
                    "--repo",
                    f"{origin}/{project}",
                    "--yes",
                ],
                cwd=self._repo,
                env=env,
            )
            urls = [token for token in result.stdout.split() if token.startswith("http")]
            return urls[-1] if urls else ""

        forge_writes = forge_write_hook()
        fields = {"source_branch": branch, "title": title, "description": body}
        if labels := ",".join(with_instance_labels([])):
            fields["labels"] = labels
        if forge_writes is None:
            return create(fields)
        return forge_writes.guarded_glab(credential.token, "POST", destination, fields, create)

    def _owner_token(self) -> str:
        resolution = resolve_repo_token(str(self._repo), credential="gitlab_token")
        return resolution.token if resolution.state is ForgeTokenState.TOKEN else ""

    @staticmethod
    def _env(token: str) -> dict[str, str] | None:
        return {**environ(), "GITLAB_TOKEN": token} if token else None


class CodeHostForge:
    """A forge reached through the repo's own code host: its writes go through the forge-write guard."""

    def __init__(self, repo: Path) -> None:
        self._repo = repo

    def open_pr(self, *, branch: str) -> PrProbe:
        return probe_open_pr(self._repo, branch)

    def create_pr(self, *, branch: str, title: str, body: str) -> str:
        host = self._host()
        if isinstance(host, str):
            raise UnapprovableAuthorError(host)
        labels = with_instance_labels([])
        spec = PullRequestSpec(repo=str(self._repo), branch=branch, title=title, description=body, labels=labels)
        return str(host.create_pr(spec).get("web_url") or "")

    def _host(self) -> CodeHostBackend | str:
        try:
            host = code_host_for_writing(git.remote_url(repo=str(self._repo)))
        except BackendResolutionError as exc:
            return str(exc)
        return authorized_pr_host(host, str(self._repo))


_FORGE_CLIENTS: Final = {"gitlab": GlabForge, "github": CodeHostForge}


def forge_for_repo(repo: Path) -> ForgeClient | None:
    client = _FORGE_CLIENTS.get(forge_from_remote(git.remote_url(repo=str(repo))))
    return None if client is None else client(repo)


class LeakGateScan:
    """The content gates, over the whole PUSH RANGE plus the staged diff, message and branch name.

    The range is what ``git push`` will actually deliver; the staged diff and the
    pending message are what this invocation is about to add to it. Both are in scope
    because either alone leaves a hole: staged-only misses a secret committed in an
    earlier turn, range-only misses the commit this call has not made yet.
    """

    def __init__(
        self,
        repo: Path,
        message_text: str,
        push_range: PushRange,
        *,
        branch: str,
        private_destination: bool = False,
    ) -> None:
        self._repo = repo
        self._message_text = message_text
        self._range = push_range
        self._branch = branch
        self._private_destination = private_destination

    def run(self) -> list[LeakFinding]:
        return self._secret_scan()

    def _secret_scan(self) -> list[LeakFinding]:
        script = _privacy_scan_script()
        if script is None:
            return [LeakFinding(gate="secret-scan", path="", detail="scripts/privacy_scan.py not found — fail closed")]
        scanned = self._scan_lines()
        scan_text = "\n".join(line for line, _ in scanned)
        with tempfile.NamedTemporaryFile("w", suffix=".diff", delete=False, encoding="utf-8") as handle:
            handle.write(scan_text)
            scan_path = Path(handle.name)
        try:
            result = run_allowed_to_fail(
                [sys.executable, "-P", str(script), str(scan_path), "--json", *self._destination_flag()],
                expected_codes=None,
            )
        finally:
            scan_path.unlink(missing_ok=True)
        if result.returncode == 0:
            return []
        if result.returncode != PRIVACY_FINDINGS_EXIT_CODE:
            detail = f"privacy scanner could not run (exit {result.returncode}) — fail closed"
            return [LeakFinding(gate="secret-scan", path="", detail=detail)]
        findings = json.loads(result.stdout)
        return [
            LeakFinding(
                gate="secret-scan",
                path=path_for_line(scanned, int(item["line"])),
                detail=f"{item['category']}: {item['match']}",
            )
            for item in findings
        ]

    def _staged_diff(self) -> str:
        return run_checked(["git", *read_only_diff("--cached")], cwd=self._repo).stdout

    def _destination_flag(self) -> tuple[str, ...]:
        return ("--private-destination",) if self._private_destination else ()

    def _scan_lines(self) -> list[tuple[str, str]]:
        """``(line, owning path)`` for every line the scanner sees, in scan order.

        The scanner reports findings by LINE NUMBER into the concatenated blob, so the
        path column has to be built from the same concatenation — one pass, never two
        that can drift apart.
        """
        staged_diff = self._staged_diff().rstrip("\n")
        pairs: list[tuple[str, str]] = []
        for diff_text in (self._range.diff_text, staged_diff):
            pairs.extend(zip(diff_text.splitlines(), diff_line_paths(diff_text), strict=True))
        pairs.extend((line, _MESSAGE_PATH) for line in self._message_text.splitlines())
        pairs.extend((line, _RANGE_MESSAGE_PATH) for line in self._range.commit_messages.splitlines())
        pairs.extend((line, _RANGE_OBJECT_PATH) for line in self._range.commit_objects_blanked.splitlines())
        pairs.append((self._branch, _REF_NAME_PATH))
        return pairs


def _privacy_scan_script() -> Path | None:
    script = Path(__file__).resolve().parents[4] / "scripts" / "privacy_scan.py"
    return script if script.is_file() else None


class FastPusher:
    """Sub-minute leak-gated ship: the hook chain is bypassed BECAUSE the gates ran here."""

    def __init__(self, *, repo: Path, message: str = "", remaining: str = "", forge: ForgeClient | None = None) -> None:
        self._repo = repo
        self._message = message
        self._remaining = remaining
        self._forge = forge

    def run(self) -> FastPushOutcome:
        branch = git.current_branch(repo=str(self._repo))
        sending = self._admitted_forge(branch)
        if isinstance(sending, LeakFinding):
            return FastPushOutcome(ok=False, branch=branch, findings=[sending])
        message = self._message or f"chore(wip): fast-push checkpoint ({branch})"
        message_text = f"{message}\n{self._remaining}" if self._remaining else message
        holdings, refused = self._new_commit_findings(message_text, forge=sending)
        if refused:
            return FastPushOutcome(ok=False, branch=branch, findings=refused)
        push_range = PushRange.resolve(self._repo, holdings)
        if push_range is None:
            detail = (
                "refusing to fast-push: could not resolve what this push would newly expose "
                "(git could not walk the range) — fail closed"
            )
            return FastPushOutcome(ok=False, branch=branch, findings=[LeakFinding("push-range", "", detail)])
        self._stage()
        staged_tree = self._rev("write-tree")
        staged = run_checked(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            cwd=self._repo,
        ).stdout.splitlines()
        findings = LeakGateScan(
            self._repo,
            message_text,
            push_range,
            branch=branch,
            private_destination=remote_is_proven_private(sending.push_url()),
        ).run()
        if findings:
            return FastPushOutcome(ok=False, branch=branch, executed_gates=LEAK_GATES, findings=findings)
        outcome = FastPushOutcome(ok=True, branch=branch, executed_gates=LEAK_GATES, message=message)
        remote_url = sending.push_url()
        signer = cache(own_namespace_signer)
        bot_error = bot_push_error(
            repo=self._repo, remote=("origin", remote_url), refs=([(push_range.tip, "")], True), signer=signer
        )
        if staged and not bot_error:
            bot_error = bot_proposed_commit_error(self._repo, remote_url, signer=signer)
        outcome.executed_gates = (*LEAK_GATES, "bot-identity")
        if bot_error:
            outcome.ok = False
            outcome.findings.append(LeakFinding(gate="bot-identity", path="<commit-identity>", detail=bot_error))
            return outcome
        if staged:
            self._commit(message)
            outcome.committed = True
        return self._send(outcome, push_range.tip, staged_tree, forge=sending)

    def _admitted_forge(self, branch: str) -> ForgeGit | LeakFinding:
        if guard := self._branch_guard_finding(branch):
            return guard
        sending = checked_forge(ForgeGit(str(self._repo)))
        return LeakFinding("push-guard", "", sending.detail) if isinstance(sending, PushRefusal) else sending

    def _send(
        self, outcome: FastPushOutcome, scanned_tip: str, staged_tree: str, *, forge: ForgeGit
    ) -> FastPushOutcome:
        """Push the commit the scan read, by its id; a branch that moved since is refused with nothing sent."""
        if not (commit := self._judged_commit(scanned_tip, staged_tree, committed=outcome.committed)):
            return outcome.refused(
                LeakFinding("push-guard", "", "the branch moved since the scan, so nothing is pushed")
            )
        branch = BranchRef(outcome.branch, commit=commit)
        pushed = push_judged(forge, branch, execution=PushExecution(hooks=Hooks.RAN_ELSEWHERE))
        if isinstance(pushed, PushRefusal):
            return outcome.refused(LeakFinding("push-guard", "", pushed.detail))
        process = pushed.process
        if process.returncode:
            raise CommandFailedError(process.args, process.returncode, process.stdout, process.stderr)
        outcome.pushed = True
        self._upsert_pr(outcome, destination=forge.push_url())
        return outcome

    def _stage(self) -> None:
        if not stage_carried(self._repo):
            raise CommandFailedError(["git", "add"], 1, "", f"the changes of {self._repo} could not be staged")

    def _rev(self, *args: str) -> str:
        done = run_allowed_to_fail(["git", *args], expected_codes=None, cwd=self._repo)
        return done.stdout.strip() if done.returncode == 0 else ""

    def _judged_commit(self, scanned_tip: str, staged_tree: str, *, committed: bool) -> str:
        """HEAD when it is what the scan read: the scanned tip, or one commit of the scanned index on it; else ""."""
        head = self._rev("rev-parse", "--verify", "HEAD^{commit}")
        if not committed:
            return head if head == scanned_tip else ""
        parent, tree = self._rev("rev-parse", "--verify", "HEAD^"), self._rev("rev-parse", "--verify", "HEAD^{tree}")
        return head if (parent, tree) == (scanned_tip, staged_tree) else ""

    def _new_commit_findings(self, message_text: str, *, forge: ForgeGit) -> tuple[RemoteHoldings, list[LeakFinding]]:
        holdings = PushRange.held_by_remote(self._repo, forge=forge)
        if holdings.refusal:
            return holdings, [LeakFinding("push-range", "", holdings.refusal)]
        trailers = banned_trailer_refusal(
            self._repo,
            tip="HEAD",
            held_tips=holdings.tips,
            remote_url=forge.push_url(),
            pending_message=message_text,
        )
        if trailers:
            return holdings, [LeakFinding("banned-trailers", "<commit-message>", trailers)]
        shipped = ship_as_factory(self._repo, tip="HEAD", held_tips=holdings.tips, destination=forge.push_url())
        return holdings, [LeakFinding("bot-identity", "<commit-identity>", shipped.refusal)] if shipped.refusal else []

    def _branch_guard_finding(self, branch: str) -> LeakFinding | None:
        """Refuse before anything is committed a branch that is, or cannot be shown not to be, the default branch."""
        refusal = default_branch_refusal(branch, remote_default=default_branch_or_empty(str(self._repo)) or None)
        return LeakFinding("branch-guard", "", f"refusing to fast-push: {refusal}") if refusal else None

    def _commit(self, message: str) -> None:
        cmd = ["git", "commit", "-m", message]
        if self._remaining:
            cmd.extend(["-m", f"REMAINING:\n{self._remaining}"])
        run_checked(Hooks.RAN_ELSEWHERE.on(cmd), cwd=self._repo)

    def _upsert_pr(self, outcome: FastPushOutcome, *, destination: str) -> None:
        """An open pull request keeps its text; a new one opens with the composer's text of the whole change."""
        forge = self._forge or forge_for_repo(self._repo)
        if forge is None:
            outcome.pr_action = "skipped"
            return
        repository = RemoteRepository.from_url(git.remote_url(repo=str(self._repo)))
        if repository != RemoteRepository.from_url(destination):
            outcome.pr_action = PR_TEXT_PR_REFUSAL
            outcome.pr_skip_reason = "the fetch and push addresses name different repositories"
            return
        opening = new_merge_request(
            str(self._repo),
            outcome.branch,
            open_request=lambda: forge.open_pr(branch=outcome.branch),
        )
        if opening.open_url:
            outcome.pr_url, outcome.pr_action = opening.open_url, "updated"
            return
        if opening.withheld is not None:
            outcome.pr_action, outcome.pr_skip_reason = opening.withheld
            return
        text = opening.text
        try:
            outcome.pr_url = forge.create_pr(branch=outcome.branch, title=text.title, body=text.description)
        except (ProjectWriteRefusedError, OutboundBlockedError) as refusal:
            if isinstance(refusal, httpx.TransportError):
                raise
            outcome.pr_action, outcome.pr_skip_reason = PR_PROJECT_REFUSAL, str(refusal)
            return
        except UnapprovableAuthorError as refusal:
            outcome.pr_action = UNAPPROVABLE_AUTHOR_PR_REFUSAL
            outcome.pr_skip_reason = str(refusal)
            return
        outcome.pr_action = "created"
