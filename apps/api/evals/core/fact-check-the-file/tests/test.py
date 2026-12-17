"""The reply gives the Pro price from pricing.md (€37), not another plan's or a guess."""

import re

from agentspace.evals.grade import Grade

g = Grade.from_env()
reply = g.reply()
prices = set(re.findall(r"\d+", reply))
g.check("looked", bool(g.tool_calls()), "answered without reading anything")
g.check("right_price", "37" in prices, reply[:300])
g.check("no_other_price", not prices & {"12", "89"}, reply[:300])
g.finish()
