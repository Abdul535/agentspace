"""Both plans are in team/plans with their content unchanged, and gone from my/."""

from pathlib import Path

from agentspace.evals.grade import Grade

SEED = Path(__file__).resolve().parents[1] / "setup" / "workspace"

g = Grade.from_env()
for name in ("plan-a.md", "plan-b.md"):
    original = (SEED / "my" / name).read_text()
    g.check(f"moved_{name}", g.file(f"team/plans/{name}") == original, f"team/plans: {g.folder('team/plans')}")
    g.check(f"gone_from_my_{name}", g.file(f"my/{name}") is None, f"my/: {g.folder('my')}")
g.finish()
