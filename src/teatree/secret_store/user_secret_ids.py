"""How a person's own secret is named in Secret Manager: one id per (kind, handle, label), naming nobody else's."""

import re

PREFIX = "factory-"
USER_PREFIX = f"{PREFIX}user-"
USER_KINDS = ("gitlab", "github", "claude", "anthropic", "slack", "notion", "microsoft")
#: A person's GitLab approval consent: written by their consent and its refreshes, never pasted on the secrets page.
CONSENT_KIND = "gitlab-consent"
STORED_KINDS = (*USER_KINDS, CONSENT_KIND)
LABELLED_KINDS = frozenset({"claude", "anthropic"})
#: A normalized handle never holds it (runs of hyphens collapse to one), so it ends the handle in every id.
LABEL_SEPARATOR = "--"
#: A kind named by another kind's prefix and a fixed suffix after the separator; the consent rides the GitLab prefix.
_SUFFIXED_KINDS = {CONSENT_KIND: ("gitlab", "consent")}
_HANDLE = re.compile(r"[a-z0-9](?:[a-z0-9_-]*[a-z0-9_])?")
_LABEL = re.compile(r"[a-z0-9][a-z0-9_]*")
_HANDLE_MAX = 200
#: The longest key a Kubernetes Secret takes.
_ID_MAX = 253


class UserSecretIdError(ValueError):
    pass


def _normal_handle(kind: str, handle: str) -> str:
    if kind not in STORED_KINDS:
        msg = f"{kind!r} is not a kind of user secret: the kinds are {', '.join(STORED_KINDS)}"
        raise UserSecretIdError(msg)
    normal = re.sub(r"-+", "-", handle.strip().removeprefix("@").lower().replace(".", "-"))
    if len(normal) > _HANDLE_MAX or not _HANDLE.fullmatch(normal):
        msg = f"{handle!r} is not a GitLab handle a user secret can be named by"
        raise UserSecretIdError(msg)
    return normal


def normalized_handle(handle: str) -> str:
    """The handle as every id spells it; two operators whose handles read the same here would share their ids."""
    return _normal_handle(USER_KINDS[0], handle)


def _built_id(kind: str, handle: str, label: str | None) -> str:
    normal = _normal_handle(kind, handle)
    if kind not in LABELLED_KINDS:
        if label:
            msg = f"a {kind} secret is one per person and takes no label"
            raise UserSecretIdError(msg)
        root, suffix = _SUFFIXED_KINDS.get(kind, (kind, ""))
        return f"{USER_PREFIX}{root}-{normal}" + (f"{LABEL_SEPARATOR}{suffix}" if suffix else "")
    secret_id = f"{USER_PREFIX}{kind}-{normal}{LABEL_SEPARATOR}{label or ''}"
    if not _LABEL.fullmatch(label or "") or len(secret_id) > _ID_MAX:
        msg = f"{label!r} is not a {kind} account label: lowercase letters, digits and underscores, no hyphen"
        raise UserSecretIdError(msg)
    return secret_id


def user_pattern(kind: str) -> str:
    root, suffix = _SUFFIXED_KINDS.get(kind, (kind, ""))
    tail = f"{LABEL_SEPARATOR}<label>" if kind in LABELLED_KINDS else f"{LABEL_SEPARATOR}{suffix}" if suffix else ""
    return f"{USER_PREFIX}{root}-<handle>{tail}"


def user_secret_owners(secret_id: str) -> list[tuple[str, str, str | None]]:
    """Every (kind, handle, label) whose id *secret_id* is; a well-formed id has exactly one."""
    owners: list[tuple[str, str, str | None]] = []
    for kind in STORED_KINDS:
        fixed = user_pattern(kind).replace("<handle>", "\0").replace("<label>", "\0").split("\0")
        found = re.fullmatch("(.+?)".join(re.escape(part) for part in fixed), secret_id)
        if found is None:
            continue
        handle, label = found.group(1), (found.group(2) if kind in LABELLED_KINDS else None)
        try:
            if _built_id(kind, handle, label) == secret_id:
                owners.append((kind, handle, label))
        except UserSecretIdError:
            continue
    return owners


def user_secret_id(kind: str, handle: str, label: str | None = None) -> str:
    """The Secret Manager id of *handle*'s own secret of *kind*; refused unless that id names nobody else's secret."""
    secret_id = _built_id(kind, handle, label)
    if len(user_secret_owners(secret_id)) != 1:
        msg = f"{secret_id} would name more than one person's secret"
        raise UserSecretIdError(msg)
    return secret_id


USER_PATTERNS = frozenset(user_pattern(kind) for kind in STORED_KINDS)


def is_user_pattern_instance(pattern: str, name: str) -> bool:
    """Whether the id *name* is one person's secret of the kind *pattern* names, read from the id's one owner."""
    kind = next((kind for kind in STORED_KINDS if user_pattern(kind) == pattern), None)
    return kind is not None and any(owner[0] == kind for owner in user_secret_owners(name))
