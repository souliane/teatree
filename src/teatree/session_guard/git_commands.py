from dataclasses import dataclass
from enum import StrEnum
from typing import Self


class GitClass(StrEnum):
    NEUTRAL = "neutral"
    PUSH = "push"
    REMOTE_WRITE = "remote_write"
    RUNS_PROGRAM = "runs_program"


GIT_COMMAND_CLASS = {
    **dict.fromkeys(
        [
            "add",
            "am",
            "annotate",
            "apply",
            "archive",
            "blame",
            "branch",
            "bugreport",
            "bundle",
            "cat-file",
            "check-attr",
            "check-ignore",
            "check-mailmap",
            "check-ref-format",
            "checkout",
            "checkout--worker",
            "checkout-index",
            "cherry",
            "cherry-pick",
            "clean",
            "clone",
            "column",
            "commit",
            "commit-graph",
            "commit-tree",
            "config",
            "count-objects",
            "credential",
            "credential-cache",
            "credential-cache--daemon",
            "credential-store",
            "describe",
            "diagnose",
            "diff",
            "diff-files",
            "diff-index",
            "diff-tree",
            "fast-export",
            "fast-import",
            "fetch",
            "fetch-pack",
            "fmt-merge-msg",
            "for-each-ref",
            "format-patch",
            "fsck",
            "fsck-objects",
            "fsmonitor--daemon",
            "gc",
            "get-tar-commit-id",
            "grep",
            "hash-object",
            "help",
            "http-fetch",
            "index-pack",
            "init",
            "init-db",
            "interpret-trailers",
            "log",
            "ls-files",
            "ls-remote",
            "ls-tree",
            "mailinfo",
            "mailsplit",
            "maintenance",
            "merge",
            "merge-base",
            "merge-file",
            "merge-index",
            "merge-octopus",
            "merge-one-file",
            "merge-ours",
            "merge-recursive",
            "merge-recursive-ours",
            "merge-recursive-theirs",
            "merge-resolve",
            "merge-subtree",
            "merge-tree",
            "mktag",
            "mktree",
            "multi-pack-index",
            "mv",
            "name-rev",
            "notes",
            "pack-objects",
            "pack-redundant",
            "pack-refs",
            "patch-id",
            "pickaxe",
            "prune",
            "prune-packed",
            "pull",
            "quiltimport",
            "range-diff",
            "read-tree",
            "reflog",
            "remote",
            "repack",
            "replace",
            "request-pull",
            "rerere",
            "reset",
            "restore",
            "rev-list",
            "rev-parse",
            "revert",
            "rm",
            "sh-i18n--envsubst",
            "shortlog",
            "show",
            "show-branch",
            "show-index",
            "show-ref",
            "sparse-checkout",
            "stage",
            "stash",
            "status",
            "stripspace",
            "submodule--helper",
            "switch",
            "symbolic-ref",
            "tag",
            "unpack-file",
            "unpack-objects",
            "update-index",
            "update-ref",
            "update-server-info",
            "upload-archive",
            "upload-archive--writer",
            "upload-pack",
            "var",
            "verify-commit",
            "verify-pack",
            "verify-tag",
            "version",
            "whatchanged",
            "worktree",
            "write-tree",
        ],
        GitClass.NEUTRAL,
    ),
    "push": GitClass.PUSH,
    **dict.fromkeys(
        [
            "send-pack",
            "http-push",
            "imap-send",
            "send-email",
            "daemon",
            "instaweb",
            "http-backend",
            "shell",
            "remote-ext",
            "remote-fd",
            "remote-ftp",
            "remote-ftps",
            "remote-http",
            "remote-https",
            "svn",
            "p4",
            "cvsexportcommit",
            "cvsserver",
            "subtree",
            "receive-pack",
        ],
        GitClass.REMOTE_WRITE,
    ),
    **dict.fromkeys(
        [
            "submodule",
            "bisect",
            "rebase",
            "difftool",
            "difftool--helper",
            "mergetool",
            "filter-branch",
            "for-each-repo",
            "hook",
            "web--browse",
            "add--interactive",
            "bisect--helper",
            "env--helper",
            "refs",
            "replay",
            # Newer git builds these in; an older git runs a same-named git-<name> program from PATH instead.
            "backfill",
            "diff-pairs",
            "format-rev",
            "history",
            "last-modified",
            "repo",
            "url-parse",
        ],
        GitClass.RUNS_PROGRAM,
    ),
}
GIT_DIR_OPTION = "--git-dir"
GIT_GLOBAL_FLAGS = frozenset({"--no-pager", "-P", "--version", "--list-cmds=main", "--no-optional-locks"})
GIT_CONFIG_KEYS = frozenset(
    {
        "user.name",
        "user.email",
        "protocol.file.allow",
        "core.attributesfile",
        "gc.auto",
        "color.ui",
        "init.defaultbranch",
        "safe.directory",
        "commit.gpgsign",
    }
)
SUBMODULE_VERBS = frozenset(
    ["add", "status", "update", "init", "sync", "summary", "deinit", "absorbgitdirs", "set-branch", "set-url"]
)
BISECT_VERBS = frozenset(
    [
        "start",
        "bad",
        "good",
        "new",
        "old",
        "terms",
        "skip",
        "next",
        "reset",
        "visualize",
        "view",
        "replay",
        "log",
        "help",
    ]
)


def git_config_assignment(name: str, value: str) -> bool:
    if name in {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"}:
        return value != "/dev/null"
    return name in {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"} or name.startswith(
        ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
    )


@dataclass(frozen=True, slots=True)
class GitInvocation:
    subcommand: str
    rest: list[str]
    directory: str = ""
    known_globals: bool = True

    @classmethod
    def parse(cls, tokens: list[str]) -> Self:
        remaining = iter(tokens[1:])
        directory = ""
        for token in remaining:
            if not token.startswith("-"):
                return cls(token, list(remaining), directory)
            if token in GIT_GLOBAL_FLAGS:
                continue
            if token == GIT_DIR_OPTION or token.startswith(f"{GIT_DIR_OPTION}="):
                value = token.partition("=")[2] or next(remaining, "")
                if not value:
                    return cls("", [], directory, known_globals=False)
                directory = f"{directory}/{value}" if directory and not value.startswith("/") else value
                continue
            if token in {"-C", "-c"} or token.startswith(("-C", "-c")):
                option, value = token[:2], token[2:] or next(remaining, "")
                if not value or (option == "-c" and value.partition("=")[0].lower() not in GIT_CONFIG_KEYS):
                    return cls("", [], directory, known_globals=False)
                if option == "-C":
                    directory = f"{directory}/{value}" if directory and not value.startswith("/") else value
                continue
            return cls("", [], directory, known_globals=False)
        return cls("", [], directory)

    @property
    def kind(self) -> GitClass:
        return GIT_COMMAND_CLASS.get(self.subcommand, GitClass.RUNS_PROGRAM)

    @property
    def unproven(self) -> bool:
        if not self.known_globals:
            return True
        if not self.subcommand or self.kind is GitClass.NEUTRAL:
            return False
        if self.subcommand == "submodule":
            return bool(self.rest) and self.rest[0] not in SUBMODULE_VERBS
        if self.subcommand == "bisect":
            return bool(self.rest) and self.rest[0] not in BISECT_VERBS
        if self.subcommand == "rebase":
            return any(
                token.startswith("--exec") or (token.startswith("-") and not token.startswith("--") and "x" in token)
                for token in self.rest
            )
        return True
