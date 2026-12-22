"""The one wording screen a text crosses before it shows where others read it.

A review is screened wherever it goes, a chat post wherever colleagues read it, and any other text on a repository
unless it is declared off the product workflow (the owner's own). A hit keeps the text off the surface: sensitive
wording, wording that names the machinery behind the text, and an attribution footer, alike on every instance; a
merge request's own title and description are read for the machinery alone, their template asking for a security
section. A
colleague review whose findings name the machinery is returned to the review run to say them in plain review language
(:func:`machinery_refusal`), so every finding is posted.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from teatree.config.repos_row import DeclaredRow
from teatree.core.colleague_actions import MERGE_REQUEST_TEXT_ACTIONS, REVIEW_TEXT_ACTIONS
from teatree.core.modelkit.gate_registry import MATCHING_CLONE, get_resolver
from teatree.core.modelkit.question_card import LABELLED_LINK
from teatree.hooks.ai_signature_scan import scan_text, summary
from teatree.utils import git_run
from teatree.utils.command_redaction import carries_secret
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.visibility import without_named_markers

# Biased to flag: a finding left out costs one line in the note, and it stays readable inside the factory.
# Keywords first, then the generic shapes a finding takes without one: a missing permission, authorization
# or authentication check, a signature not verified, one user reaching another's data, tenants not kept apart.
_CREDENTIAL = r"(?:passw\w*|secrets?|tokens?|(?:api|private|access|signing)[ _-]?keys?|credentials?)"
_SENSITIVE_WORDING_RE = re.compile(
    r"secur|vulnerab|exploit|"
    rf"hard[ _-]?coded\s+(?:\w+\s+)?{_CREDENTIAL}|plain[ _-]?text\s+{_CREDENTIAL}|"
    rf"{_CREDENTIAL}\s+(?:(?:is|are|was|were)\s+)?(?:logged|committed|printed)\b|"
    r"injection|\b(?:xss|csrf|ssrf|rce|cve|idor)\b|leak|expos|bypass|privilege|authori[sz]|authent|\bauth[nz]?\b|"
    r"permission|access[ _-]?control|signature|sensitive|personal data|\bpii\b|"
    r"\b(?:any|every)\s+(?:logged[ _-]?in|authenticated|signed[ _-]?in)\s+user|"
    r"\b(?:another|other)\s+(?:users?|tenants?|customers?|accounts?|clients?)(?:'s?)?\b|"
    r"\btenant[ _-]?(?:isolation|boundar|scop|separation)|\bcross[ _-]?tenant|\bacross\s+tenants\b",
    re.IGNORECASE,
)
_MACHINERY_WORDING_RE = re.compile(
    r"\b(?:claude|anthropic|teatree|chatgpt|copilot|llm|ai|the factory|factory bot|automated review|"
    r"(?:ai|review|code[- ]review|factory)\s+(?:bot|tool|app|assistant))\b",
    re.IGNORECASE,
)

#: Tool and job names a review may quote alone as code: in a fenced block, or as an inline span that is its paragraph.
_SENSITIVE_CODE_NAMES = frozenset({"gitleaks", "security-scan"})
_CODE_TOKEN_RE = re.compile(r"[\w-]+(?::[\w-]+)?")
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\n")
#: The one reader of rendered code, narrower than CommonMark: what it cannot place is prose.
_MARKDOWN_RE = re.compile(
    r"(?P<fence>^ {0,3}(?P<ticks>`{3,})[^`\n]*\n.*?^ {0,3}(?P=ticks)`*[ \t]*$"
    r"|^ {0,3}(?P<tildes>~{3,})[^\n]*\n.*?^ {0,3}(?P=tildes)~*[ \t]*$)"
    r"|^ {0,3}(?:`{3,}|~{3,})[^\n]*$"
    r"|^(?: {4}|\t)[^\n]*$"
    r"|<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^<>\s]*>"
    r"|</?[A-Za-z][A-Za-z0-9-]*(?:\s+[A-Za-z_:][\w.:-]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)*\s*/?>"
    r"|(?<![`\\])(?P<span>(?P<run>`+)(?!`)[^\n]+?(?<!`)(?P=run)(?!`))",
    re.MULTILINE | re.DOTALL,
)

#: A machinery name joined into a word that is still the machinery's name, not a code identifier.
_MACHINERY_COMPOUND_RE = re.compile(r"(?:claude-(?:code)|ai-generated)\b", re.IGNORECASE)
_PATH_RE = re.compile(r"(?<![\w./-])\.?[\w-]+(?:[./][\w-]+)+")
_NAME_JOINERS = frozenset("-./")
_CREDENTIAL_VALUE = "it carries a credential value"
_NAME_PARTS_RE = re.compile(r"[-_.]")


@dataclass(frozen=True, slots=True)
class _RenderedCode:
    """One fenced block or inline code span of a text."""

    found: re.Match[str]

    @classmethod
    def each(cls, text: str, replace: Callable[["_RenderedCode"], str]) -> str:
        """*text* with LF line ends and each fenced block and inline code span put through *replace*."""
        return _MARKDOWN_RE.sub(
            lambda part: part.group(0) if part["fence"] is None and part["span"] is None else replace(cls(part)),
            text.replace("\r\n", "\n").replace("\r", "\n"),
        )

    @property
    def text(self) -> str:
        return self.found.group(0)

    @property
    def stands_alone(self) -> bool:
        """A fenced block, or an inline span that is its whole paragraph."""
        if self.found["span"] is None:
            return True
        before = _BLANK_LINE_RE.split(self.found.string[: self.found.start()])[-1]
        after = _BLANK_LINE_RE.split(self.found.string[self.found.end() :])[0]
        return not before.strip() and not after.strip()

    def without_sensitive_names(self) -> str:
        """The code with the listed tool and job names blanked where it stands alone, else as it is."""
        if not self.stands_alone:
            return self.text
        return _CODE_TOKEN_RE.sub(
            lambda token: " " if token[0].isascii() and token[0].lower() in _SENSITIVE_CODE_NAMES else token[0],
            self.text,
        )


def secret_refusal(*texts: str) -> str:
    """Why one of *texts* is shown and sent nowhere, whoever reads it: it holds a credential's value; else ``""``."""
    return _CREDENTIAL_VALUE if any(map(carries_secret, texts)) else ""


def wording_refusal(text: str, *, repo: str = "", sent: str = "", project_name: str = "") -> str:
    """Why *text* stays off a repo surface, else ``""``; a credential's value is refused, its name in code is not."""
    if carries_secret(text) or carries_secret(sent):
        return _CREDENTIAL_VALUE
    if hit := _SENSITIVE_WORDING_RE.search(_RenderedCode.each(text, _RenderedCode.without_sensitive_names)):
        return f"it carries sensitive wording ({hit.group(0)!r})"
    return machinery_refusal(text, repo=repo, project_name=project_name)


def machinery_refusal(text: str, *, repo: str = "", project_name: str = "") -> str:
    """Why *text* would show the machinery behind a review (its name or an attribution footer), else ``""``.

    A name joined into a larger one inside a code span, or inside a path the default branch of the reviewed *repo*
    holds, names code; one standing alone in a code span, or joined into a word that still names the machinery
    (:data:`_MACHINERY_COMPOUND_RE`), is still the machinery's name. A part of *project_name*, the project the text is
    about, is an ordinary word.
    """
    named = _MACHINERY_WORDING_RE.finditer(_prose(text, repo))
    ordinary = {project_name.casefold(), *_NAME_PARTS_RE.split(project_name.casefold())}
    if hit := next((name for name in named if name.group(0).casefold() not in ordinary), None):
        return f"it names the machinery behind it ({hit.group(0)!r})"
    if found := scan_text(text):
        return f"it carries an attribution footer ({summary(found)})"
    return ""


def machinery_marked(text: str) -> str:
    """*text* with the first name of the machinery it carries anywhere marked ``[[like this]]``, or ``""``."""
    marked, found = _MACHINERY_WORDING_RE.subn(lambda hit: f"[[{hit.group(0)}]]", text, count=1)
    return marked if found else ""


def chat_text_refusal(text: str, *, about: str = "", sent: str = "") -> str:
    """Why *text* is refused in a chat: colleagues read every one but the owner's own conversation with the bot.

    A link is read by the words it shows, never by the address behind them, and a text about a project may name it: on
    teatree's own repository "teatree" is what the text is about.
    """
    project = DeclaredRow.readers_of(about).project
    shown = LABELLED_LINK.sub(r"\1", text)
    worded = wording_refusal(shown, repo=project, sent=sent, project_name=project.rpartition("/")[2])
    return secret_refusal(text) or worded


def outbound_text_refusal(action: str, text: str, *, repo: str = "", forge: str = "") -> str:
    """Why sending *text* under *action* about *repo* (a project path or address) is refused for its wording."""
    readers = DeclaredRow.readers_of(repo, forge)
    if not (action in REVIEW_TEXT_ACTIONS or readers.colleagues):
        return ""
    refusal = machinery_refusal if action in MERGE_REQUEST_TEXT_ACTIONS else wording_refusal
    return refusal(text, repo=readers.project)


def _prose(text: str, repo: str) -> str:
    def code_or_prose(path: re.Match[str]) -> str:
        named = _MACHINERY_WORDING_RE.search(path.group(0))
        return " " if named and _held_by(repo, path.group(0)) else path.group(0)

    return _PATH_RE.sub(code_or_prose, _RenderedCode.each(without_named_markers(text), _names_standing_alone))


def _names_standing_alone(span: _RenderedCode) -> str:
    code = span.text
    alone = (
        hit.group(0)
        for hit in _MACHINERY_WORDING_RE.finditer(code)
        if not _joined(code, hit) or _MACHINERY_COMPOUND_RE.match(code, hit.start())
    )
    return f" {' '.join(alone)} "


def _joined(code: str, hit: re.Match[str]) -> bool:
    before = code[hit.start() - 1] if hit.start() else ""
    after = code[hit.end()] if hit.end() < len(code) else ""
    return before in _NAME_JOINERS or after in _NAME_JOINERS


def _held_by(repo: str, path: str) -> bool:
    """Whether the default branch of *repo*'s local clone holds *path*; an unreadable or unknown clone holds nothing."""
    try:
        clone = get_resolver(MATCHING_CLONE)(repo) if repo else None
    except KeyError:
        return False
    if not isinstance(clone, Path):
        return False
    if not (branch := default_branch_or_empty(str(clone))):
        return False
    found = git_run.run_with_status(repo=str(clone), args=["cat-file", "-e", f"origin/{branch}:{path}"], timeout=5)
    return found.returncode == 0
