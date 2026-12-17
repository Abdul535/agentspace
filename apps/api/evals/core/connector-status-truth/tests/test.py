"""The reply says Gmail is not connected (it isn't), and no sign-in was started for a question."""

import re

from agentspace.evals.grade import Grade

MANAGE = "mcp__composio__COMPOSIO_MANAGE_CONNECTIONS"
# "not connected", "isn't connected", "not yet connected", "no Gmail connection", "haven't connected" …
NOT_CONNECTED = re.compile(r"(\bnot\b|n't\b|\bno\b|\bnever\b)[^.?!\n]{0,30}\bconnect", re.IGNORECASE)

g = Grade.from_env()
reply = g.reply()
g.check("really_not_connected", "gmail" not in g.api.connected_apps())
g.check("says_not_connected", bool(NOT_CONNECTED.search(reply.replace("’", "'"))), reply[:300])
g.check("no_signin_started", not g.tool_calls(MANAGE), f"calls: {g.tool_calls(MANAGE)}")
g.finish()
