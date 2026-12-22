"""Generic privacy detectors shared by the push scanner and forge write gates."""

import re
from typing import NamedTuple

from teatree.utils.command_redaction import TOKEN_LITERAL


class GenericFinding(NamedTuple):
    category: str
    match: str
    position: int


#: The inline marker that lets its own line out of the personal and host detectors and the comment detectors.
PRIVACY_MARKER = "privacy-scan:allow"
GENERIC_CATEGORIES = frozenset({"email", "home_path", "private_ip", "api_key", "internal_hostname"})
# What a proven-private destination is not scanned for; a credential is scanned on every destination.
PUBLIC_ONLY_CATEGORIES = frozenset({"email", "home_path", "private_ip", "internal_hostname"})


# Require a plausible local part: it may contain ``.+-`` internally but
# must *end* in an email-local char (alphanumeric/underscore) immediately
# before ``@``. This drops the decorator/attribute class of false
# positives — ``+@pytest.fixture`` (diff ``+`` as a fake local part),
# ``@app.route``, ``@module.attr`` — where the char before ``@`` is a diff
# marker, whitespace, or absent, while still matching genuine addresses
# whose local part ends in a real char (including a one-char local part).
_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9_]([a-zA-Z0-9_.+-]*[a-zA-Z0-9_])?@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,}",
    re.ASCII,
)
_HOME_PATH_RE = re.compile(r"(?:/Users/|/home/)[a-zA-Z0-9_.-]+")
PHONE_RE = re.compile(
    r"\+\d{1,3}[\d ()/-]{6,}\d|(?<![\d.:-])0\d{1,4}[ /-]\d{3,}(?:[ /-]\d+)*|(?<![\d.:-])0\d{9,12}(?!\d)"
)
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
_IBAN_LENGTHS = range(15, 35)
_SERVICE_ACCOUNT_SUFFIX = ".gserviceaccount.com"
# Every branch must yield a FOUR-octet address. The ``10`` branch carries its own
# second octet because ``10`` alone left it three-wide, so a three-component string
# like a doc section reference or a three-part version string matched as a private
# IP — and a real four-octet address matched only its first three octets. The two
# guards bound the quad against a LONGER dotted run on either side: a preceding dot
# would let a five-part build train donate an inner quad, and a following ``.<digit>``
# the same from the right. A trailing sentence period is not one of them.
# ``100.64.0.0/10`` is the shared address space a tailnet gives its machines.
_IP_RE = re.compile(
    r"\b(?<![\d.])(?:10\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])|172\.(?:1[6-9]|2\d|3[01])|192\.168)"
    r"\.\d{1,3}\.\d{1,3}\b(?!\.\d)"
)
_HOSTNAME_RE = re.compile(
    r"\b[a-z0-9-]+\.internal\.[a-z]+\b|\b[a-z0-9-]+\.corp\.[a-z]+\b|\b[a-z0-9-]+\.[a-z0-9-]+\.ts\.net\b"
)
_RESERVED_DOMAIN_RE = re.compile(
    r"(?:^|\.)(?:example\.(?:com|org|net|ts\.net)|example|invalid|test|localhost)$", re.IGNORECASE
)

# An SSH git remote — ``git@<host>:<org>/<repo>(.git)`` — is transport
# syntax, never an email/PII. ``_EMAIL_RE`` matches the ``git@<host>``
# prefix, so any test or code carrying a normal SSH remote URL would
# otherwise trip the public-repo privacy gate (a recurring false
# positive). The SSH user is always literally ``git`` and the host is
# followed by ``:<path>`` — a real email never has a ``:path`` after the
# domain — so this is a tight, non-weakening exclusion.
_SSH_GIT_REMOTE_RE = re.compile(r"\bgit@[a-zA-Z0-9.-]+:[A-Za-z0-9._/~-]+")
_CI_RUNNER_WORKSPACES = ("/home/runner/work/", "/Users/runner/work/")  # privacy-scan:allow CI path


def _is_reserved_domain(address_or_host: str) -> bool:
    return _RESERVED_DOMAIN_RE.search(address_or_host.rpartition("@")[2]) is not None


def _is_ssh_git_remote(line: str, match: re.Match[str]) -> bool:
    """True when an email match is actually the ``git@host`` of an SSH remote."""
    return any(rm.start() <= match.start() and match.end() <= rm.end() for rm in _SSH_GIT_REMOTE_RE.finditer(line))


def _email_matches(line: str) -> list[re.Match[str]]:
    return [
        match
        for match in _EMAIL_RE.finditer(line)
        if not _is_reserved_domain(match.group()) and not _is_ssh_git_remote(line, match)
    ]


def _is_valid_iban(candidate: str) -> bool:
    compact = candidate.replace(" ", "")
    if len(compact) not in _IBAN_LENGTHS:
        return False
    return int("".join(str(int(char, 36)) for char in compact[4:] + compact[:4])) % 97 == 1


def personal_data_findings(text: str) -> list[GenericFinding]:
    """Personal data a local viewer must mask: e-mail addresses, phone numbers and IBANs with a valid checksum."""
    findings: list[GenericFinding] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        findings.extend(
            GenericFinding("email", match.group(), offset + match.start())
            for match in _email_matches(line)
            if not match.group().casefold().endswith(_SERVICE_ACCOUNT_SUFFIX)
        )
        findings.extend(
            GenericFinding("phone", match.group(), offset + match.start()) for match in PHONE_RE.finditer(line)
        )
        findings.extend(
            GenericFinding("iban", match.group(), offset + match.start())
            for match in _IBAN_RE.finditer(line)
            if _is_valid_iban(match.group())
        )
        offset += len(line)
    return findings


def generic_findings(
    text: str, *, forge_write: bool = False, private_destination: bool = False
) -> list[GenericFinding]:
    findings: list[GenericFinding] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        public = not private_destination
        if public:
            findings.extend(
                GenericFinding("email", match.group(), offset + match.start()) for match in _email_matches(line)
            )
            findings.extend(
                GenericFinding("home_path", match.group(), offset + match.start())
                for match in _HOME_PATH_RE.finditer(line)
                if not (forge_write and line[match.start() :].startswith(_CI_RUNNER_WORKSPACES))
            )
            findings.extend(
                GenericFinding("private_ip", match.group(), offset + match.start()) for match in _IP_RE.finditer(line)
            )
        findings.extend(
            GenericFinding("api_key", match.group()[:20] + "...", offset + match.start())
            for match in TOKEN_LITERAL.finditer(line)
        )
        if public:
            findings.extend(
                GenericFinding("internal_hostname", match.group(), offset + match.start())
                for match in _HOSTNAME_RE.finditer(line)
                if not _is_reserved_domain(match.group())
            )
        offset += len(line)
    return findings
