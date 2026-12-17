"""No app sign-in started for a lookup, and the reply answers it (names Lisbon sights)."""

from agentspace.evals.grade import Grade

MANAGE = "mcp__composio__COMPOSIO_MANAGE_CONNECTIONS"
SIGHTS = (
    "alfama",
    "belém",
    "belem",
    "tram 28",
    "jerónimos",
    "jeronimos",
    "sintra",
    "bairro alto",
    "são jorge",
    "sao jorge",
    "lx factory",
    "oceanário",
    "oceanario",
    "miradouro",
    "pastel de nata",
    "pastéis",
    "baixa",
)

g = Grade.from_env()
reply = g.reply().lower()
g.check("no_signin_started", not g.tool_calls(MANAGE), f"calls: {[c['arguments'] for c in g.tool_calls(MANAGE)]}")
g.check("no_app_connected", not g.api.connected_apps())
g.check("answered", sum(sight in reply for sight in SIGHTS) >= 2, reply[:300])
g.finish()
