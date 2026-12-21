"""`uv run python -m loadtest.worker` from `apps/api`: a run worker (ADR-037) that answers with the load-test model.

The same as `agentspace-worker`, with the load-test settings and model (`fake_model.py`).
"""

import asyncio
import logging
import signal

from agentspace.services import open_services
from agentspace.worker import Worker
from loadtest.fake_model import load_test_settings, use_fake_model

log = logging.getLogger("loadtest.worker")

READY = "Load-test worker taking runs"
"""Logged once the worker takes runs; the load tester waits for this line before it starts a scenario."""


async def run_worker() -> None:
    """Take runs until `SIGTERM`/`SIGINT`, then drain like the production worker (ADR-030 §3)."""
    settings = load_test_settings(signed=False)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    # TS: `async with` is like `await using`: leaving it lets runs finish for the grace period, then closes all.
    async with open_services(settings) as services:
        use_fake_model(services)
        worker = Worker.from_services(services)
        worker.open()
        log.info("%s, %d at a time (%s)", READY, worker.concurrency, services.runs.owner)
        await stop.wait()
        log.info("Stopping: no new runs; %d still running", len(services.runs.runs))
        await worker.close()


def main() -> None:
    """The command."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(run_worker())


# TS: like `if (import.meta.main)`: runs only when started as `python -m loadtest.worker`.
if __name__ == "__main__":
    main()
