"""Anti-relaxation + tach-soundness gate engine (BLUEPRINT §17.6.1/§17.6.2).

Scans a unified diff for the two failure modes §17.6 protects against:
incremental relaxation of lint/coverage constraints, and tach configurations
that pass their own check while enforcing no real module boundary. Findings key
off the diff's ADDED lines, so the "boilerplate baseline" (entries present
before the gate was deployed) is exempt for free. For ``# noqa`` suppressions
the scan is diff-aware (§17.6.2): an added suppression is paired with its
base-ref version by code stem, so a code already suppressed on that line is not
a NEW relaxation when it reappears because sibling codes were stripped (ruff
RUF100) — only a genuinely-newly-introduced suppression code is a finding. A
``per-file-ignores`` or ``omit`` entry is likewise not new when the same diff removes
it from the config it moved out of, following the diff's own renames.

Two severities feed the §17.6.5 WARN-not-hardfail doctrine: a :data:`BLOCK`
finding comes from a clean-separating deterministic matcher (a new unjustified
``# noqa``, a new ``omit`` entry, a lowered ``fail_under``, a committed
``--no-verify``, a new tach or import-linter boundary exemption) and refuses the commit unless
the sanctioned relax marker is present; a :data:`WARN` finding comes from a
fuzzy heuristic (possible test vacuity) and is advisory-only. A BLOCK finding
whose own line ends with ``# gate-relax[<kind>]: <reason>`` is :data:`ALLOWED`
instead, except in an INI file, whose parsers keep an inline comment as part of
the value. The consumer (``t3 tool gate-relaxation`` / the ``gate-relaxation``
prek hook) decides deny-vs-warn from the severity; this module only classifies.
"""

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from typing import Final

from teatree.quality.config_entry_moves import Entry, entries, moved
from teatree.quality.relaxation_diff import FileDiff, blank_string_literals, parse_diff
from teatree.utils.prek_config import PREK_CONFIG_NAMES

BLOCK: Final = "block"
WARN: Final = "warn"
ALLOWED: Final = "allowed"

_INI_CONFIG_FILES: Final[frozenset[str]] = frozenset({"setup.cfg", ".coveragerc", "tox.ini", ".importlinter"})
_ALLOWANCE_RE: Final[re.Pattern[str]] = re.compile(r"#\s*gate-relax\[(?P<kind>\w+)\]:(?P<reason>.*)$")

# The start of a real ``noqa`` trailing suppression marker. The code list and
# any justification after it are parsed token-by-token in
# :func:`_parse_noqa_line`, so a multi-code marker (``noqa: F401, E501``) is not
# mis-split into one code plus a spurious "justification".
_NOQA_MARKER_RE: Final[re.Pattern[str]] = re.compile(r"#\s*noqa\b")

# One ruff/flake8 suppression code token: uppercase-letter prefix + digits
# (E501, F401, PLR0913, C901, ARG002, PLR6301). The code list after ``noqa:`` is
# these tokens comma-separated; the first non-code text is the justification.
_NOQA_CODE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Z]+[0-9]+")

# A justification is meaningful only when it says WHY — a single trailing token
# is not a reason, so ANY trailing text no longer passes. It must reference an
# issue id (``#3313``) OR carry enough word-characters to be a real explanation.
_MIN_JUSTIFICATION_WORD_CHARS: Final[int] = 8
_ISSUE_REF_RE: Final[re.Pattern[str]] = re.compile(r"#\d+")


def _is_meaningful_justification(text: str) -> bool:
    stripped = text.strip()
    if _ISSUE_REF_RE.search(stripped):
        return True
    return sum(char.isalnum() for char in stripped) >= _MIN_JUSTIFICATION_WORD_CHARS


# A complexity-suppression code: McCabe C901 or the too-many-* Pylint refactor
# family PLR09xx (PLR0911 return-count, PLR0912 branch-count, PLR0913 arg-count,
# PLR0915 statement-count, PLR0916 boolean-expr-count, PLR0917 positional-count).
_COMPLEXITY_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^(?:C901|PLR09\d\d)$")

# Config files whose ADDED lines carry lint/coverage relaxation. noqa lives in
# ``.py`` sources; per-file-ignores / omit / fail_under live in these.
_LINT_COV_CONFIG_FILES: Final[frozenset[str]] = frozenset(
    {"pyproject.toml", "ruff.toml", ".ruff.toml", "setup.cfg", ".coveragerc", "tox.ini"}
)


@dataclass(frozen=True)
class RelaxationFinding:
    """One detected relaxation. ``severity`` is :data:`BLOCK` or :data:`WARN`."""

    kind: str
    path: str
    severity: str
    message: str
    line: str = ""


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class _NoqaOnLine:
    """One parsed ``# noqa`` suppression on a source line.

    ``stem`` is the code text preceding the ``#`` (stripped) — the line's symbol
    identity, used to pair an added suppression with its base-ref version across
    a diff. ``codes`` is the parsed suppression-code set; ``justified`` is whether
    a MEANINGFUL justification follows the codes (:func:`_is_meaningful_justification`
    — an issue ref or enough word-characters, not a single trailing token).
    """

    stem: str
    codes: frozenset[str]
    justified: bool


def _parse_noqa_line(line: str) -> _NoqaOnLine | None:
    """Parse a REAL trailing ``# noqa`` suppression out of one source line.

    Returns ``None`` when the line has no real trailing suppression — no code
    before the ``#`` (a pure comment line), or no ``noqa`` marker. String
    literals are blanked first so a ``noqa`` inside a string is never read as a
    suppression. The comma-separated code list is parsed token-by-token, so a
    multi-code marker (``# noqa: F401, E501``) yields the full code set and an
    empty justification — not one code plus a spurious "justification".
    """
    blanked = blank_string_literals(line)
    hash_idx = blanked.find("#")
    if hash_idx < 0:
        return None
    stem = blanked[:hash_idx].strip()
    if not stem:
        return None  # pure comment line — no code before the marker
    marker = _NOQA_MARKER_RE.match(blanked[hash_idx:])
    if not marker:
        return None
    rest = blanked[hash_idx + marker.end() :]
    codes: set[str] = set()
    if rest.startswith(":"):
        rest = rest[1:]
        while (token := _NOQA_CODE_TOKEN_RE.match(rest.lstrip())) is not None:
            codes.add(token.group(0))
            rest = rest.lstrip()[token.end() :]
            if rest.lstrip().startswith(","):
                rest = rest.lstrip()[1:]
            else:
                break
    return _NoqaOnLine(stem=stem, codes=frozenset(codes), justified=_is_meaningful_justification(rest))


def _base_noqa_by_stem(removed: list[str]) -> dict[str, _NoqaOnLine]:
    """Map each removed line's code-stem to its parsed base-ref ``# noqa``.

    The base-ref suppression for a symbol: a code already present here is not a
    NEW relaxation when it reappears on the added version of the same line — the
    noqa merely changed because sibling codes were stripped (ruff RUF100).
    """
    parsed = (_parse_noqa_line(line) for line in removed)
    return {p.stem: p for p in parsed if p is not None}


def _noqa_findings(fd: FileDiff) -> list[RelaxationFinding]:
    """Flag NEW ``# noqa`` suppressions in an added ``.py`` line, diff-aware.

    A ``# noqa`` on an added line is a finding only when it introduces a NEW
    relaxation relative to the base-ref version of the same line (paired by code
    stem across the diff, §17.6.2): a complexity code C901 / PLR09xx not already
    suppressed on that line (:data:`BLOCK` regardless of justification — the fix
    is to split the function), or a newly-suppressed or newly-unjustified code
    with no justification (:data:`BLOCK`). A pre-existing code that reappears
    because sibling codes were stripped is not a new relaxation.
    """
    if not fd.path.endswith(".py"):
        return []
    base_by_stem = _base_noqa_by_stem(fd.removed)
    findings: list[RelaxationFinding] = []
    for line in fd.added:
        added = _parse_noqa_line(line)
        if added is None:
            continue
        base = base_by_stem.get(added.stem)
        base_codes = base.codes if base is not None else frozenset()
        new_codes = added.codes - base_codes
        if any(_COMPLEXITY_CODE_RE.match(code) for code in new_codes):
            findings.append(
                RelaxationFinding(
                    kind="complexity_suppression",
                    path=fd.path,
                    severity=BLOCK,
                    message="new complexity suppression `noqa` — refactor instead of silencing",
                    line=line.strip(),
                )
            )
        elif not added.justified and (base is None or new_codes or base.justified):
            findings.append(
                RelaxationFinding(
                    kind="noqa_without_justification",
                    path=fd.path,
                    severity=BLOCK,
                    message=(
                        "new `noqa` with no adequate justification — a bare token is not a reason; "
                        "explain WHY (reference an issue id, e.g. #NNNN, or a real explanation)"
                    ),
                    line=line.strip(),
                )
            )
    return findings


# The files under a directory in the base tree, or None when that tree cannot be read.
BaseFiles = Callable[[str], list[str] | None]

_DIFF_GIT_HEADER_RE: Final[re.Pattern[str]] = re.compile(r'^diff --git "?a/(.+?)"? "?b/(.+?)"?$')
_GLOB_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[*?\[]")


def _glob_matches(path: str, glob: str) -> bool:
    return fnmatchcase(path, glob.replace("**/", ""))


def _relocate(
    entry: str, renames: dict[str, str], destinations: dict[str, Counter[str]], base_files: BaseFiles | None
) -> str:
    """Where *entry*'s files now live: the exact rename, else the directory's majority destination.

    A glob follows its directory only when most of that directory moved, the destination held nothing else, and no
    file landed under the new glob that was not under the old one. Git pairs identical files arbitrarily, so a landed
    file counts as foreign only when no file already under the old glob bears its name.
    """
    if entry in renames:
        return renames[entry]
    glob = _GLOB_CHAR_RE.search(entry)
    if glob is None:
        return entry
    directory, _, literal = entry[: glob.start()].rpartition("/")
    candidates = destinations.get(directory) if directory else None
    if not candidates:
        return entry
    destination, count = candidates.most_common(1)[0]
    relocated = posixpath.join(destination, literal + entry[glob.start() :])
    source, held = (base_files(path) if base_files else None for path in (directory, destination))
    if source is None or held is None:
        return entry
    siblings = [path for path in source if posixpath.dirname(path) == directory]
    old_names = {posixpath.basename(path) for path in source if _glob_matches(path, entry)}
    foreign = any(
        _glob_matches(new, relocated) and not _glob_matches(old, entry) and posixpath.basename(new) not in old_names
        for old, new in renames.items()
    )
    moved_whole = 2 * count > len(siblings) and all(path in renames for path in held)
    return relocated if moved_whole and not foreign else entry


def _removed_config_entries(diff: str, base_files: BaseFiles | None) -> Counter[Entry]:
    """Repo-relative entries the diff removes, relocated through its renames.

    Read from the raw diff: :func:`parse_diff` drops a deleted config's lines, and a config folded into another is one.
    Header lines count only before a file's first hunk, so a removed line that merely looks like one is just a line.
    """
    renames: dict[str, str] = {}
    destinations: defaultdict[str, Counter[str]] = defaultdict(Counter)
    removed: list[Entry] = []
    in_header, config_dir, old_path, new_path = False, None, "", ""
    for raw in diff.splitlines():
        if raw.startswith("diff "):
            in_header, config_dir = True, None
            header = _DIFF_GIT_HEADER_RE.match(raw)
            old_path, new_path = header.groups() if header else ("", "")
            if _basename(old_path) in _LINT_COV_CONFIG_FILES:
                config_dir = posixpath.dirname(old_path)
        elif raw.startswith("@@"):
            in_header = False
        elif in_header and raw.startswith("rename from "):
            renames[old_path] = new_path
            destinations[posixpath.dirname(old_path)][posixpath.dirname(new_path)] += 1
        elif config_dir is not None and raw.startswith("-"):
            removed.extend(replace(entry, glob=posixpath.join(config_dir, entry.glob)) for entry in entries(raw[1:]))
    return Counter(replace(entry, glob=_relocate(entry.glob, renames, destinations, base_files)) for entry in removed)


def _consume_moved(stripped: str, config_path: str, removed: Counter[Entry]) -> bool:
    covering = moved(stripped, config_path, removed)
    if covering is None:
        return False
    removed.subtract(covering)
    return True


def _lint_cov_findings(fd: FileDiff, removed: Counter[Entry]) -> list[RelaxationFinding]:
    """Flag new per-file-ignores / coverage-omit entries and a lowered fail_under."""
    if _basename(fd.path) not in _LINT_COV_CONFIG_FILES:
        return []
    findings: list[RelaxationFinding] = []
    for line, list_key in zip(fd.added, fd.added_list_key, strict=True):
        stripped = line.strip()
        if "per-file-ignores" in stripped and not _consume_moved(stripped, fd.path, removed):
            findings.append(
                RelaxationFinding(
                    kind="per_file_ignore_added",
                    path=fd.path,
                    severity=BLOCK,
                    message="new `per-file-ignores` entry relaxes lint enforcement for a whole file glob",
                    line=stripped,
                )
            )
        if _adds_list_entry(stripped, list_key, "omit") and not _consume_moved(stripped, fd.path, removed):
            findings.append(
                RelaxationFinding(
                    kind="coverage_omit_added",
                    path=fd.path,
                    severity=BLOCK,
                    message="new coverage `omit` entry removes a file from coverage measurement",
                    line=stripped,
                )
            )
    findings.extend(_fail_under_findings(fd))
    return findings


def _adds_list_entry(stripped: str, list_key: str, key: str) -> bool:
    """Whether an added config line introduces or extends the *key* list.

    Flags the assignment itself (INI ``key =`` or TOML ``key = [ … ]``) and, when
    the line sits INSIDE that array/list (``list_key``, tracked from the diff's
    context), a bare element. The enclosing-array check stops a quoted glob inside
    an unrelated array (a ruff ``exclude`` in the same ``pyproject.toml``) from
    being counted as an entry of *key*.
    """
    if re.match(rf"{key}\s*=", stripped):
        return True
    return list_key == key and _is_list_entry(stripped)


def _is_list_entry(stripped: str) -> bool:
    """Whether *stripped* is a non-empty list element (not a bare bracket or blank)."""
    return bool(stripped.rstrip("],").strip().strip("\"'"))


def _fail_under_findings(fd: FileDiff) -> list[RelaxationFinding]:
    """Flag a lowered coverage ``fail_under`` floor (removed value > added value)."""
    added = _fail_under(fd.added)
    removed = _fail_under(fd.removed)
    if added is not None and removed is not None and added[0] < removed[0]:
        return [
            RelaxationFinding(
                kind="coverage_floor_lowered",
                path=fd.path,
                severity=BLOCK,
                message=f"coverage `fail_under` lowered from {removed[0]} to {added[0]}",
                line=added[1],
            )
        ]
    return []


def _fail_under(lines: list[str]) -> tuple[float, str] | None:
    for line in lines:
        match = re.match(r"\s*fail_under\s*=\s*([0-9]+(?:\.[0-9]+)?)", line)
        if match:
            return float(match.group(1)), line.strip()
    return None


def _no_verify_findings(fd: FileDiff) -> list[RelaxationFinding]:
    """Flag a committed ``--no-verify`` in a shell / Makefile / CI file.

    Scoped to executable-config surfaces (``.sh``/``.bash``, a ``Makefile``,
    a ``.github/`` or CI ``.yml``/``.yaml``, a hook config) so a Python string mentioning the
    flag — this gate's own source, a test fixture, a docstring — never trips it.
    """
    base = _basename(fd.path)
    is_shell = fd.path.endswith((".sh", ".bash")) or base in {"Makefile", "makefile", "GNUmakefile"}
    is_ci = (fd.path.endswith((".yml", ".yaml")) and (".github/" in fd.path or "ci" in fd.path.lower())) or (
        base in PREK_CONFIG_NAMES
    )
    if not (is_shell or is_ci):
        return []
    return [
        RelaxationFinding(
            kind="no_verify_added",
            path=fd.path,
            severity=BLOCK,
            message="committed `--no-verify` bypasses the git hook chain",
            line=line.strip(),
        )
        for line in fd.added
        if "--no-verify" in line
    ]


_TACH_LOOSENERS: Final[tuple[tuple[re.Pattern[str], str, str], ...]] = (
    (re.compile(r"unchecked\s*=\s*true"), "tach_unchecked_added", "new `unchecked = true` exempts a module's imports"),
    (
        re.compile(r"utility\s*=\s*true"),
        "tach_utility_added",
        "new `utility = true` lets any module import it undeclared",
    ),
    (
        re.compile(r'root_module\s*=(?!\s*"forbid")'),
        "tach_root_module_loosened",
        'new `root_module` other than "forbid" leaves files outside every module unchecked',
    ),
)
_TACH_IGNORE_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|\s)#\s*tach-ignore\b")
_IMPORT_LINTER_CONFIG_FILES: Final[frozenset[str]] = frozenset({"pyproject.toml", "setup.cfg", ".importlinter"})


def _blocked(fd: FileDiff, kind: str, message: str, line: str) -> RelaxationFinding:
    return RelaxationFinding(kind=kind, path=fd.path, severity=BLOCK, message=message, line=line.strip())


def _tach_findings(fd: FileDiff) -> list[RelaxationFinding]:
    """Flag every new exemption from a module boundary (tach or import-linter) in the diff.

    A ``# tach-ignore`` in a source file, an ``ignore_imports`` entry in an
    import-linter config, and in ``tach.toml`` an ``unchecked``/``utility`` module,
    an ``exclude`` entry, a ``root_module`` other than ``"forbid"``, a new empty
    ``interfaces = []`` (tach then enforces no encapsulation), or a new
    ``ignore_type_checking_imports = true`` with no justifying comment. Per
    §17.6.2, only DIFF-ADDED lines are inspected, so the existing configuration
    is untouched.
    """
    base = _basename(fd.path)
    if fd.path.endswith(".py"):
        return [
            _blocked(fd, "tach_ignore_added", "new `# tach-ignore` exempts an import from the module boundaries", line)
            for line in fd.added
            if _TACH_IGNORE_RE.search(blank_string_literals(line))
        ]
    if base in _IMPORT_LINTER_CONFIG_FILES:
        return [
            _blocked(
                fd, "import_linter_ignore_added", "new import-linter `ignore_imports` entry exempts an import", line
            )
            for line, list_key in zip(fd.added, fd.added_list_key, strict=True)
            if _adds_list_entry(line.strip(), list_key, "ignore_imports")
        ]
    if base != "tach.toml":
        return []
    findings: list[RelaxationFinding] = []
    has_added_comment = any(line.lstrip().startswith("#") for line in fd.added)
    for line, list_key in zip(fd.added, fd.added_list_key, strict=True):
        stripped = line.strip()
        if re.match(r"interfaces\s*=\s*\[\s*\]", stripped):
            findings.append(
                _blocked(
                    fd,
                    "empty_interfaces_added",
                    "new `interfaces = []` declares an empty public API — tach then enforces no encapsulation",
                    stripped,
                )
            )
        if re.match(r"ignore_type_checking_imports\s*=\s*true", stripped) and not has_added_comment:
            findings.append(
                _blocked(
                    fd,
                    "type_check_ignore_without_comment",
                    "new `ignore_type_checking_imports = true` with no comment justifying it",
                    stripped,
                )
            )
        findings.extend(
            _blocked(fd, kind, message, stripped)
            for pattern, kind, message in _TACH_LOOSENERS
            if pattern.match(stripped)
        )
        if _adds_list_entry(stripped, list_key, "exclude"):
            findings.append(
                _blocked(fd, "tach_exclude_added", "new tach `exclude` entry hides files from it", stripped)
            )
    return findings


# An added test function whose added body carries an assertion token is not
# vacuous. Assertions include bare ``assert``, unittest ``self.assert*`` /
# ``self.fail``, ``pytest.raises`` / ``pytest.warns``, and ``raise`` (a
# must-raise contract test).
_ASSERTION_RE: Final[re.Pattern[str]] = re.compile(
    r"\bassert\b|self\.assert|self\.fail|pytest\.(?:raises|warns)|\braise\b"
)
_TEST_DEF_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:async\s+)?def\s+test_\w*\s*\(")


def _test_vacuity_findings(fd: FileDiff) -> list[RelaxationFinding]:
    """WARN when an added ``def test_…`` has no assertion token in its added block.

    A fuzzy heuristic (an assertion via a called helper is invisible here), so it
    is WARN-only per §17.6.5 — advisory, never a hard deny. It fires only when a
    test function is ADDED in this diff and the added lines up to the next
    top-level ``def`` carry no assertion token.
    """
    if not (fd.path.endswith(".py") and ("test" in _basename(fd.path) or "/tests/" in fd.path)):
        return []
    if not any(_TEST_DEF_RE.match(line) for line in fd.added):
        return []
    if _ASSERTION_RE.search("\n".join(fd.added)):
        return []
    return [
        RelaxationFinding(
            kind="possible_test_vacuity",
            path=fd.path,
            severity=WARN,
            message="an added test function has no visible assertion in the diff — confirm it is not vacuous",
        )
    ]


def scan_relaxation(diff: str, *, base_files: BaseFiles | None = None) -> list[RelaxationFinding]:
    """Return every relaxation finding in ``diff`` (BLOCK and WARN), or ``[]``.

    Vacuous-on-empty: an empty diff yields no findings. Each per-file check is
    scoped by file kind so a matcher never fires on an unrelated surface (a
    ``--no-verify`` string in a ``.py`` file, a ``# noqa`` inside a string
    literal). The consumer refuses the commit on any BLOCK finding absent the
    sanctioned relax marker and prints WARN findings advisory-only. Without
    ``base_files`` a glob that moved with its directory is judged as new.
    """
    findings: list[RelaxationFinding] = []
    removed = _removed_config_entries(diff, base_files)
    for fd in parse_diff(diff):
        findings.extend(_noqa_findings(fd))
        findings.extend(_lint_cov_findings(fd, removed))
        findings.extend(_no_verify_findings(fd))
        findings.extend(_tach_findings(fd))
        findings.extend(_test_vacuity_findings(fd))
    return [_allowed(finding) for finding in findings]


def _allowed(finding: RelaxationFinding) -> RelaxationFinding:
    """A BLOCK finding whose own line carries ``# gate-relax[<its kind>]: <reason>`` becomes :data:`ALLOWED`."""
    marker = _ALLOWANCE_RE.search(blank_string_literals(finding.line))
    if (
        finding.severity != BLOCK
        or _basename(finding.path) in _INI_CONFIG_FILES
        or marker is None
        or marker["kind"] != finding.kind
    ):
        return finding
    reason = finding.line[marker.start("reason") :].strip()
    if not _is_meaningful_justification(reason):
        return finding
    return replace(finding, severity=ALLOWED, message=f"{finding.message}, allowed on its line: {reason}")
