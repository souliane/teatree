"""The modes an e2e spec declares it runs in, and whether the factory's e2e lane serves one of them.

The suite's ``e2e_repos`` entry may carry a ``modes`` table: ``marker``, the word that opens a declaration, and
``served``, the modes the lane runs a spec in (some of :func:`~teatree.core.modelkit.e2e_lane.counting_targets`). A
declaration is a comment line that starts with the marker and goes on with mode names only, split by commas or
spaces. The scan visits comments in the source without interpreting string contents. A spec with no declaration runs
as any spec does. Each declaration must name at least one of the lane's modes for the spec to run there.
"""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from teatree.config.loader import load_e2e_repos
from teatree.core.modelkit.e2e_lane import SPEC_TARGETS, counting_targets

_CODE_TOKEN = re.compile(
    r"""
    (?P<line>(?:^|(?<=[\u2028\u2029]))[^\S\r\n\u2028\u2029]*//)[^\r\n\u2028\u2029]*
    | //[^\r\n\u2028\u2029]*
    | (?P<block>/\*)
    | '(?:[^'\\\r\n]++|\\(?:\r\n|[\s\S]))*+'
    | "(?:[^"\\\r\n]++|\\(?:\r\n|[\s\S]))*+"
    | (?:(?P<line_start>^|(?<=[\u2028\u2029]))|=>|\b(?:return|throw|yield|case)|[=(:,;!?\[&|])[\t ]*+
        (?P<regexp>/(?![/*])(?:[^/\\[\r\n\u2028\u2029]++|\\[^\r\n\u2028\u2029]|
        \[(?:[^\]\\\r\n\u2028\u2029]++|\\[^\r\n\u2028\u2029])*+\])++/[a-z]*)
    | [`{}]
    """,
    re.MULTILINE | re.VERBOSE,
)
_TEMPLATE_BOUNDARY = re.compile(r"(?:[^`\\$]++|\\[\s\S]|\$(?!\{))*+(`|\$\{)")
_CR_LINE_ENDING = re.compile(r"\r\n?")
_SOURCE_LINE_ENDING = re.compile(r"[\n\u2028\u2029]")
_BRACE_DEPTH = {"{": 1, "}": -1}


def _block_lines(source: str, previous: int, opening: int, closing: int) -> Iterator[str]:
    first, *rest = _SOURCE_LINE_ENDING.split(source[opening + 2 : closing])
    prefix = _SOURCE_LINE_ENDING.split(source[previous:opening])
    if (previous == 0 or len(prefix) > 1) and not prefix[-1].strip():
        yield first.lstrip("*")
    yield from (line.lstrip().lstrip("*") for line in rest)


def _division_opens_comment(source: str, token: re.Match[str]) -> bool:
    if (
        token.group("line_start") is None
        or source[token.end() : token.end() + 1] != "*"
        or source.find("*/", token.end() + 1) < 0
    ):
        return False
    prior = token.start()
    while prior and source[prior - 1].isspace():
        prior -= 1
    leading = source[prior - 1 : prior]
    return leading.isalnum() or bool(leading and leading in "_$)]'\"`")


def _next_code_token(source: str, cursor: int) -> re.Match[str] | None:
    while token := _CODE_TOKEN.search(source, cursor):
        if not _division_opens_comment(source, token):
            return token
        # A division slash can make the opening slash of a block comment look like a regexp terminator.
        cursor = token.start("regexp") + 1
    return None


def _comment_lines(source: str) -> Iterator[str]:
    source = _CR_LINE_ENDING.sub("\n", source)
    cursor = 0
    interpolation_depths: list[int] = []
    while token := _next_code_token(source, cursor):
        previous, cursor = cursor, token.end()
        text = token.group()
        if token.group("line"):
            yield source[token.end("line") : cursor]
        elif token.group("block"):
            end = source.find("*/", cursor)
            if end < 0:
                return
            yield from _block_lines(source, previous, token.start(), end)
            cursor = end + 2
        elif text == "`" or (text == "}" and interpolation_depths and interpolation_depths[-1] == 1):
            if text == "}":
                interpolation_depths.pop()
            boundary = _TEMPLATE_BOUNDARY.match(source, cursor)
            if boundary is None:
                return
            cursor = boundary.end()
            if boundary.group(1) == "${":
                interpolation_depths.append(1)
        elif interpolation_depths and text in _BRACE_DEPTH:
            interpolation_depths[-1] += _BRACE_DEPTH[text]


class SpecModesError(ValueError):
    """The suite's ``modes`` table is not one a spec's modes can be read by."""


def _marker(table: Mapping[str, object]) -> str:
    marker = table.get("marker")
    if not isinstance(marker, str) or not marker or len(marker.split()) != 1 or marker != marker.strip():
        msg = "the e2e suite's modes table needs a 'marker': the one word that opens a declaration"
        raise SpecModesError(msg)
    return marker


def _served(table: Mapping[str, object], lane: frozenset[str]) -> frozenset[str]:
    served = table.get("served")
    names = frozenset(served) if isinstance(served, list) and all(isinstance(name, str) for name in served) else None
    if not names or not names <= lane:
        msg = f"the e2e suite's modes 'served' must list some of the lane's modes: {', '.join(sorted(lane))}"
        raise SpecModesError(msg)
    return names


def _is_mode_name(word: str) -> bool:
    return word.isascii() and word.isidentifier() and word.islower()


@dataclass(frozen=True, slots=True)
class SpecModes:
    marker: str
    served: frozenset[str]

    @classmethod
    def from_table(cls, table: object, *, lane: frozenset[str] = SPEC_TARGETS) -> "SpecModes":
        if not isinstance(table, Mapping):
            msg = "the e2e suite's modes must be a table with a 'marker' and the 'served' modes"
            raise SpecModesError(msg)
        return cls(_marker(table), _served(table, lane))

    @classmethod
    def declared(cls) -> "SpecModes | None":
        """The rule the one suite declaring modes gives, ``None`` when no suite declares one."""
        declaring = [repo for repo in load_e2e_repos() if repo.modes]
        if not declaring:
            return None
        if len(declaring) > 1:
            msg = f"the e2e suites {', '.join(repo.name for repo in declaring)} each declare modes; one may"
            raise SpecModesError(msg)
        return cls.from_table(declaring[0].modes, lane=counting_targets())

    def _declared_on(self, line: str) -> frozenset[str] | None:
        text = line.strip()
        rest = text.removeprefix(self.marker)
        if rest == text or not rest[:1].isspace():
            return None
        names = rest.replace(",", " ").split()
        return frozenset(names) if names and all(_is_mode_name(name) for name in names) else None

    def declarations(self, source: str) -> tuple[frozenset[str], ...]:
        return tuple(modes for line in _comment_lines(source) if (modes := self._declared_on(line)) is not None)

    def lane_runs(self, source: str, *, targets: frozenset[str] | None = None) -> bool:
        """Whether the lane runs a spec of *source*: each of its declarations names a served mode, or it has none."""
        return self.excluded_targets(source, targets=targets) is None

    def excluded_targets(self, source: str, *, targets: frozenset[str] | None = None) -> frozenset[str] | None:
        """The candidate targets when a declaration excludes them. None means every declaration matches."""
        served = self.served if targets is None else self.served & targets
        return served if any(not (modes & served) for modes in self.declarations(source)) else None
