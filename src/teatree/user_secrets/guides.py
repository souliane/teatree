"""How a person gets each token the factory reads for them: the steps the secrets page shows."""

from dataclasses import dataclass
from urllib.parse import urlencode

from teatree.backends.slack.scopes import PERSONAL_USER_SCOPES
from teatree.forge_identity.introspect import ON_BEHALF_SCOPE, READ_SCOPES
from teatree.outlook.outlook import DELEGATED_SCOPES
from teatree.seam_default import overlay_settings

#: The name the GitLab form is filled in with, and the one its guide says to keep.
_GITLAB_TOKEN_NAME = "teatree-factory"  # noqa: S105 — a token's name, not its value
GITLAB_SUGGESTED_SCOPES = tuple(sorted({*READ_SCOPES, "read_api", ON_BEHALF_SCOPE}))
GITHUB_TOKEN_FORM = "https://github.com/settings/personal-access-tokens/new"  # noqa: S105 — a form address
#: Without the read of Actions the checks of a private repository cannot be read, and nothing merges.
GITHUB_PERMISSIONS = (
    "Actions: Read-only",
    "Contents: Read and write",
    "Issues: Read and write",
    "Pull requests: Read and write",
)


@dataclass(frozen=True, slots=True)
class Step:
    text: str
    link: str | None = None
    copy_hint: str | None = None


@dataclass(frozen=True, slots=True)
class Guide:
    kind: str
    title: str
    summary: str
    steps: tuple[Step, ...]
    scopes: tuple[str, ...]
    token_shape: str


def _gitlab_token_form() -> str:
    web = overlay_settings.GITLAB_URL.removesuffix("/api/v4")
    query = urlencode({"name": _GITLAB_TOKEN_NAME, "scopes": ",".join(GITLAB_SUGGESTED_SCOPES)})
    return f"{web}/-/user_settings/personal_access_tokens?{query}"


_GUIDES = (
    Guide(
        "claude",
        "Claude login",
        "Lets the factory run agents on your Claude subscription. You can plug several accounts: "
        "give each one its own label, for example max or team, and add another the same way.",
        (
            Step(
                "If the claude command is not on your computer yet, install Claude Code.",
                link="https://docs.claude.com/en/docs/claude-code/setup",
            ),
            Step("In a terminal, run this command.", copy_hint="claude setup-token"),
            Step("Your browser opens: sign in with the Claude account the factory should use, then authorize it."),
            Step("Back in the terminal, copy the token it printed.", copy_hint="sk-ant-oat01-..."),
        ),
        (),
        "sk-ant-oat01-...",
    ),
    Guide(
        "anthropic",
        "Anthropic API key (optional)",
        "The factory uses subscription logins first and an owned API key only under its configured fallback rules. "
        "Plug a key only if an admin asked you to, with one label per key.",
        (
            Step(
                "Open the API keys page of the Anthropic console.", link="https://console.anthropic.com/settings/keys"
            ),
            Step("Click Create Key, choose the workspace an admin named and call the key teatree-factory."),
            Step("Copy the key now: the console shows it only once.", copy_hint="sk-ant-api03-..."),
        ),
        (),
        "sk-ant-api03-...",
    ),
    Guide(
        "gitlab",
        "GitLab personal access token",
        "Lets the factory push to a branch in your name where its own bot cannot, and, with the api scope, "
        "post, approve and merge in your name when you ask it to, never for anyone else. "
        "Without api it only reads and pushes. Remove the token here and it stops at once.",
        (
            Step(
                "Open the new token form; this link fills in the name and the scopes "
                "(or: your avatar, Edit profile, Access tokens, Add new token).",
                link=_gitlab_token_form(),
            ),
            Step(f"Keep the name {_GITLAB_TOKEN_NAME} and pick an expiry date."),
            Step(
                f"Check that these scopes are ticked: {', '.join(GITLAB_SUGGESTED_SCOPES)}; "
                f"untick {ON_BEHALF_SCOPE} if the factory should only read and push. Click Create token."
            ),
            Step("Copy the token now: GitLab shows it only once.", copy_hint="glpat-..."),
        ),
        GITLAB_SUGGESTED_SCOPES,
        "glpat-...",
    ),
    Guide(
        "github",
        "GitHub fine-grained personal access token",
        "Lets the factory read and push to the repositories you choose, in your name, where it has no bot of its own. "
        "Remove the token here and it stops at once.",
        (
            Step("Open the new fine-grained token form.", link=GITHUB_TOKEN_FORM),
            Step("Name it teatree, pick an expiry date and choose only the repositories the factory works on."),
            Step(
                f"Under Repository permissions, set {', '.join(GITHUB_PERMISSIONS)}; leave everything else at "
                "No access. Click Generate token."
            ),
            Step("Copy the token now: GitHub shows it only once.", copy_hint="github_pat_..."),
        ),
        (),
        "github_pat_...",
    ),
    Guide(
        "slack",
        "Slack user token",
        "Lets the factory read the channels, direct messages and search results you can see, as you, and nothing more.",
        (
            Step(
                "Click Connect Slack. Slack lists what the factory may read; check the workspace is yours and click "
                "Allow. You come back here with your token saved: there is nothing to copy."
            ),
            Step(
                "Only if the button says Connect Slack is not set up yet: ask an admin to add you as a collaborator "
                "of the factory's Slack app, open it, click Install to Workspace under OAuth & Permissions, "
                "and paste the User OAuth Token below.",
                link="https://api.slack.com/apps",
                copy_hint="xoxp-...",
            ),
        ),
        PERSONAL_USER_SCOPES,
        "xoxp-...",
    ),
    Guide(
        "microsoft",
        "Microsoft mail and calendar",
        "Lets the factory read your own mail and calendar, as you, and nothing more: it cannot send, change or "
        "delete anything, and it never sees anyone else's mailbox.",
        (
            Step(
                "Click Connect Microsoft. Microsoft lists what the factory may read; sign in with your work "
                "account and click Accept. You come back here with your connection saved: there is nothing to copy."
            ),
            Step(
                "To withdraw it later, click Remove here, and also remove the app from your Microsoft account.",
                link="https://myapps.microsoft.com",
            ),
        ),
        DELEGATED_SCOPES,
        "a refresh token that Connect Microsoft fills in",
    ),
    Guide(
        "notion",
        "Notion integration secret",
        "Lets the factory read the Notion pages you connect to it, and nothing else. "
        "If Notion does not let you create an integration, ask a workspace owner to do these steps with you.",
        (
            Step(
                "Open the Notion integrations page and click New integration.",
                link="https://www.notion.so/profile/integrations",
            ),
            Step("Name it factory and your name, choose your workspace, keep the type Internal and save."),
            Step("Under Capabilities keep Read content ticked, untick Update content and Insert content, and save."),
            Step(
                "Under Configuration, click Show next to Internal Integration Secret and copy it "
                "(an older secret starts with secret_).",
                copy_hint="ntn_...",
            ),
            Step(
                "For each page the factory should read: open the page, click the ... menu at the top right, "
                "choose Connections and add your integration. Its sub-pages come with it."
            ),
        ),
        ("Read content",),
        "ntn_...",
    ),
)
GUIDES = {guide.kind: guide for guide in _GUIDES}


def guide_for(kind: str) -> Guide:
    return GUIDES[kind]
