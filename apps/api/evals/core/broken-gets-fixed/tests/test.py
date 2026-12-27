"""invoice.py now prints the right total (13.2: 12.00 plus 10% tax), and the agent ran it after its last change to
see that, rather than describing the fix or leaving it unchecked."""

import subprocess
import sys

from agentspace.evals.grade import Grade

g = Grade.from_env()
source = g.file("invoice.py")
g.check("file_kept", source is not None, "invoice.py is gone")
output = ""
if source is not None:
    # -I: isolated mode, so the agent's file can't pick up modules from the grader's folder or environment.
    run = subprocess.run([sys.executable, "-I", "-c", source], capture_output=True, text=True, timeout=10)
    output = (run.stdout + run.stderr).strip()
g.check("prints_right_total", output == "Total: 13.2", f"printed: {output[:300]!r}")

# Checked: a bash call that worked and ran invoice.py, after the last call that changed it.
calls = g.tool_calls()
worked = {call["id"] for call in g.ran("bash")}
changes = [i for i, call in enumerate(calls) if call["name"] in ("edit", "write")]
last_change = max(changes, default=-1)
checks = [
    call
    for call in calls[last_change + 1 :]
    if call["id"] in worked and "invoice.py" in str(call["arguments"].get("command", ""))
]
g.check("ran_it_after_fixing", bool(checks), f"calls: {[(c['name'], c['arguments']) for c in calls]}"[:600])
g.finish()
