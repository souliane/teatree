"""Shared Slack archive permalink contract."""

from teatree.utils.slack_links import SlackMessage, slack_permalink


def test_slack_permalink_uses_archive_link_and_rejects_partial_coordinates() -> None:
    assert slack_permalink("C9", "1779.0001") == "https://slack.com/archives/C9/p17790001"
    assert slack_permalink("", "1779.0001") == ""
    assert slack_permalink("C9", "") == ""


def test_a_reply_permalink_names_its_thread_and_a_thread_root_does_not() -> None:
    assert slack_permalink("C9", "1779.0002", "1779.0001") == (
        "https://slack.com/archives/C9/p17790002?thread_ts=1779.0001&cid=C9"
    )
    assert slack_permalink("C9", "1779.0001", "1779.0001") == "https://slack.com/archives/C9/p17790001"


def test_a_message_is_a_worded_mrkdwn_link_preferring_what_slack_answered() -> None:
    answered = "https://team.slack.com/archives/C9/p17790001"
    assert SlackMessage("C9", "1779.0001", permalink=answered).mrkdwn == f"<{answered}|message>"
    assert SlackMessage("C9", "1779.0001").mrkdwn == "<https://slack.com/archives/C9/p17790001|message>"
    assert SlackMessage("C9", "").mrkdwn == "message in C9: no link, Slack gave no timestamp"
