import re
from collections.abc import Iterator
from urllib.parse import urlsplit

# `x-` header names are bounded to 64 characters so the scan stays linear; a longer name is not required to redact.
# A name inside a word or a URL (`https://x-access-token:...@host`) is userinfo, which the URL rule below redacts.
_SECRET_HEADER_RE = re.compile(r"(?i)(?<!://)(authorization|private-token|x-[\w-]{0,64}(?:token|key))\s*:\s*\S.*")
# The lookbehinds anchor the start of a hyphen-joined name run; without them every hyphen restarts a quadratic rescan.
_SECRET_QUERY_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?<![a-z0-9][_-])((?:[a-z0-9]+[_-])*(?:token|secret|key|password))=[^&\s]+"
)
# Credential suffixes cover forwarded assignments without a fixed variable-name allowlist.
_SECRET_ENV_ASSIGN_RE = re.compile(r"(?:\A|(?<=[=\s]))([A-Z][A-Z0-9_]*(?:KEY|SECRET|PASSWORD|TOKEN))=(\S+)")
# A value after `Bearer` is a credential only from 8 token characters on, so "the bearer of this note" stays readable.
_SECRET_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[a-z0-9._~+/-]{8,}=*")
# A URL userinfo's password, or a lone userinfo only when token-like (12+ characters, or a digit, underscore or hyphen).
_SECRET_URL_USERINFO_RE = re.compile(
    r"(?<=://)(?:([^\s/@:?#]*:)[^\s/@?#]+|(?=[^\s/@:?#]*[\d_-]|[^\s/@:?#]{12})[^\s/@:?#]+)(?=@)"
)
# A quoted credential-named key (JSON, or a Python dict repr) and its quoted value; both quotes must match.
_SECRET_QUOTED_PAIR_RE = re.compile(
    r"""(?i)((["'])(?:[a-z0-9]+[_-])*(?:token|secret|key|password)\2\s*:\s*)\2(?:(?!\2)[^\\]|\\.)*\2"""
)
# An issued key that stands alone in text, recognisable by its issuer's prefix: the one definition every gate reads.
TOKEN_LITERAL = re.compile(
    r"\b(?:gh[posru]_\w{6,}|github_pat_\w{6,}|glpat-[\w.-]{6,}|xox[abprs]-[\w-]{6,}|sk-[\w-]{10,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{35})"
)
PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP |ENCRYPTED )?PRIVATE KEY-----")


def has_token_shape(text: str) -> bool:
    return TOKEN_LITERAL.search(text) is not None


def redact_secrets(arg: str) -> str:
    redacted = _SECRET_HEADER_RE.sub(lambda m: f"{m.group(1)}: <redacted>", arg)
    redacted = _SECRET_QUERY_RE.sub(lambda m: f"{m.group(1)}=<redacted>", redacted)
    redacted = _SECRET_QUOTED_PAIR_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>{m.group(2)}", redacted)
    redacted = _SECRET_BEARER_RE.sub(lambda m: f"{m.group(1)}<redacted>", redacted)
    redacted = _SECRET_URL_USERINFO_RE.sub(lambda m: f"{m.group(1) or ''}<redacted>", redacted)
    redacted = _SECRET_ENV_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=<redacted>", redacted)
    return TOKEN_LITERAL.sub("<redacted>", redacted)


REDACTED = "<redacted>"
_VALUE_WORD = r"(?:token|secret|password|api[_-]?key)"
# A value may start on the next line, unless that line is a credential name with its own value.
_CREDENTIAL_VALUE = re.compile(
    rf"""(?i)(?<![\w-])([\w-]*{_VALUE_WORD}\s*[:=](?:[ \t]*|\s*(?![\w-]*{_VALUE_WORD}[ \t]*[:=][ \t]*"""
    r"""(?:"[^"\n]+"|'[^'\n]+'|[^\s&"',;]))))(?:(["'])(?:(?!\2).)+\2|[^\s&"',;]+)"""
)
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,63}://)[^\s/@:]+:[^\s/@]+@")
# The name is read once to its last hyphen; its credential word follows that hyphen or spans it (api-key).
_QUOTED_CREDENTIAL = re.compile(
    r"""(?i)(?<![\w-])(?:[\w-]*-)?+(?:(?=\w*?(?:passw(?:or)?d|secret|token|api[_-]?key|private[_-]?key|access[_-]?key"""
    r"""|credential))|(?:(?<=api-)|(?<=private-)|(?<=access-))(?=key))\w*+\s*[:=]\s*(["'])((?:(?!\1).)*)\1"""
)


def scrub(text: str) -> str:
    text = _URL_USERINFO.sub(rf"\1{REDACTED}@", redact_secrets(text))
    text = TOKEN_LITERAL.sub(REDACTED, _CREDENTIAL_VALUE.sub(rf"\1{REDACTED}", text))
    return _QUOTED_CREDENTIAL.sub(lambda match: match.string[match.start() : match.start(1)] + REDACTED, text)


_REDACTED_SHAPES = (
    _SECRET_HEADER_RE,
    _SECRET_QUERY_RE,
    _SECRET_QUOTED_PAIR_RE,
    _SECRET_BEARER_RE,
    _SECRET_URL_USERINFO_RE,
    _SECRET_ENV_ASSIGN_RE,
    TOKEN_LITERAL,
)
_PLACEHOLDERS = ("xxx", "changeme", "example", "dummy", "test", "****", "<", "${")
_SECRET_LENGTH = 8


def looks_like_secret(value: str) -> bool:
    """A value long enough to be a credential that is not a placeholder, a type or a call."""
    candidate = value.strip().strip("\"'=:").strip()
    is_call = "(" in candidate and candidate.endswith(")")
    lowered = candidate.casefold()
    return len(candidate) >= _SECRET_LENGTH and not is_call and not any(word in lowered for word in _PLACEHOLDERS)


def _redacted_values(text: str) -> Iterator[str]:
    for shape in _REDACTED_SHAPES:
        for match in shape.finditer(text):
            kept = match.end(1) - match.start() if match.lastindex and match.group(1) is not None else 0
            yield match.group(0)[kept:]


def carries_secret(text: str) -> bool:
    """Whether *text* holds a credential's value; a credential's name, a type annotation or a call holds none.

    A secret-looking value in a shape :func:`redact_secrets` redacts, a credential word assigned a secret-looking
    quoted literal, or a private key.
    """
    return (
        any(looks_like_secret(value) for value in _redacted_values(text))
        or any(looks_like_secret(match.group(2)) for match in _QUOTED_CREDENTIAL.finditer(text))
        or PRIVATE_KEY_BLOCK.search(text) is not None
    )


# `-p` is a password only when its value looks like one; a named password, token, secret or key flag always is.
_CREDENTIAL_ARGUMENT = re.compile(
    r"""(?i)(?<!\S)(-p|--?[\w-]*(?:passw(?:or)?d|token|secret|api[_-]?key))\s+["']?([^\s"']+)"""
)


def shows_credential(text: str) -> bool:
    """Any sign of a credential in *text*, a separate argument's value included: for text sent out unreviewed."""
    arguments = (
        looks_like_secret(value) if flag == "-p" else not value.startswith("$")
        for flag, value in _CREDENTIAL_ARGUMENT.findall(text)
    )
    return carries_secret(text) or has_token_shape(text) or any(arguments)


_SCP_ADDRESS = re.compile(r"(?:[^@/\s]+@)?(?P<host>[\w.-]+):(?P<path>[^@?#\s]*)")


def shown_address(url: str) -> str:
    """*url* rebuilt from its scheme, host, port and path alone, for text; anything else shows as redacted."""
    text = url.strip()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return REDACTED
    if parts.scheme or "://" in text:
        if not parts.hostname or "@" in parts.path:
            return REDACTED
        user = f"{REDACTED}@" if "@" in parts.netloc else ""
        return f"{parts.scheme}://{user}{parts.hostname}{f':{port}' if port else ''}{parts.path}"
    if found := _SCP_ADDRESS.fullmatch(text.partition("?")[0].partition("#")[0]):
        user = f"{REDACTED}@" if "@" in text else ""
        return f"{user}{found['host']}:{found['path']}"
    return REDACTED if text else ""
