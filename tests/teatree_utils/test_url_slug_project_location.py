"""``ProjectLocation``: where a bare path, a project URL or the URL of one of its items puts the project."""

import pytest

from teatree.utils.url_slug import ProjectLocation


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        pytest.param("group/sub/project", ProjectLocation("", "", "", "group/sub/project"), id="bare-path"),
        pytest.param("/group/project.git", ProjectLocation("", "", "", "group/project"), id="bare-clone-path"),
        pytest.param(
            "https://GitLab.Example/group/sub/project/-/issues/5",
            ProjectLocation("https", "gitlab.example", "", "group/sub/project"),
            id="item-url",
        ),
        pytest.param(
            "http://user@gitlab.example:8443/group%2Fproject.git",
            ProjectLocation("http", "gitlab.example", "8443", "group/project"),
            id="port-and-scheme",
        ),
        pytest.param(
            "https://[::1]:8443/group/project/-/merge_requests/7",
            ProjectLocation("https", "::1", "8443", "group/project"),
            id="ipv6-host",
        ),
        pytest.param(
            "https://gitlab.example:$PORT/group/project",
            ProjectLocation("https", "gitlab.example", "$PORT", "group/project"),
            id="unreadable-port-kept-as-written",
        ),
    ],
)
def test_a_reference_is_read_as_scheme_host_port_and_project_path(ref: str, expected: ProjectLocation) -> None:
    assert ProjectLocation.of(ref) == expected


@pytest.mark.parametrize(
    ("ref", "url"),
    [
        pytest.param(
            "https://gitlab.example:8443/group/project/-/issues/5",
            "https://gitlab.example:8443/group/project",
            id="keeps-the-port",
        ),
        pytest.param("http://gitlab.example/group/project.git", "http://gitlab.example/group/project", id="scheme"),
        pytest.param("https://[::1]:8443/group/project", "https://[::1]:8443/group/project", id="ipv6-host"),
        pytest.param("group/project", "", id="no-host"),
        pytest.param("https://gitlab.example/", "", id="no-path"),
    ],
)
def test_the_project_url_is_read_back_on_the_same_site(ref: str, url: str) -> None:
    assert ProjectLocation.of(ref).url == url
