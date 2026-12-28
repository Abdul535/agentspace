"""What tests over real Docker sandboxes share: whether they can run here, how the sandboxes are made, and removal."""

import subprocess

from agentspace.workspace.sandboxes import SANDBOX_IMAGE, SandboxSpec

SPEC = SandboxSpec(memory_gib=3, auto_stop_minutes=15, auto_archive_minutes=60, network="vendor_default")


def _why_not() -> str | None:
    """Why Docker sandboxes can't run here, or None. CI never has the image: it is a 7.7 GB download."""
    try:
        found = subprocess.run(["docker", "image", "inspect", SANDBOX_IMAGE], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"Docker isn't available: {exc}"
    return None if found.returncode == 0 else f"{SANDBOX_IMAGE} isn't on this machine"


NO_DOCKER = _why_not()


def remove(name: str) -> None:
    """Delete the test's container, running or not."""
    subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=60)
