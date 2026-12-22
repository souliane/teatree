r"""Bash command surface parsing for the quote-scanner gate.

Extracted from :mod:`teatree.hooks.quote_scanner` to keep that module
under the project's per-file LOC ceiling. The public quote-scanner API
(scan_text, format_*, log_decision, extract_publish_payload)
lives in ``quote_scanner.py`` and delegates the
shell-grammar work to the helpers here.

The parser walks a Bash command string in two passes:

1. :mod:`teatree.hooks._shell_lexer` produces a token stream where bash
    shell grammar is honoured (``\<NL>`` removed token-internally,
    ``;``/``|``/``&``/``&&``/``||`` emitted as standalone metachars
    regardless of whitespace, ANSI-C ``$'...'`` decoded properly per
    the bash man-page).
2. Per-command argument walkers iterate over the WORD tokens of each
    command segment and pull out body-flag values, heredoc-style content,
    and attached short-option payloads (``-d'{...}'``).

Indirect body sources we cannot inspect (``gh api --input -``, opaque
``-d @file`` references, a missing ``git commit -F`` message file) fail
closed via a sentinel string that downstream scanning treats as a HIGH
match. A missing ``gh``/``glab`` ``--body-file`` is the one exception:
an absent drafted PR/issue body is "needs-inline", not a leak, so it
contributes no payload rather than a fail-closed HIGH.

Publish-surface DETECTION (which command shapes are a publish at all) lives
in :mod:`teatree.hooks._publish_detection`: the contiguous-substring catalogue
here plus the token-aware ``api`` / ``git commit`` / opaque-forge-transport
classifiers there, so an interspersed persistent flag cannot break detection.
This module owns body / title / secret-surface EXTRACTION.
"""

from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Final

from teatree.hooks import _parser_primitives as _primitives
from teatree.hooks._body_file_resolution import (
    BodyFileContext,
    command_body_file_base,
    commit_body_file_base,
    heredoc_files_map,
    piped_stdin_writer_body,
    unredirected_heredoc_bodies,
    walk_body_file_flags,
)
from teatree.hooks._curl_payload import _json_body_fields, _walk_curl_args, curl_groups
from teatree.hooks._forge_write_detection import (
    _curl_urls,
    _is_curl_forge_url,
    command_has_forge_free_text_publish,
    graphql_document_is_read,
    segment_is_forge_cli_write,
    segment_reads_stdin_content,
    walk_forge_free_text,
)
from teatree.hooks._inline_body_resolution import resolve_inline_body_value, resolve_short_cluster
from teatree.hooks._program_start import canonical_forge_leader, strip_wrapper_prefix, wrapper_prefix_len
from teatree.hooks._publish_detection import (
    _segment_is_git_message_publish,
    command_has_interpreter_forge_transport,
    command_has_opaque_forge_transport,
    command_has_token_aware_publish_surface,
    extract_title_fragments,
    segment_is_api_write,
    segment_is_substring_publish,
    segment_word_lists,
)
from teatree.hooks._python_rest_detection import (
    command_has_python_rest_publish_surface,
    is_python_leader,
    segment_is_python_rest_publish,
)
from teatree.hooks._segment_stdin import t3_stdin_texts
from teatree.hooks._shell_lexer import Token, TokenKind, split_commands, tokenize

# ── Publish-surface substring catalogues ────────────────────────────

# The ``gh``/``glab``/``git``/``curl`` contiguous-substring spellings now live
# in :data:`_publish_detection._LEADER_PUBLISH_SUBSTRINGS`, keyed by their owning
# leader so a read-only ``grep``/``cat``/``rg`` that merely QUOTES one is not a
# publish (the false positive). ``gh``/``glab api`` stays WRITE-only / token-aware
# (:func:`_publish_detection.segment_is_api_write`, effective method ≠ GET).

# t3 sub-commands that publish on the user's behalf. The segment between ``t3``
# and the verb varies — an overlay name for the overlay-scoped verbs, nothing at
# all for the top-level review ones — so we match the verb-segment substring
# directly: ``review post-comment`` matches ``t3 review post-comment`` whatever
# precedes the verb.
T3_PUBLISH_VERBS: Final[tuple[str, ...]] = (
    "notify send",
    "notify dm",
    "review post-comment",
    "slack react",
)


def _segment_is_t3_publish(words: list[str]) -> bool:
    """Return True iff ``words`` is a ``t3``-led segment carrying a publish verb.

    Keyed to the segment's own leading executable so a read-only
    ``grep "notify send"`` (leader ``grep``) is not misread as a ``t3`` post,
    and a ``cd <wt> && t3 <overlay> notify send`` (the publish verb on its own
    ``t3``-led segment) is correctly detected. The leader is read past its env,
    navigation and wrapper prefix (:func:`_program_start.strip_wrapper_prefix`, so
    ``timeout 60 t3`` and ``uv run t3`` lead with ``t3``) and canonicalised to the
    executable basename, so a path-form leader (``./t3``, ``/usr/local/bin/t3``) is
    recognised the same as a bare ``t3``. The overlay segment between ``t3`` and the
    verb is arbitrary, so the verb-segment substring is matched against the
    canonicalised joined words.
    """
    program = strip_wrapper_prefix(words)
    if not program or PurePosixPath(program[0]).name != "t3":
        return False
    joined = " ".join(["t3", *program[1:]])
    return any(needle in joined for needle in T3_PUBLISH_VERBS)


def is_publish_command(command: str) -> bool:
    """Return True iff the Bash command would publish to an external surface.

    Detection is per-SEGMENT and keyed to each segment's own leading executable:

    - the leader-keyed substring catalogue
        (:func:`_publish_detection.segment_is_substring_publish`) catches the
        common ``gh``/``glab``/``git``/``curl`` spellings ONLY in a segment whose
        own leader is that tool -- so a read-only ``grep "glab mr create"`` /
        ``cat | grep "gh issue create"`` / ``rg "git commit -m"`` that merely
        QUOTES the spelling in an argument is NOT a publish;
    - the ``t3`` publish verbs (:func:`_segment_is_t3_publish`), likewise keyed
        to a ``t3``-led segment; and
    - the token-aware per-segment checks
        (:func:`_publish_detection.command_has_token_aware_publish_surface`) catch
        the ``git [global-flags] commit`` after a ``-C``/``--git-dir`` flag and the
        raw-REST ``gh``/``glab api`` WRITE (effective method ≠ GET) regardless of
        flag ordering. A read-only ``gh``/``glab api`` GET is NOT a publish.
    - a python REST-publish segment
        (:func:`_publish_detection.command_has_python_rest_publish_surface`) --
        a ``python3``/``python``-led segment POSTing/PATCHing to a forge REST
        API (``requests``/``httpx``/``urllib``/a raw ``http.client`` call),
        the SAME write-method + forge-target shape as ``gh``/``glab api``,
        just authored in Python instead of CLI flags.
    - any non-read ``gh``/``glab`` verb carrying free text, or a forge-bound
        ``curl`` write (:func:`_forge_write_detection.command_has_forge_free_text_publish`).
    - a forge call hidden inside a command-string INTERPRETER argument
        (:func:`_publish_detection.command_has_interpreter_forge_transport`) --
        ``sh -c "gh pr create --body X"``, ``eval "gh ..."``, ``ssh host gh ...``.
        The forge tool never reaches an argv position the substring / api /
        git-commit detectors parse, so a STANDALONE wrapper-hidden post counts as a
        publish of its own, for BOTH leak gates; the destination-aware
        gates then fail closed on the unscannable body. A read-only
        inspection that merely QUOTES a forge token (``rg 'sh -c "gh"'``) has a
        non-interpreter leader and is NOT classified as a publish.
    """
    for words in segment_word_lists(command):
        if segment_is_substring_publish(words) or _segment_is_t3_publish(words):
            return True
    return (
        command_has_token_aware_publish_surface(command)
        or command_has_python_rest_publish_surface(command)
        or command_has_forge_free_text_publish(command)
        or command_has_interpreter_forge_transport(command)
    )


# Per-command argument-walker dispatch tables --------------------------

# Body-bearing long options (value follows the flag as next token or attached via
# ``=``), spelled from :data:`_primitives.BODY_LONG_OPTION_FIELDS` — the deliberately narrower
# half of the body catalogue, because this walker runs on EVERY segment rather
# than under a forge leader.
_BODY_FLAG_NAMES: Final[frozenset[str]] = frozenset(f"--{name}" for name in _primitives.BODY_LONG_OPTION_FIELDS)

# ``gh api`` / ``glab api`` field-assignment flags.
API_FIELD_FLAGS: Final[frozenset[str]] = frozenset({"--field", "--raw-field", "-f", "-F"})


def _walk_python_script(words: list[str], payloads: list[str]) -> None:
    """Extract a python ``-c "<script>"`` inline script argument as a payload.

    Python owns no ``--body``/``--file`` grammar of its own, so the generic
    body-flag/file walkers never see the script text a REST-publish call
    lives in. A heredoc-fed script's body is captured separately (and
    unconditionally, regardless of leader) by :func:`extract_bash_payload`'s
    heredoc-body pass -- this walker covers only the ``-c`` inline form. The
    caller gates this on :func:`_python_rest_detection.segment_is_python_rest_publish`
    so an unrelated python ``-c`` one-liner (a local computation, a secret
    read for LOCAL use) is never dumped into the wide secret-scan surface
    :func:`extract_secret_scan_text` runs regardless of destination (review finding: gating on the leader alone
    over-widened that surface).
    """
    i = 0
    n = len(words)
    while i < n:
        if words[i] == "-c" and i + 1 < n:
            payloads.append(words[i + 1])
            i += 2
            continue
        i += 1


def _walk_body_flags(words: list[str], raws: list[str], payloads: list[str], base: "Path | None", leader: str) -> None:
    """Extract ``--body``/``--description``/``--message``/``--title``/``-m``/``-b`` payloads.

    Handles both space-separated (``--body "x"``) and equals-separated
    (``--body=x``) forms. Each extracted value is passed through
    :func:`_body_file_resolution.resolve_inline_body_value`, which resolves a
    ``$(cat <path>)`` command substitution to the file content and a ``$VAR`` to
    its environment value (``base`` is the cold-hook cwd fallback for a relative
    cat path); a LIVE unresolvable indirection (one bash would expand) yields the
    fail-closed sentinel so the scan blocks rather than reads an unexpanded shell
    token. ``raws`` carries each value token's verbatim source span (parallel to
    ``words``) so the resolver can tell a single-quoted INERT ``$(...)`` (the body
    is the literal text — scanned) from a live one — an embedded substitution in a
    body the gate can read is no longer mis-flagged as unresolvable.

    ``leader`` selects the short-flag grammar: ``glab`` adds the ``-d``
    description short flag it uses on ``mr``/``issue`` ``create``/``update``,
    which ``gh`` uses for the boolean ``--draft`` and so is glab-only.
    """
    short_flags = (
        _primitives.BODY_SHORT_FLAGS | _primitives.GLAB_BODY_SHORT_FLAGS
        if leader == "glab"
        else _primitives.BODY_SHORT_FLAGS
    )
    cluster_publishes = _segment_publishes_cluster(words, leader)
    i = 0
    n = len(words)
    while i < n:
        word = words[i]
        if word in _BODY_FLAG_NAMES and i + 1 < n:
            payloads.append(resolve_inline_body_value(words[i + 1], base, raws[i + 1]))
            i += 2
            continue
        attached_handled = False
        for flag in _BODY_FLAG_NAMES:
            attached = _primitives.attached_value(word, flag + "=")
            if attached is not None:
                payloads.append(resolve_inline_body_value(attached, base, raws[i]))
                attached_handled = True
                break
        if attached_handled:
            i += 1
            continue
        if word in short_flags or cluster_publishes:
            payloads.extend(resolve_short_cluster(words[i:], raws[i:], short_flags, base))
        i += 2 if word in short_flags and i + 1 < n else 1


def _segment_publishes_cluster(words: list[str], leader: str) -> bool:
    return (
        (leader in {"gh", "glab"} and segment_is_forge_cli_write(words))
        or (leader == "git" and _segment_is_git_message_publish(words))
        or (leader == "t3" and _segment_is_t3_publish(words))
    )


def _handle_api_input(arg: str, payloads: list[str]) -> None:
    """Read a ``--input`` argument: stdin or missing file → fail closed.

     A literal ``-`` is a STDIN body the PreToolUse hook cannot read before the
     command runs, so it carries :data:`_primitives.UNAVAILABLE_BODY_SOURCE_SENTINEL` and the
     gate renders the actionable "write the body to an absolute file" message.
    A NAMED file that does not exist is a missing FILE, so it keeps the
     generic :data:`_primitives.FAIL_CLOSED_SENTINEL` whose "body file is missing" advice fits.
    """
    if arg == "-":
        payloads.append(_primitives.UNAVAILABLE_BODY_SOURCE_SENTINEL)
        return
    content = _primitives.read_file_arg(arg)
    if content is None:
        payloads.append(_primitives.FAIL_CLOSED_SENTINEL)
        return
    payloads.append(content)
    payloads.extend(_json_body_fields(content))


def _api_field_assignments(words: list[str], raws: list[str]) -> Iterator[tuple[str, str, bool]]:
    """Yield each api field's ``name=value`` token, its source span, and whether ``@`` reads a file.

    The attached spellings (``--field=body=x``, ``-fbody=x``) go through the same
    :func:`_parser_primitives.attached_api_field` grammar detection uses.
    """
    i = 0
    n = len(words)
    while i < n:
        word = words[i]
        if word in API_FIELD_FLAGS and i + 1 < n:
            yield words[i + 1], raws[i + 1], _field_flag_reads_file(word)
            i += 2
            continue
        attached = _primitives.attached_api_field(word)
        if attached is not None:
            yield attached, raws[i], _field_flag_reads_file(word)
        i += 1


def _walk_api_fields(words: list[str], raws: list[str], payloads: list[str], base: "Path | None") -> None:
    """Extract every ``gh``/``glab`` field value and ``--input`` body.

    A body-named field (``name`` only on a release route) is STRICT and fails closed
    when unreadable. Every other field value is published by the write too, so it is
    scanned LENIENTLY: an unresolvable plumbing ``$VAR`` never newly fails closed.
    A read (a GET, a graphql query document) publishes nothing, so its fields stay unscanned.
    """
    strict_names = _primitives.BODY_FIELD_NAMES - (set() if _api_route_has_prose_name(words) else {"name"})
    lenient = (segment_is_api_write(words) or segment_is_forge_cli_write(words)) and not graphql_document_is_read(words)
    for assignment, raw, reads_file in _api_field_assignments(words, raws):
        if assignment.partition("=")[0] in strict_names:
            _handle_field_assignment(assignment, payloads, base, raw, reads_file=reads_file)
        elif lenient:
            resolved: list[str] = []
            _handle_field_assignment(assignment, resolved, base, raw, reads_file=reads_file)
            payloads.extend(part for part in resolved if part not in _primitives.BODY_SOURCE_SENTINELS)
    for i, word in enumerate(words):
        if word == "--input" and i + 1 < len(words):
            _handle_api_input(words[i + 1], payloads)
        attached = _primitives.attached_value(word, "--input=")
        if attached is not None:
            _handle_api_input(attached, payloads)


def _api_route_has_prose_name(words: list[str]) -> bool:
    """Return True when an API route renders ``name`` as a release title.

    GitHub and GitLab reuse ``name`` for many structured identifiers. Only their
    release resource routes publish it as reader-facing prose; deeper routes such
    as release asset links keep their identifier semantics.
    """
    for word in words:
        parts = word.split("?", 1)[0].strip("/").split("/")
        if len(parts) in {4, 5} and parts[0] == "repos" and parts[3] == "releases":
            return True
        if len(parts) in {3, 4} and parts[0] == "projects" and parts[2] == "releases":
            return True
    return False


def _field_flag_reads_file(flag_token: str) -> bool:
    """Return True iff this api field flag gives a leading ``@`` its file-read meaning.

    Both CLIs document ``-F``/``--field`` as the TYPED flag whose value is read
    from a file when it opens with ``@`` (``@-`` reads stdin), while
    ``-f``/``--raw-field`` sends the value verbatim. So an ``@mention`` opening a
    raw-field body is prose, and resolving it as a path would fail the gate
    closed on a comment that publishes nothing the gate cannot read.
    """
    return flag_token.startswith(("--field", "-F"))


def _handle_field_assignment(
    arg: str, payloads: list[str], base: "Path | None", raw: str = "", *, reads_file: bool = False
) -> None:
    """Parse a ``-F <name>=value`` style argument and append the resolved value.

    A ``@<path>`` value on a typed flag (``reads_file``) is read through
    :func:`_handle_api_input`, so the file the forge would upload is scanned and
    an unreadable one — or a ``@-`` stdin body — fails closed. Everything else
    resolves through :func:`_inline_body_resolution.resolve_inline_body_value` —
    the SAME path the ``--body``/``-m``/positional-NOTE handling uses — so a
    ``-f description=$(cat <path>)`` field is scanned against the file content
    rather than the literal ``$(cat …)`` token.

    ``raw`` is the whole field TOKEN's verbatim source span — ``name=`` included
    — and is handed on WHOLE, with the offset at which the value starts. The
    resolver's two liveness checks need different halves of it and one slice can
    serve neither: the ``$VAR`` patterns are anchored, so against the full span a
    live ``description="$VAR"`` matches nothing, reads as inert prose, and the
    gate scans the unexpanded token while bash publishes the variable's real
    value; the ``$(...)`` walk carries quote state, so against a value-only span
    the opening ``'`` of ``'body=… $(date) …'`` is missing and an INERT
    substitution bash passes verbatim reads as live, hard-blocking an ordinary
    comment. A span the name cannot be located in yields "", which the resolver
    already reads as live.
    """
    if "=" not in arg:
        return
    name, _, value = arg.partition("=")
    if reads_file and value.startswith("@"):
        _handle_api_input(value[1:], payloads)
        return
    name_at = raw.find(f"{name}=")
    if name_at < 0:
        payloads.append(resolve_inline_body_value(value, base))
        return
    payloads.append(resolve_inline_body_value(value, base, raw, name_at + len(name) + 1))


# ── Command-segment walking ─────────────────────────────────────────


def _walk_command_segment(segment: list[Token], payloads: list[str], ctx: "BodyFileContext") -> None:
    """Route a single command segment to the right argument walkers.

    Leading benign-prefix tokens (env-assignments, ``cd``/``pushd`` nav, one
    transparent argv wrapper -- ``xargs gh``, ``env GH_PAGER= gh``,
    ``/usr/bin/gh``) are stripped index-parallel from ``words`` and ``raws`` and
    the leader is canonicalised to the real forge tool's basename BEFORE the
    per-command walkers dispatch, so a wrapper/path-hidden ``gh``/``glab``/``git``
    body is extracted the same as the bare form. Previously the leader-keyed
    walkers (``gh``/``glab api`` fields, ``curl``, python ``-c``) keyed on the
    RAW first word (``xargs``, ``/usr/bin/gh``, a lowercase ``foo=1`` prefix),
    silently skipped, and the body went unscanned -- detection said "publish"
    while extraction produced nothing, failing OPEN.
    """
    from teatree.hooks._t3_positional_body import append_t3_positional_body

    word_tokens = [tok for tok in segment if tok.kind is TokenKind.WORD]
    all_words = [tok.value for tok in word_tokens]
    if not all_words:
        return
    # Strip the benign env/cd/wrapper prefix from BOTH parallel lists by the same
    # count so ``words`` and ``raws`` stay index-aligned. ``raws`` carries the
    # verbatim source span (quotes intact) of each WORD; the inline-body resolver
    # reads it to tell a LIVE ``$(...)`` bash would expand (double-quoted /
    # unquoted ⇒ fail closed) from an INERT one bash passes verbatim
    # (single-quoted ⇒ the body is fully present and scanned) — so a commit/note
    # body that merely MENTIONS a ``$(...)`` snippet is no longer mis-classified
    # as an unreadable source.
    all_raws = [tok.raw for tok in word_tokens]
    skip = wrapper_prefix_len(all_words)
    words = all_words[skip:]
    raws = all_raws[skip:]
    if not words:
        return
    first = canonical_forge_leader(all_words)
    # All segments get the generic body-flag walker since gh, glab, git,
    # and t3 all accept ``--body``/``--message``/``-m``/``-b``. The canonical
    # leader selects glab's extra ``-d`` description short flag.
    _walk_body_flags(words, raws, payloads, ctx.base, first)
    # ``t3 review post-comment`` and ``t3 <overlay> notify send|dm`` carry the body as a
    # positional. A review post also takes the ``--body-file`` and uses ``--file`` as a
    # diff ANCHOR, not a body-file, so for it the generic body-file walker is SKIPPED and
    # the anchored source is never scanned.
    if append_t3_positional_body(words, raws, payloads, ctx):
        return
    walk_body_file_flags(
        words, payloads, leader=first, ctx=ctx, cluster_publishes=_segment_publishes_cluster(words, first)
    )
    if first in {"gh", "glab"}:
        _walk_api_fields(words, raws, payloads, ctx.base)
        if segment_is_forge_cli_write(words):
            walk_forge_free_text(words, raws, payloads, ctx, first)
    if first == "curl":
        transfers = curl_groups(words[1:])
        forge_groups = {
            index
            for index, (_, positions) in enumerate(transfers)
            if any(_is_curl_forge_url(url) for url in _curl_urls(positions))
        }
        publish_groups = forge_groups | {
            index
            for index, (_, positions) in enumerate(transfers)
            if any(segment_is_substring_publish(["curl", url]) for url in _curl_urls(positions))
        }
        group_targets = {index: index in forge_groups for index in publish_groups}
        _walk_curl_args(words, payloads, raws=raws, base=ctx.base, group_targets=group_targets)
    # Gated on the ACTUAL classification (write verb + forge URL), not merely
    # the python leader: ``extract_bash_payload`` also backs
    # ``extract_secret_scan_text``, which runs on EVERY Bash command
    # regardless of destination -- an unconditional append here would dump
    # any unrelated python ``-c`` one-liner's full source (a local
    # computation, a secret read for LOCAL use) into that wide surface and
    # false-block it as a "publish payload" it never was.
    if is_python_leader(first) and segment_is_python_rest_publish(words, " ".join(words)):
        _walk_python_script(words, payloads)


# ── Body extraction ─────────────────────────────────────────────────


def extract_bash_payload(command: str, *, fail_closed_body_file: bool = False, cwd: Path | None = None) -> str:
    r"""Concatenate every body-like fragment the command surface carries.

    The command is tokenized once via :mod:`teatree.hooks._shell_lexer`
    so shell-equivalent spellings (line continuations both token-
    internal and between-token, ANSI-C ``$'...'`` quoting, unspaced
    metacharacters) collapse to the same logical token stream bash
    itself would execute. Then each command segment is routed to the
    right per-command argument walker.

    Indirect body sources (``gh api --input -``, missing files, opaque
    ``-d @file`` references) fail closed via the sentinel. A
    ``--body-file``/``-F <path>`` reference whose body is written earlier in
    the same command — by a ``> path <<EOF … EOF`` heredoc or by a
    ``printf``/``echo > path`` redirect, including when the path is the same
    unexpanded ``$f`` / ``$(mktemp)`` token in both the write and the
    reference — resolves to that in-command body instead of failing closed.

    ``fail_closed_body_file`` controls an UNREADABLE ``gh``/``glab`` body
    file: ``False`` (default, the quote scanner) keeps the behaviour
    (an absent draft body contributes nothing); ``True`` (the
    destination-aware bare-reference gates) appends the
    fail-closed sentinel so a PUBLIC file-body post whose body the gate
    cannot read hard-blocks instead of slipping through unread.

    A ``git commit -F <relpath>`` body file is resolved against the dir whose
    repo the commit LANDS in (the command's own ``cd``/``-C``/``--git-dir``,
    via :func:`_body_file_resolution.commit_body_file_base`); a ``cd <dir> && gh
    pr create --body-file <relpath>`` body file is resolved against the command's
    leading ``cd`` dir (:func:`_body_file_resolution.command_body_file_base`);
    else the harness-provided ``cwd``. This handles the cold hook's reset cwd, so
    the gate scans the real body and applies the private-repo carve-out instead
    of fail-closing on a clean post whose body it could not read.
    """
    # Bash drops NUL bytes from its input, so removing them changes nothing bash runs.
    command = command.replace(_primitives.REASON_MARKER, "")
    parts: list[str] = []
    tokens = tokenize(command)
    # Heredocs fed straight to a CONSUMER (stdin / ``$(cat <<EOF)``) are part of
    # the published payload and are appended below; their presence ALSO resolves
    # a ``git commit -F -`` stdin body (the heredoc feeds git's stdin), so the
    # ``-F -`` walker emits no spurious sentinel and never double-counts.
    unredirected_heredocs = unredirected_heredoc_bodies(command)
    ctx = BodyFileContext(
        heredoc_files=heredoc_files_map(command, tokens),
        fail_closed_body_file=fail_closed_body_file,
        base=commit_body_file_base(command, cwd) or command_body_file_base(command, cwd) or cwd,
        stdin_piped_body=piped_stdin_writer_body(tokens, reads_stdin_content=segment_reads_stdin_content),
        has_unredirected_heredoc=bool(unredirected_heredocs),
    )
    for segment in split_commands(tokens):
        _walk_command_segment(segment, parts, ctx)
    parts.extend(t3_stdin_texts(command, ctx.base))
    # Heredocs still need to be parsed against the raw command — the lexer treats
    # them as regular content since heredoc bodies live on subsequent physical
    # lines. Only heredocs fed straight to a CONSUMER (stdin / ``$(cat <<EOF)``)
    # are emitted here; a ``> path <<EOF`` heredoc writes to a file resolved by
    # path-pairing, so emitting it blanket would scan an unposted scratch body
    # and double-count a posted one.
    parts.extend(unredirected_heredocs)
    # A forge call hidden inside a command-string interpreter argument
    # (``sh -c "gh ... --body X"``, ``eval``, ``ssh host gh``) or a live
    # ``$(...)`` substitution carries its body in an opaque token the walkers
    # cannot descend into. The sentinel is appended for BOTH gate modes -- not
    # only a destination-aware gate (``fail_closed_body_file``) but
    # ALSO the quote gate (``fail_closed_body_file=False``) -- so a wrapper-hidden
    # publish fails closed on EVERY leak gate rather than slipping through the
    # quote gate unread. This runs only when the command is already a
    # publish (the caller gates on :func:`is_publish_command`), so a benign
    # ``echo $(date)`` -- not a publish -- is never scanned here. A transparent
    # wrapper (``xargs gh``, ``/usr/bin/gh``) is NOT opaque: its leader
    # canonicalises to the forge tool and its body is extracted above.
    if command_has_opaque_forge_transport(command):
        parts.append(_primitives.FAIL_CLOSED_SENTINEL)
    return "\n".join(parts)


# ── Secret-scan surfaces ────────────────────────────────────


def _api_field_values(words: list[str]) -> list[str]:
    """Return EVERY ``-f``/``-F``/``--field``/``--raw-field`` field VALUE.

    The body extractor keeps only ``body=`` assignments; a secret can equally
    live in a ``-f title=`` or any other field of a ``gh api`` / ``glab api``
    call, so the secret scan reads every field value (the part after ``=``)
    regardless of field name. Bare values (no ``=``) are kept as-is. The attached
    spelling (``--field=title=…``, ``-ftitle=…``) is read through the same
    :func:`_parser_primitives.attached_api_field` grammar as the walkers above.
    """
    return [assignment.partition("=")[2] or assignment for assignment, _, _ in _api_field_assignments(words, words)]


def extract_secret_scan_text(command: str) -> str:
    """Concatenate EVERY surface a secret must be blocked on, regardless of destination.

    A secret leaks on ALL surfaces (a title, a short ``-t`` flag, a
    ``gh api -f title=`` field), not only the description body the carve-out
    is about. This widens the secret check beyond :func:`extract_bash_payload`
    to also cover the title / commit-subject fragments
    (:func:`extract_title_fragments`) and every ``gh``/``glab api`` field value
    (:func:`_api_field_values`), so :func:`publish_surface.contains_secret`
    sees them before the destination skip can short-circuit a scan.
    """
    parts = [extract_bash_payload(command, fail_closed_body_file=False)]
    parts.extend(extract_title_fragments(command))
    for words in segment_word_lists(command):
        # Canonicalise the leader (transparent wrapper stripped, basename taken)
        # so a secret in a ``xargs gh api -f title=…`` / ``/usr/bin/gh api …``
        # field is scanned too, not just the bare ``gh api`` form.
        if canonical_forge_leader(words) in {"gh", "glab"}:
            parts.extend(_api_field_values(words))
    return "\n".join(part for part in parts if part)


# ── First-segment words ─────────────────────────────────────────────


def first_segment_words(command: str) -> list[str]:
    """Return the WORD-value list of the FIRST command segment.

    Anything after the first command-separator operator is a separate command
    (review round-2 #1, round-3 #2).
    """
    tokens = tokenize(command)
    segments = split_commands(tokens)
    if not segments:
        return []
    return [tok.value for tok in segments[0] if tok.kind is TokenKind.WORD]
