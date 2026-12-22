import re

from teatree.utils.command_redaction import PRIVATE_KEY_BLOCK, REDACTED, has_token_shape, scrub

SECRET_MIN_CHARS = 16
_AUTH_SCHEME = re.compile(r"(?i)(?:bearer|basic|token)\s+")
_URL_USER = re.compile(r"[^\s/@:]+:")
_HOST = re.compile(r"[\w.-]+(?::\d+)?")
_IN_USERINFO = re.compile(r"://(?:[^\s/@:]*:)?$")
_SHELL_WORD_PART = re.compile(r"""[^\s"';&|<>()]+|"[^"]*"|'[^']*'""")
_VARIABLES_ONLY = re.compile(r"(?:\$(?:\{\w+\}|\w+))*")
_PROSE_WORD = re.compile(rf"[A-Za-z]{{1,{SECRET_MIN_CHARS - 1}}}")
_PROSE_PUNCTUATION = ".,;:!?)"


def carries_token_literal(text: str) -> bool:
    """An issued token written out in *text*: the one credential shape that is certain on its own."""
    return has_token_shape(text)


def credential_kind(text: str) -> str:
    """The kind of credential *text* carries, in the words a refusal uses, or ``""``; never the value itself."""
    if PRIVATE_KEY_BLOCK.search(text):
        return "a private key block"
    if carries_token_literal(text):
        return "an issued token"
    if carries_credential(text):
        return "a password or credential value"
    return ""


def carries_credential(text: str) -> bool:
    """Whatever ``scrub`` would hide, except a value made only of ``$VAR`` references or prose after a key."""
    if scrub(text) == text:
        return False
    segments = _redacted_segments(text)
    return segments is None or any(_literal_secret(text[at:], text[:at]) for at, _ in segments)


def _open_quote(text: str) -> str:
    quote = ""
    for char in text:
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
    return quote


def _value_parts(body: str, opened: str) -> tuple[list[tuple[str, str]], str]:
    """The whole shell word the value starts, as (text, quote) parts, and the command text after it."""
    parts: list[tuple[str, str]] = []
    at = 0
    if opened:
        closing = body.find(opened)
        at = len(body) if closing < 0 else closing + 1
        parts.append((body[: at - 1] if closing >= 0 else body, opened))
    while (part := _SHELL_WORD_PART.match(body, at)) is not None:
        quoted = part[0][0] in "\"'"
        parts.append((part[0][1:-1], part[0][0]) if quoted else (part[0], ""))
        at = part.end()
    return parts, body[at:]


def _literal_secret(body: str, before: str) -> bool:
    """A value is no secret only when every part is ``$VAR`` references; text after the value is checked again."""
    opened = _open_quote(before)
    scheme = _AUTH_SCHEME.match(body)
    body = body[scheme.end() :] if scheme else body
    userinfo = _IN_USERINFO.search(before) is not None
    parts, rest = _userinfo_parts(body, opened) if userinfo else _value_parts(body, opened)
    literal = "".join(text for text, quote in parts if quote == "'" or not _VARIABLES_ONLY.fullmatch(text))
    literal = literal.replace(REDACTED, "")
    words = literal.split()
    if literal and (scheme or userinfo or not words or not _PROSE_WORD.fullmatch(_first_word(words[0], rest))):
        return True
    return carries_credential(rest)


def _first_word(word: str, rest: str) -> str:
    """*word* without its trailing punctuation only when more prose follows it, as in a sentence."""
    following = rest.split()
    if following and _PROSE_WORD.fullmatch(following[0].rstrip(_PROSE_PUNCTUATION)):
        return word.rstrip(_PROSE_PUNCTUATION)
    return word


def _userinfo_parts(body: str, opened: str) -> tuple[list[tuple[str, str]], str]:
    """A URL password ends at the last ``@`` of the authority, before a real host; otherwise the value runs on."""
    body = body[user.end() :] if (user := _URL_USER.match(body)) else body
    authority = re.match(rf"[^\s/{re.escape(opened)}]*", body)[0]
    password, at, host = authority.rpartition("@")
    if not at or _HOST.fullmatch(host) is None:
        return _value_parts(body, opened)
    parts, rest = _value_parts(password, opened)
    return parts, f"{rest}{body[len(password) :]}"


def _redacted_segments(text: str) -> list[tuple[int, str]] | None:
    """Where ``scrub`` replaced text and what it replaced, or ``None`` when the spans cannot be lined up exactly."""
    first, *pieces = scrub(text).split(REDACTED)
    if not text.startswith(first):
        return None
    segments: list[tuple[int, str]] = []
    start = len(first)
    for index, piece in enumerate(pieces):
        last = index == len(pieces) - 1
        end = len(text) - len(piece) if last else (text.find(piece, start + 1) if piece else -1)
        if end <= start or (last and not text.endswith(piece)):
            return None
        segments.append((start, text[start:end]))
        start = end + len(piece)
    return segments
