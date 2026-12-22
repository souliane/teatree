import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field

from teatree.config.repos_row import UNRESOLVED_PUSH_DESTINATION, RemoteRepository, RepoAction
from teatree.forge_writer.rules import ci_files, pipeline_files, push_arguments
from teatree.forge_writer.rules.ci_files import CiPathReader, CiPathUnreadableError
from teatree.forge_writer.rules.push_destination import destination_urls, governed_targets
from teatree.forge_writer.rules.ruled import declares_no_ci_files, ruled_address
from teatree.utils.command_redaction import scrub
from teatree.utils.default_branches import default_branch_refusal, is_default_branch
from teatree.utils.default_tip import GitRun, RemoteTip, remote_default_branch, remote_tip

UNPARSEABLE_REFUSAL = UNRESOLVED_PUSH_DESTINATION
_MULTIPLE_DESTINATIONS = "the push goes to more than one URL, which the rules cannot vet together"
DryRun = Callable[[Sequence[str]], tuple[int, str]]
Record = Callable[[str], object]
Proof = Callable[[str, str], bool]
CarriedProof = Callable[[str, str, str], bool]
DRY_RUN_ATTEMPTS = 3
DRY_RUN_PAUSE_SECONDS = 3.0
NOTE_PREFIX = "git: "


def _ignore(_line: str) -> None:
    return None


def _unproved(_ref: str, _sha: str) -> bool:
    return False


def _uncarried(_address: str, _ref: str, _sha: str) -> bool:
    return False


@dataclass(frozen=True, slots=True)
class Notes:
    """Where a push rule leaves what it noticed, and how it learns that ``t3 push`` vetted a ref and commit."""

    record: Record = _ignore
    proved: Proof = _unproved
    #: ``t3 push`` found the ref at that ``host/project`` the source of its ticket's open merge request on the forge.
    carried: CarriedProof = _uncarried
    bind: Callable[[Sequence[str]], None] | None = None


@dataclass(frozen=True, slots=True)
class _Destination:
    target: RemoteRepository
    arguments: Sequence[str]
    #: ``host/project`` the push goes to, ``""`` when its URLs name more than one.
    address: str = ""


def _destination_rights(urls: Sequence[str]) -> str:
    return next((reason for url in urls if (reason := RemoteRepository.push_refusal(url))), "")


_NAME_STATUS = ("--name-status", "-z", "-M", "-C", "--find-copies-harder", "-l0", "--no-ext-diff")


@dataclass(frozen=True, slots=True)
class CiFindings:
    """What a push means for the CI definition: the protected files it changes, or why that could not be told."""

    changed: tuple[str, ...] = ()
    unverified: str = ""
    digest: str = ""

    def lines(self) -> list[str]:
        if self.changed:
            return [f"this push changes the CI definition file(s) {', '.join(self.changed)}"]
        if self.unverified:
            return [f"whether this push changes the CI definition could not be told: {self.unverified}"]
        return []


def _ci_definition_unverified(
    run: GitRun, repository: RemoteRepository, tip: str, ci_path: CiPathReader, local_sha: str
) -> CiFindings:
    project = repository.project
    try:
        configured = ci_path(project)
    except CiPathUnreadableError as exc:
        return CiFindings(unverified=f"the CI configuration path of {project} cannot be read ({exc})")
    if reason := ci_files.ci_path_refusal(configured):
        return CiFindings(unverified=reason)
    files = pipeline_files.default_branch_files(pipeline_files.file_at(run, tip), project)
    if files.refusal:
        return CiFindings(unverified=files.refusal)
    if outside := ci_files.outside_the_table(project, files.files):
        named = f"the default branch's CI files include {', '.join(outside)}, which the protected list does not name"
        return CiFindings(unverified=named, digest=pipeline_files.definition_digest(run, repository, local_sha))
    return CiFindings()


def _entries(run: GitRun, tree: str, paths: Sequence[str]) -> dict[str, str] | None:
    code, text = run("ls-tree", tree, "--", *paths)
    if code != 0:
        return None
    pairs = (line.split("\t", 1) for line in text.splitlines() if "\t" in line)
    return {path: entry for entry, path in pairs}


def _landing(run: GitRun, tip: str, theirs: str, paths: Sequence[str], *, since: str = "") -> set[str]:
    """The *paths* merging *theirs* (from *since*, else the merge base) into *tip* changes; all when unreadable."""
    if not paths:
        return set()
    base = (f"--merge-base={since}",) if since else ()
    code, text = run("merge-tree", "--write-tree", "--no-messages", *base, tip, theirs)
    merged = text.split()[0] if code == 0 and text.strip() else ""
    after = _entries(run, merged, paths) if merged else None
    before = _entries(run, tip, paths) if after is not None else None
    if after is None or before is None:
        return set(paths)
    return {path for path in paths if after.get(path) != before.get(path)}


def _own_commits_land(run: GitRun, tip: str, local_sha: str, paths: Sequence[str]) -> set[str]:
    """The *paths* a commit of the branch itself changes in a way the tip does not hold already."""
    if not paths:
        return set()
    code, text = run("log", "--no-merges", "--format=%H", f"{tip}..{local_sha}", "--", *paths)
    if code != 0:
        return set(paths)
    return {path for commit in text.split() for path in _landing(run, tip, commit, paths, since=f"{commit}^")}


def _listing(run: GitRun, *argv: str) -> str | None:
    code, text = run(*argv)
    return text if code == 0 else None


def _range_findings(run: GitRun, repository: RemoteRepository, default: RemoteTip, local_sha: str) -> CiFindings:
    """The protected files the branch changes, its commits and its merge-base diff alike, less what the tip holds."""
    tip = default.sha
    if not (base := default.base_of(run, local_sha)):
        return CiFindings(unverified=f"{local_sha[:12]} shares no history with the default branch tip {tip[:12]}")
    commits = _listing(run, "log", "--no-merges", *_NAME_STATUS, "--format=", f"{tip}..{local_sha}")
    net = _listing(run, "diff", *_NAME_STATUS, base, local_sha)
    if commits is None or net is None:
        return CiFindings(unverified=f"the commits or the net diff of {local_sha[:12]} cannot be read")
    touched = ci_files.protected_among(
        repository.project, [*ci_files.touched_paths(commits), *ci_files.touched_paths(net)], forge=repository.forge
    )
    copied = ci_files.protected_among(
        repository.project, [*ci_files.copy_sources(commits), *ci_files.copy_sources(net)], forge=repository.forge
    )
    landing = {*copied, *_landing(run, tip, local_sha, touched), *_own_commits_land(run, tip, local_sha, touched)}
    if not (changed := tuple(path for path in touched if path in landing)):
        return CiFindings()
    if not (digest := pipeline_files.definition_digest(run, repository, local_sha)):
        return CiFindings(unverified=f"the CI definition files of {local_sha[:12]} cannot be read")
    return CiFindings(changed=changed, digest=digest)


def ci_findings(
    run: GitRun, target: RemoteRepository, local_sha: str, *, remote: str, ci_path: CiPathReader
) -> CiFindings:
    if not target.refusal(RepoAction.CHANGE_CI) or (target.forge == "gitlab" and declares_no_ci_files(target.project)):
        return CiFindings()
    tip = remote_tip(run, remote)
    if not tip.sha:
        return CiFindings(unverified=f"the default branch tip of {scrub(remote)} cannot be read")
    if not tip.held:
        return CiFindings(unverified=f"the default branch tip {tip.sha[:12]} of {scrub(remote)} is not in this clone")
    if target.forge == "gitlab":
        unverified = _ci_definition_unverified(run, target, tip.sha, ci_path, local_sha)
        if unverified.unverified:
            return unverified
    return _range_findings(run, target, tip, local_sha)


def _configured_options_refusal(run: GitRun) -> str:
    """Why the push options git would send are refused; only empty values, which clear the list, are let through."""
    status, listed = run("config", "--null", "--get-all", "push.pushOption")
    if status != 0 or not any(listed.split("\0")):
        return ""
    return "push.pushOption is set, and a push option can set a merge request to merge"


class FastForwardUnknownError(Exception):
    pass


def fast_forwards(run: GitRun, tip: RemoteTip, *, ref: str, sha: str) -> bool:
    if tip.listing_failed:
        msg = f"{ref} could not be listed on the push remote"
        raise FastForwardUnknownError(msg)
    if not tip.held:
        msg = f"{ref} has no listed tip" if not tip.sha else f"the listed tip {tip.sha} of {ref} could not be fetched"
        raise FastForwardUnknownError(msg)
    code, _ = run("merge-base", "--is-ancestor", tip.sha, sha)
    if code not in {0, 1}:
        msg = f"the history from {ref} at {tip.sha} to {sha} could not be read"
        raise FastForwardUnknownError(msg)
    return code == 0


def _carried_tip(run: GitRun, url: str, ref: str, sha: str) -> str:
    if reason := default_branch_refusal(ref, remote_default=remote_default_branch(run, url)):
        raise FastForwardUnknownError(reason)
    tip = remote_tip(run, url, ref.removeprefix("refs/heads/"))
    if not fast_forwards(run, tip, ref=ref, sha=sha):
        msg = f"{ref} at {tip.sha} would not fast-forward to {sha}"
        raise FastForwardUnknownError(msg)
    return tip.sha


@dataclass(slots=True)
class _CheckedUpdates:
    destination: _Destination
    dry: push_arguments.DryRun
    notes: Notes
    ci_path: CiPathReader
    leases: list[str] = field(default_factory=list)
    refspecs: list[str] = field(default_factory=list)

    def _pin_carried_update(self, run: GitRun, update: push_arguments.Update, sha: str, reason: str) -> str:
        if self.notes.bind is None:
            return reason
        address = self.destination.address
        if not address or ruled_address([self.dry.url]) != address:
            return f"{reason}; git's reported push destination does not match the recorded forge project"
        if not self.notes.carried(address, update.destination, sha):
            return reason
        expected = _carried_tip(run, self.dry.url, update.destination, sha)
        self.leases.append(f"--force-with-lease={update.destination}:{expected}")
        return ""

    def check(self, run: GitRun, update: push_arguments.Update) -> str:
        target = self.destination.target
        reason = push_arguments.update_refusal(update) if _restricted_updates(target) else ""
        if reason and not update.keeps_the_remote_history:
            return reason
        if update.flag in {"!", "-"}:
            return ""
        resolved, commit = run("rev-parse", "--verify", "--quiet", f"{update.source}^{{commit}}")
        if resolved != 0 or not (sha := commit.strip()):
            return f"{update.source} does not resolve to a commit"
        if reason and (refusal := self._pin_carried_update(run, update, sha, reason)):
            return refusal
        self.refspecs.append(f"{sha}:{update.destination}")
        lines = ci_findings(run, target, sha, remote=self.dry.url, ci_path=self.ci_path).lines()
        if lines and not self.notes.proved(update.destination, sha):
            return f"{lines[0]}; a CI definition change goes through `t3 push`, which asks the admins first"
        for line in lines:
            self.notes.record(line)
        return ""

    def bind(self) -> str:
        if self.leases and self.notes.bind is not None:
            if len(self.refspecs) != len(self.dry.updates):
                return "the dry run rejected an update accompanying a carried branch"
            self.notes.bind(
                self.dry.pinned_arguments(self.destination.arguments, leases=self.leases, refspecs=self.refspecs)
            )
        return ""


def _restricted_updates(target: RemoteRepository) -> bool:
    return target.forge == "gitlab" or target.uses_product_workflow()


def _updates_refusal(
    run: GitRun, destination: _Destination, dry: push_arguments.DryRun, ci_path: CiPathReader, notes: Notes
) -> str:
    if not dry.urls or not dry.updates:
        return "git's own dry run of this push reported no URL or no update, so what it would push cannot be read"
    if reason := _reported_target_refusal(dry, destination.target):
        return reason
    if not _restricted_updates(destination.target) and (reason := _default_branch_rewrite(dry)):
        return reason
    checked = _CheckedUpdates(destination, dry, notes, ci_path)
    try:
        for update in dry.updates:
            if reason := checked.check(run, update):
                return reason
    except FastForwardUnknownError as exc:
        return str(exc)
    return checked.bind()


def _reported_target_refusal(dry: push_arguments.DryRun, target: RemoteRepository) -> str:
    if reason := _destination_rights(dry.urls):
        return reason
    reported = RemoteRepository.from_url(dry.url)
    return "git's dry run named a different repository" if reported is not None and reported != target else ""


def _dry_run_answer(dry_run: DryRun, arguments: Sequence[str], notes: Notes) -> tuple[int, str]:
    """Ask git's dry run again while it fails outright; every failure is recorded with its exit status."""
    for attempt in range(1, DRY_RUN_ATTEMPTS + 1):
        code, text = dry_run(push_arguments.dry_run_arguments(arguments))
        if code == 0 or push_arguments.parse_porcelain(text).updates:
            return code, text
        again = attempt < DRY_RUN_ATTEMPTS
        notes.record(
            f"the dry run of this push failed with exit {code} (try {attempt} of {DRY_RUN_ATTEMPTS})"
            + (f"; trying again in {DRY_RUN_PAUSE_SECONDS:g}s" if again else "")
        )
        if again:
            time.sleep(DRY_RUN_PAUSE_SECONDS)
    return code, text


def _dry_run_refusal(
    run: GitRun, answer: Callable[[], tuple[int, str]], destination: _Destination, ci_path: CiPathReader, notes: Notes
) -> str:
    code, text = answer()
    dry = push_arguments.parse_porcelain(text)
    if len(set(dry.urls)) > 1:
        return _MULTIPLE_DESTINATIONS
    if code != 0 and not dry.updates:
        return (
            "git's own dry run of this push failed, so the refs it would update cannot be read "
            f"(after {DRY_RUN_ATTEMPTS} tries)"
        )
    return _updates_refusal(run, destination, dry, ci_path, notes)


def _reported_destination_refusal(dry_run: DryRun, arguments: Sequence[str], notes: Notes) -> str:
    if reason := push_arguments.unknown_flag_refusal(arguments):
        return reason
    code, text = _dry_run_answer(dry_run, arguments, notes)
    reported = push_arguments.parse_porcelain(text)
    if not reported.urls:
        return "the push destination cannot be established: git's dry run reported no URL"
    if code != 0 and not reported.updates:
        return "the push destination cannot be established: git's dry run failed"
    return _destination_rights(reported.urls) or _reported_rule_refusal(reported)


def _reported_rule_refusal(reported: push_arguments.DryRun) -> str:
    if len(set(reported.urls)) > 1:
        return _MULTIPLE_DESTINATIONS
    if targets := governed_targets(reported.urls):
        return (
            f"{targets[0].project}: the push URL is a ruled repository the remote lookups did not name, "
            "so the push cannot be vetted"
        )
    return _default_branch_rewrite(reported)


def _default_branch_rewrite(reported: push_arguments.DryRun) -> str:
    """A forced update or a delete of a default branch: refused here too, where the rules cover no other ref."""
    rewrites = (update for update in reported.updates if update.flag in {"+", "-"})
    if (update := next((u for u in rewrites if is_default_branch(u.destination)), None)) is None:
        return ""
    return f"{push_arguments.update_refusal(update)}, and {update.destination} is a default branch"


NO_NOTES = Notes()


def push_refusal(
    run: GitRun, dry_run: DryRun, arguments: Sequence[str], ci_path: CiPathReader, *, notes: Notes = NO_NOTES
) -> str:
    urls = destination_urls(run, push_arguments.destination_operand(arguments))
    if reason := _destination_rights(urls):
        return reason
    targets = governed_targets(urls)
    if not targets:
        return _reported_destination_refusal(dry_run, arguments, notes)
    if len(targets) > 1:
        return _MULTIPLE_DESTINATIONS
    target = targets[0]

    def dry_run_answer() -> tuple[int, str]:
        return _dry_run_answer(dry_run, arguments, notes)

    flags_refusal = push_arguments.refusal if _restricted_updates(target) else push_arguments.unknown_flag_refusal
    refusal = (
        flags_refusal(arguments)
        or _configured_options_refusal(run)
        or _dry_run_refusal(run, dry_run_answer, _Destination(target, arguments, ruled_address(urls)), ci_path, notes)
    )
    return f"{target.project}: {refusal}" if refusal else ""


def pushed_refusal(run: GitRun, *, remote: str, ref: str, carried: Collection[str] = ()) -> str:
    urls = destination_urls(run, [remote])
    if reason := _destination_rights(urls):
        return reason
    targets = governed_targets(urls)
    if len(targets) > 1:
        return _MULTIPLE_DESTINATIONS
    if targets and _restricted_updates(targets[0]) and (refusal := push_arguments.ref_refusal(ref, carried)):
        return f"{targets[0].project}: {refusal}"
    return ""


def pushed_ci_findings(run: GitRun, *, remote: str, local_sha: str, ci_path: CiPathReader) -> CiFindings:
    if (target := RemoteRepository.from_url(remote)) is None:
        targets = governed_targets(destination_urls(run, [remote]))
        if len(targets) != 1:
            return CiFindings()
        target = targets[0]
    return ci_findings(run, target, remote=remote, local_sha=local_sha, ci_path=ci_path)
