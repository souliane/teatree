"""What the commits a push adds may be: none with a banned trailer, none a person wrote, none a bot's namespace refuses.

Every check reads the commits the remote does not hold, listed from the remote at the URL the push goes to, so a push
that adds nothing is never refused and a commit already on the remote is never answered for. A remote whose heads
cannot be listed or fetched refuses the push as a transport failure: the commits it adds cannot be told, and an empty
answer would read as a clean one. The factory's own commits are re-signed first; every check then judges one commit id,
the one the push sends.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from teatree.core.forge_push_verdict import PushFailure, PushVerdict
from teatree.core.push.commit_trailers import banned_trailer_refusal
from teatree.core.push.factory_commit_identity import own_namespace_signer, public_mailbox_refusal, resign_as_factory
from teatree.hooks.bot_push_gate import bot_push_error
from teatree.hooks.remote_holds import RemoteHoldings, remote_holdings
from teatree.utils.git_forge import ForgeGit


@dataclass(frozen=True, slots=True)
class NewCommits:
    """The commits *source* adds over what the remote lists, listed once through the push's own *forge*.

    The forge is bound to the address the push was judged on, so the listing, every check and the push name one address.
    """

    forge: ForgeGit
    source: str
    holdings: RemoteHoldings

    @classmethod
    def listed(cls, forge: ForgeGit, source: str, *, env: Mapping[str, str]) -> "NewCommits":
        listing = remote_holdings(
            Path(forge.checkout), remote_url=forge.push_url(), remote_name=forge.remote, env_override=env, forge=forge
        )
        return cls(forge, source, listing)

    def resign(self) -> PushVerdict:
        """Re-sign the factory's commits on the source ref, which may move it; a person's commit refuses."""
        if self.holdings.refusal:
            return PushVerdict(PushFailure.TRANSPORT, self.holdings.refusal)
        resigned = resign_as_factory(self.forge.checkout, tip=self.source, held_tips=self.holdings.tips)
        return _refused(resigned.refusal)

    def verdict(self, commit: str, *, token: str) -> PushVerdict:
        """Whether the commits *commit* adds over what the remote lists may go to it, and if not, why."""
        path, remote_url, held = Path(self.forge.checkout), self.forge.push_url(), self.holdings.tips
        return _refused(
            banned_trailer_refusal(path, tip=commit, held_tips=held, remote_url=remote_url)
            or public_mailbox_refusal(self.forge.checkout, commit, held, remote_url)
            or bot_push_error(
                repo=path,
                remote=(self.forge.remote, remote_url),
                refs=([(commit, "")], True),
                signer=own_namespace_signer,
                token=token,
                forge=self.forge,
            )
        )


def _refused(refusal: str) -> PushVerdict:
    return PushVerdict(PushFailure.GATE_REFUSED, f"refuse: {refusal}") if refusal else PushVerdict(PushFailure.NONE, "")
