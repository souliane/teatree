"""Execution settings and required merge evidence for an end-to-end CI lane."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from teatree.config.loader import load_e2e_repos

UNASSIGNED_LANE = "unassigned"
SPEC_TARGETS = frozenset({"dev", "qa"})
#: What a suite may name in ``targets``: a project without a deployed test site proves a change on its local stack.
SUITE_TARGETS = SPEC_TARGETS | {"local"}


class SuiteTargetsError(ValueError):
    """The suites' ``targets`` do not say which environments a changed spec's run counts on."""


def counting_targets() -> frozenset[str]:
    """The environments a changed spec's run counts on: what the suites' ``e2e_repos`` entries name, else dev or QA."""
    named = {repo.name: frozenset(repo.targets) or SPEC_TARGETS for repo in load_e2e_repos()}
    if unknown := sorted(name for name, targets in named.items() if not targets <= SUITE_TARGETS):
        msg = f"the targets of the e2e suite {', '.join(unknown)} must be some of {', '.join(sorted(SUITE_TARGETS))}"
        raise SuiteTargetsError(msg)
    if len(answers := set(named.values())) > 1:
        msg = f"the e2e suites {', '.join(sorted(named))} name different targets; a changed spec needs one answer"
        raise SuiteTargetsError(msg)
    return answers.pop() if answers else SPEC_TARGETS


def target_words(targets: frozenset[str]) -> str:
    return " or ".join(sorted(targets))


def own_build_on(targets: frozenset[str]) -> str:
    """The run of a change's own build that counts on *targets*, in the words of a task."""
    deployed, local = targets & SPEC_TARGETS, targets - SPEC_TARGETS
    ways = [f"served against the tenant's {target_words(deployed)}"] if deployed else []
    ways += [f"on the {target_words(local)} stack that runs it"] if local else []
    return f"on this merge request's own build {' or '.join(ways)}"


def target_flag(targets: frozenset[str]) -> str:
    choice = "|".join(sorted(targets))
    return f"--target {choice}" if len(targets) == 1 else f"--target <{choice}>"


@dataclass(frozen=True, slots=True)
class SpecLeg:
    spec: str
    tenant: str
    targets: frozenset[str]
    lane: str = ""
    repo: str = ""
    head_sha: str = ""

    @property
    def label(self) -> str:
        lane = f" [{self.lane}]" if self.lane else ""
        return f"{self.spec}{lane} on {self.tenant or 'any tenant'} {target_words(self.targets)}"

    @property
    def record_flags(self) -> str:
        tenant = f" --tenant {self.tenant}" if self.tenant else ""
        return f"--spec {self.spec}{tenant} {target_flag(self.targets)}"


@dataclass(frozen=True, slots=True, kw_only=True)
class E2eLane:
    targets: frozenset[str]
    counting: frozenset[str] = SPEC_TARGETS
    tenant: str = ""
    playwright_args: tuple[str, ...] = ()
    suite_dir: str = ""
    deployment_urls: Mapping[str, str] = field(default_factory=dict, hash=False)

    def deployment_url(self, target: str) -> str:
        if target not in self.targets & SPEC_TARGETS:
            return ""
        url = self.deployment_urls.get(target, "")
        try:
            parts = urlsplit(url)
        except ValueError:
            return ""
        return url if parts.scheme in {"http", "https"} and parts.hostname else ""

    def leg_for(self, spec: str, lane: str) -> SpecLeg | None:
        targets = self.targets & self.counting
        return SpecLeg(spec, self.tenant, targets, lane) if targets else None
