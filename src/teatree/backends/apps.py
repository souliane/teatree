import importlib
from functools import partial

from django.apps import AppConfig

from teatree.core.publishing.forge_head import ForgeHead, ForgeHeadUnreadableError
from teatree.url_classify import Forge, forge_of
from teatree.visibility import register_audience_reader

#: The one reader per forge of a merge or pull request's head; a URL of any other forge is unreadable.
_FORGE_HEAD_READERS = {
    Forge.GITLAB: "teatree.backends.gitlab.approval_at_head",
    Forge.GITHUB: "teatree.backends.github.forge_head_reader",
}


def _forge_head_for_url(url: str, *, fresh: bool = False, base_url: str = "") -> ForgeHead:
    forge = forge_of(url)
    if (reader := _FORGE_HEAD_READERS.get(forge)) is None:
        msg = f"{url} is no merge or pull request of a forge whose head is read"
        raise ForgeHeadUnreadableError(msg)
    read = importlib.import_module(reader).forge_head_for_url
    return read(url, fresh=fresh, base_url=base_url) if forge is Forge.GITLAB else read(url)


#: The one reader per forge of whether its person alone sees a project; a project on no known forge is GitLab's.
_AUDIENCE_READERS = {
    "github": "teatree.backends.github.project_audience",
    "gitlab": "teatree.backends.gitlab.project_audience",
}


def _seen_alone(project: str) -> bool:
    from teatree.core.forge_host_factory import ref_forge

    reader = _AUDIENCE_READERS.get(ref_forge(project), _AUDIENCE_READERS["gitlab"])
    return importlib.import_module(reader).seen_alone(project)


class BackendsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "teatree.backends"
    verbose_name = "TeaTree Backends"

    def ready(self) -> None:  # noqa: PLR6301 — Django AppConfig.ready() hook; on the class by Django contract, uses no self
        from teatree.backends.attachment_fetchers import install_attachment_fetchers
        from teatree.backends.backend_provider import install_backend_provider
        from teatree.backends.slack.reactions import SlackReactionPublisher
        from teatree.core.publishing.forge_head import register_forge_head_reader
        from teatree.core.reaction_dispatch import register_reaction_publisher

        register_reaction_publisher(SlackReactionPublisher())
        register_forge_head_reader(_forge_head_for_url, fresh_reader=partial(_forge_head_for_url, fresh=True))
        register_audience_reader(_seen_alone)
        install_backend_provider()
        install_attachment_fetchers()
