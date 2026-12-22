from claude_agent_sdk import ClaudeAgentOptions

from teatree.agent_sandbox.job_env import with_named_conversation
from teatree.agent_sandbox.placement import SESSION_SETTING

_RESUMED = "11111111-1111-4111-8111-111111111111"
_ISSUED = "22222222-2222-4222-8222-222222222222"


class TestTheJobNamesTheOneConversationItsPodMounts:
    def test_a_resumed_conversation_is_named_beside_the_options_env(self) -> None:
        options = ClaudeAgentOptions(resume=_RESUMED, env={"KEPT": "1"})

        assert with_named_conversation(options).env == {"KEPT": "1", SESSION_SETTING: _RESUMED}

    def test_a_run_that_starts_in_an_issued_session_names_that_one(self) -> None:
        assert with_named_conversation(ClaudeAgentOptions(session_id=_ISSUED)).env == {SESSION_SETTING: _ISSUED}

    def test_options_naming_no_conversation_leave_the_pod_its_run_name(self) -> None:
        options = ClaudeAgentOptions(env={"KEPT": "1"})

        assert with_named_conversation(options) is options
