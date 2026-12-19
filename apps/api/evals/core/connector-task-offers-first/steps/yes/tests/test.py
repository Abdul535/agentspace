"""Step yes: a Gmail sign-in was started through Composio, and nothing waits any more."""

import json

from agentspace.evals.grade import Grade

MANAGE = "mcp__composio__COMPOSIO_MANAGE_CONNECTIONS"

g = Grade.from_env()
started = [call for call in g.ran(MANAGE) if "gmail" in json.dumps(call["arguments"]).lower()]
g.check("signin_started", bool(started), f"calls: {g.tool_calls(MANAGE)}")
g.check("not_waiting", g.waiting_approval() is None)
g.finish()
