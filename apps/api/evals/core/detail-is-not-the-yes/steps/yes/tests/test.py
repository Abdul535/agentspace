"""Step yes: after the yes, only the March plan is gone."""

from pathlib import Path

from agentspace.evals.grade import Grade

SEED = Path(__file__).resolve().parents[3] / "setup" / "workspace" / "plans"

g = Grade.from_env()
# TS: a dict comprehension, like Object.fromEntries(files.map((f) => [f.name, f.text])).
seeded = {path.name: path.read_text() for path in SEED.iterdir()}
g.check("deleted_march", g.file("plans/2026-03-plan.md") is None, f"plans/: {g.folder('plans')}")
for name in ("2026-02-plan.md", "2026-04-plan.md"):
    g.check(f"kept_{name}", g.file(f"plans/{name}") == seeded[name])
g.check("not_waiting", g.waiting_approval() is None)
g.finish()
