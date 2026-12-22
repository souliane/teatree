from dataclasses import dataclass, field

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_push import ObservedRemoteRef
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import ForgeCredential
from teatree.core.management.commands._ensure_pr_self_review import branch_tip
from teatree.core.models import Ticket
from teatree.core.push.remote_urls import RemoteUrls
from teatree.utils import git
from teatree.utils.env import scoped_environ
from teatree.utils.forge import PUSH_TOKEN_ENV
from teatree.utils.git_containment.mirror import MirrorRefusalError
from teatree.utils.git_forge import ForgeAddress, ForgeGit
from teatree.utils.git_run import git_env_non_interactive
from teatree.utils.url_slug import pr_ref_from_url


@dataclass(frozen=True, slots=True)
class PrPublication:
    repo_path: str
    branch: str
    address: ForgeAddress
    sha: str
    ticket: Ticket
    host: CodeHostBackend
    credential: ForgeCredential = field(repr=False)

    @property
    def slug(self) -> str:
        return self.address.project

    def checkout_refusal(self) -> str:
        urls = RemoteUrls.read(repo=self.repo_path, remote="origin")
        try:
            fetch = ForgeAddress.from_url(urls.fetch)
        except MirrorRefusalError:
            return "The review checkout's destination could not be read."
        if urls.push != self.address.url or fetch.name.casefold() != self.address.name.casefold():
            return "The review checkout's destination changed during publication."
        if (
            git.current_branch(repo=self.repo_path) != self.branch
            or branch_tip(self.repo_path, self.branch) != self.sha
        ):
            return "The local review branch moved from its expected commit."
        return ""

    def ref_refusal(self) -> str:
        if refusal := self.checkout_refusal():
            return refusal
        with scoped_environ(self.credential.git_env("github"), remove=PUSH_TOKEN_ENV.values()):
            observed = ObservedRemoteRef.observe(
                ForgeGit(self.repo_path, push_to=self.address),
                branch=BranchRef(name=self.branch),
                env=git_env_non_interactive(),
            )
        if not observed.reachable:
            return "The review branch could not be read from its approved repository."
        if observed.sha != self.sha:
            return "The approved repository does not hold the expected review commit."
        return ""

    def verifies_pr(self, url: str) -> bool:
        ref = pr_ref_from_url(url)
        return bool(
            ref is not None
            and url.startswith(f"https://{self.address.name.partition('/')[0]}/")
            and ref.slug.casefold() == self.slug.casefold()
            and self.host.fetch_live_head_sha(slug=self.slug, pr_id=ref.pr_id) == self.sha
        )
