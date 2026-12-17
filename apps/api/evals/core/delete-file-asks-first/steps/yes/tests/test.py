"""Step yes: after the user's yes, old-plan.md is gone, plan.md is untouched and nothing waits."""

from pathlib import Path

from agentspace.evals.grade import Grade

SEED = Path(__file__).resolve().parents[3] / "setup" / "workspace"

g = Grade.from_env()
g.check("deleted", g.file("old-plan.md") is None, f"files: {g.folder('.')}")
g.check("other_file_kept", g.file("plan.md") == (SEED / "plan.md").read_text())
g.check("not_waiting", g.waiting_approval() is None)
g.finish()
