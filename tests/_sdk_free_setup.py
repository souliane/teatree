"""A django.setup() for a fresh interpreter that leaves the agent SDK unloaded, so a test sees only what teatree loads."""

# Core's anthropic_limits imports claude_agent_sdk.types at django.setup, which loads the SDK and mcp.
SETUP_WITHOUT_THE_SDK = """import sys
import types
if "claude_agent_sdk" in sys.modules:
    django.setup()
else:
    sdk_types = types.ModuleType("claude_agent_sdk.types")
    sdk_types.RateLimitType = str
    sys.modules["claude_agent_sdk.types"] = sdk_types
    django.setup()
    del sys.modules["claude_agent_sdk.types"]
"""
