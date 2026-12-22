r"""Git-commit downgrade decisions for the private-repo carve-out.

Split out of :mod:`teatree.hooks.publish_surface` to keep that module under
the module-health LOC cap. This module owns the ``git commit`` half of the
carve-out: whether a quoted match on a commit BODY downgrades to
warn, given where the commit LANDS. The ``gh``/``glab`` posting half and the
shared structural primitives stay in :mod:`publish_surface`.

:func:`commit_branch_downgrades` is True when the commit's landing repo is
private (or a genuinely-unresolvable LOCAL commit that cannot leak) AND every
chained segment is provably publish-inert or a pure private post.

The structural helpers (``command_segments``, ``segment_is_pure_gh_glab_post``,
substitution/transport token checks, repo-dir resolution) are imported from
their leaf modules; the ``publish_surface``-local predicates each call needs are
imported lazily inside it to avoid an import cycle.
"""

from pathlib import Path
from typing import Final

from teatree.hooks import _commit_repo_dir, _gh_glab_hiding, _publish_detection

# Bash network pseudo-devices: a redirect TO one of these exfiltrates over the
# network, so such a redirect target is NEVER treated as a benign local write.
_NETWORK_REDIRECT_TARGETS: Final[tuple[str, ...]] = ("/dev/tcp/", "/dev/udp/")


def commit_target_downgrades(command: str, cwd: Path | None) -> bool:
    r"""Return True iff the commit BODY's repo target makes it downgrade-eligible.

    The repo the commit lands in is resolved by ``resolve_commit_dir`` -- a
    leading ``cd``/``pushd`` prefix, then ``--git-dir`` else the ``-C``-adjusted
    dir, never ``--work-tree`` -- anchored on the ambient ``cwd`` (a RELATIVE
    ``-C``/``cd`` target, e.g. a sub-agent's ``git -C ../worktree``, resolves
    against ``cwd``, never the cold hook's process cwd), else the ambient
    ``cwd`` itself for a plain commit; the nearest enclosing ``.git`` root is
    then walked up to. Three states: a known-PRIVATE enclosing repo is
    downgrade-eligible (True); a resolvable but PUBLIC/unknown enclosing repo
    hard-blocks (False), so a commit in the public clone keeps the block; NO
    resolvable commit dir at all (no ``cd``/``-C``/``--git-dir``, no ambient
    cwd, or the dir is in no git repo) FAILS-OPEN (True), because a local commit
    cannot leak and git rejects a commit outside a repo.

    The ``UNRESOLVABLE_REPO_DIR`` sentinel (a ``-C`` value carrying a
    substitution marker) hard-blocks rather than fail-opens.
    """
    from teatree.hooks.publish_surface import commit_targets_private_repo

    commit_target = _commit_repo_dir.resolve_commit_dir(command, cwd)
    if commit_target == _commit_repo_dir.UNRESOLVABLE_REPO_DIR:
        return False
    if commit_target is None:
        return True
    repo_root = _commit_repo_dir.git_root_for_dir(Path(commit_target))
    if repo_root is None:
        return True
    return commit_targets_private_repo(repo_root)


def _chained_segments_provably_inert(command: str, cwd: Path | None) -> bool:
    r"""Return True iff every NON-commit segment of ``command`` cannot publish.

    The chained-segment half of the commit carve-out: every segment that is not the ``git commit`` itself
    must be PROVABLY publish-inert (no forge tool, no execution-transport or
    substitution construct) OR a pure private ``gh``/``glab`` post that is NOT
    raw REST. Any other publishing construct fails the proof, so a chained PUBLIC
    post in the same command keeps the hard-block -- the unresolvable-body
    fail-open never relaxes a chained public post.

    A chained ``gh api`` / ``glab api`` raw-REST POST is rejected outright
    (``_segment_is_raw_rest``), mirroring the top-level proof
    ``publish_surface._segment_proves_pure_private_post``: raw REST carries its
    target in the URL PATH (no ``--repo``), so ``segment_target_is_private`` would
    fall back to the private commit CWD and wrongly vouch for a PUBLIC ``gh api
    repos/<owner>/<public>/...`` POST -- leaking the body to a public repo while
    the gate downgraded to warn.

    The CWD each segment falls back to is ITS OWN publish dir
    (:func:`_commit_repo_dir.segment_cwds`), so a chained ``cd <public-clone> &&
    gh issue create`` is judged on the clone it navigated into, not on the private
    repo the command started in.
    """
    from teatree.hooks.publish_surface import (
        _segment_is_raw_rest,
        _words_are_git_commit,
        segment_target_is_private,
        strip_cd_prefix,
    )

    segments = _gh_glab_hiding.command_segments(command)
    for words, segment_cwd in zip(segments, _commit_repo_dir.segment_cwds(command, cwd), strict=True):
        if _words_are_git_commit(words):
            continue
        if segment_is_publish_inert(words):
            continue
        rest = strip_cd_prefix(words)
        if (
            _gh_glab_hiding.segment_is_pure_gh_glab_post(words)
            and not _segment_is_raw_rest(rest)
            and segment_target_is_private(rest, segment_cwd)
        ):
            continue
        return False
    return True


def commit_branch_downgrades(command: str, cwd: Path | None) -> bool:
    r"""Return True iff a ``git commit`` command may downgrade to warn.

    The body downgrade-eligibility is decided by :func:`commit_target_downgrades`
    (a known-PRIVATE or genuinely-unresolvable-LOCAL landing repo); every CHAINED
    segment must additionally pass :func:`_chained_segments_provably_inert`. This
    is the predicate for a SCANNABLE match: an unknown-visibility repo
    is NOT eligible (the term is visible and the commit may be pushed public).
    """
    if not commit_target_downgrades(command, cwd):
        return False
    return _chained_segments_provably_inert(command, cwd)


def _commit_target_is_local(command: str, cwd: Path | None) -> bool:
    r"""Return True iff the commit lands in a resolvable LOCAL repo of ANY visibility.

    A ``git commit`` writes local history regardless of the landing repo visibility.
    The landing dir is
    resolved the usual way (``resolve_commit_dir`` -- leading ``cd``/``pushd``,
    then ``--git-dir`` else the ``-C``-adjusted dir, never ``--work-tree``,
    anchored on the ambient ``cwd``). The ``UNRESOLVABLE_REPO_DIR`` sentinel (a
    ``-C`` value carrying a substitution marker the gate cannot pin down)
    hard-blocks (returns False); a resolved dir OR no commit dir at all (a plain
    local commit git runs in the cwd) is LOCAL (True).
    """
    commit_target = _commit_repo_dir.resolve_commit_dir(command, cwd)
    return commit_target != _commit_repo_dir.UNRESOLVABLE_REPO_DIR


def command_targets_local_commit(command: str, cwd: Path | None) -> bool:
    r"""Return True iff ``command`` is a LOCAL ``git commit`` whose chain cannot publish.

    The widest commit-downgrade predicate, for the UNREADABLE-body case on a repo
    of ANY visibility. It closes the over-block where a clean ``git commit
    -F -`` / heredoc / ``-m "$VAR"`` to a PROVABLY-PUBLIC repo (the user's own
    public clone) hard-blocked merely because the body was unreadable at scan
    time -- which stuck multiple coders mid-commit. It widens the prior
    NOT-provably-public eligibility to ANY landing repo, justified because a
    commit is LOCAL and the pre-push public-leak gate re-scans commit messages
    before they reach a public remote.

    The chained-segment proof is UNCHANGED (:func:`_chained_segments_provably_inert`):
    a chained PUBLIC ``gh``/``glab`` post in the same command (``git commit -F -
    … && gh issue create --repo <PUBLIC>``) still fails the proof and keeps the
    hard-block, so the widening never relaxes a real public post. The commit is
    recognised PER SEGMENT (:func:`command_has_git_commit_segment`), so the
    chained worktree idiom (``cd <wt> && git add -A && git commit -F -``) whose
    ``git commit`` is a LATER segment still qualifies.
    """
    if not command_has_git_commit_segment(command):
        return False
    if not _commit_target_is_local(command, cwd):
        return False
    return _chained_segments_provably_inert(command, cwd)


def command_has_git_commit_segment(command: str) -> bool:
    """Return True iff ANY top-level segment is a ``git commit``.

    Wider than :func:`publish_surface.is_git_commit_command`, which recognises a
    ``git commit`` only as the command's EFFECTIVE FIRST action (after a leading
    ``cd``/``pushd`` prefix). A ``git commit`` can also sit behind a NON-``cd``
    leading segment -- the agent's standard body-file idiom writes the message
    with a ``cat > <bodyfile> <<EOF … EOF`` heredoc-writer first, and a ``true
    &&`` / setup preamble has the same shape. Each segment is tested with the
    same per-segment recogniser ``commit_branch_downgrades`` already uses, so the
    commit segment is seen wherever it sits.

    The carve-out dispatch uses this so a ``git commit`` behind such a prefix
    routes to the commit downgrade path. Safety is preserved by the per-segment
    proof in :func:`commit_branch_downgrades`: a chained PUBLIC post in the same
    command fails the proof and keeps the hard-block.
    """
    from teatree.hooks.publish_surface import _words_are_git_commit

    return any(_words_are_git_commit(words) for words in _gh_glab_hiding.command_segments(command))


def command_targets_private_only(command: str, cwd: Path | None) -> bool:
    """Return True iff ``command`` is a private-only git commit / gh-glab post.

    The BODY-INDEPENDENT half of :func:`publish_surface.carve_out_applies`: it
    decides ONLY whether the command's destination is a provably-private surface
    (a ``git commit`` landing in a known-private repo, or a pure private
    ``gh``/``glab`` post), with NO reference to the publish payload. This is what
    an UNREADABLE-body case needs: when the body file cannot be read, the
    payload-driven ``carve_out_applies`` fails closed on the unresolved-body
    marker, but a commit to a PRIVATE repo is not a public surface at all, so
    whether the body is readable is irrelevant -- the commit lands in private
    history regardless of what its message says. A PUBLIC/unknown destination
    returns False, so an unreadable body to a public surface still hard-blocks.

    Secrets are deliberately NOT considered here -- the caller scans the wide
    secret surface separately and blocks a secret on every surface before this
    is reached. Same destination logic as ``carve_out_applies``: a
    ``git commit`` segment (recognised ANYWHERE, so the agent's heredoc
    body-file idiom ``cat > <bodyfile> <<EOF … EOF; git -C <wt> commit -F
    <bodyfile>`` and any ``true &&`` preamble route to the commit path, not just
    a commit that is the literal first word) -> :func:`commit_branch_downgrades`,
    else :func:`publish_surface.command_is_pure_private_gh_glab_post`.
    """
    from teatree.hooks.publish_surface import command_is_pure_private_gh_glab_post

    if command_has_git_commit_segment(command):
        return commit_branch_downgrades(command, cwd)
    return command_is_pure_private_gh_glab_post(command, cwd)


def segment_is_publish_inert(words: list[str]) -> bool:
    r"""Return True iff ``words`` provably cannot publish a body externally.

    Publish-inert when the segment carries NO forge tool (``gh``/``glab``/
    ``curl`` as a boundary-delimited WORD in any token), NO command/process-SUBSTITUTION
    construct (``$(``/``<(``/``>(``/backtick -- a second unverifiable command),
    and NO redirect/here-doc that targets anything but a LOCAL FILE. A plain
    local file redirect / here-doc (``cat > <bodyfile> <<EOF … EOF``, ``printf
    '%s' … > <bodyfile>``) is the agent's standard idiom for MATERIALISING the
    commit's own ``-F`` body file, which is local I/O -- it cannot carry the
    body to a public surface -- so it stays inert; only a network-device
    redirect target (``> /dev/tcp/host/port``) exfiltrates and breaks the proof.
    Such a segment (``git push``, ``echo``, ``make build``, a body-file writer)
    cannot carry the commit body to a public surface.
    """
    for i, token in enumerate(words):
        if _gh_glab_hiding.token_has_substitution_marker(token):
            return False
        if _publish_detection.token_carries_forge_marker(token):
            return False
        if _gh_glab_hiding.token_is_transport_construct(token) and not _transport_token_is_local_redirect(
            token, words, i
        ):
            return False
    return True


def _transport_token_is_local_redirect(token: str, words: list[str], i: int) -> bool:
    """Return True iff a transport ``token`` is a redirect/here-doc to a LOCAL file.

    A group/subshell opener (``(``/``{``/``)``/``}``) is never a redirect, so it
    is not local-benign. A here-doc (``<<EOF``) writes local content. A redirect
    operator's target -- glued (``>file``) or the next token (``> file``) -- must
    not be a network pseudo-device (``/dev/tcp/``/``/dev/udp/``). The target
    token is NOT consumed by the caller: it stays in the per-token scan so a
    substitution / forge marker hidden in the redirect target (``> >(curl …)``)
    still breaks the proof on its own pass.
    """
    if not _gh_glab_hiding.token_is_redirect_operator(token):
        return False
    if token.startswith("<<"):
        return True
    operator = next((op for op in (">>", ">|") if token.startswith(op)), token[:1])
    glued = token[len(operator) :]
    target = glued or (words[i + 1] if i + 1 < len(words) else "")
    return not any(target.startswith(net) for net in _NETWORK_REDIRECT_TARGETS)
