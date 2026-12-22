from teatree.config import get_effective_settings
from teatree.core.backend_protocols import CodeHostBackend
from teatree.seam_default.credentials import FACTORY_OVERLAY


def self_review_author(host: CodeHostBackend) -> str:
    """The owner's login: the box reads GitLab as the factory bot, whose merge requests `own_mr_merge` reviews."""
    aliases = get_effective_settings(FACTORY_OVERLAY).user_identity_aliases
    return aliases[0].strip() if aliases else host.current_user().strip()
