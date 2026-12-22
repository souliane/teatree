"""One CI run per pull request head: a newer push cancels the run it replaces."""

from tests._ci_workflows import load_workflow


def test_a_new_push_to_a_pull_request_cancels_the_run_of_the_head_it_replaces() -> None:
    concurrency = load_workflow()["concurrency"]

    assert "format('pr-{0}', github.event.pull_request.number)" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
