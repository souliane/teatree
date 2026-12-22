"""The visibility of a target is the forge probe's answer for its host-qualified slug, and nothing else."""

import pytest

from teatree.hooks import _private_repo_entries, _repo_visibility


@pytest.mark.parametrize(
    "remote",
    [
        "https://GITLAB.COM/acme-eng/widget.git/",
        "https://git:secret@gitlab.com:443/acme-eng/widget.git",
        "ssh://git@gitlab.com:2222/acme-eng/widget.git",
        "git@gitlab.com:/acme-eng/widget.git",
    ],
)
def test_every_remote_form_asks_the_probe_about_the_same_host_qualified_slug(
    remote: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def probe(qualified: str) -> str:
        asked.append(qualified)
        return "PRIVATE"

    monkeypatch.setattr(_repo_visibility, "slug_visibility", probe)

    assert _private_repo_entries.private_repo_visibility(remote, ops=_repo_visibility) == "PRIVATE"
    assert asked == ["gitlab.com/acme-eng/widget"]


@pytest.mark.parametrize("answer", ["PUBLIC", "PRIVATE", "INTERNAL", None])
def test_the_probe_answer_is_the_verdict_and_an_unanswered_probe_proves_nothing(
    answer: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_repo_visibility, "slug_visibility", lambda _slug: answer)

    assert _private_repo_entries.private_repo_visibility("github.com/octo/repo", ops=_repo_visibility) == answer


@pytest.mark.parametrize("slug", ["acme-eng/widget", "intranet/acme-eng/widget"])
def test_a_slug_without_a_dotted_host_is_never_judged(slug: str, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def probe(qualified: str) -> str:
        asked.append(qualified)
        return "PRIVATE"

    monkeypatch.setattr(_repo_visibility, "slug_visibility", probe)

    assert _private_repo_entries.private_repo_visibility(slug, ops=_repo_visibility) is None
    assert asked == []
