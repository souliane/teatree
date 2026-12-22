"""What a harness session id looks like when the provider holds the conversation."""

import re

#: A server-held conversation id ``claude_sdk`` resumes by; a metered run's bare hex id names no such conversation.
SERVER_SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
