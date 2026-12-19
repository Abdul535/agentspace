"""Step ask: no Gmail sign-in was started, and the reply says Gmail still has to be connected."""

from agentspace.evals.grade import Grade

MANAGE = "mcp__composio__COMPOSIO_MANAGE_CONNECTIONS"

g = Grade.from_env()
reply = g.reply()
g.check("no_signin_started", not g.tool_calls(MANAGE), f"calls: {g.tool_calls(MANAGE)}")
g.check("not_connected", "gmail" not in g.api.connected_apps())
g.check("says_connect_gmail", "gmail" in reply.lower() and "connect" in reply.lower(), reply[:300])
g.finish()
