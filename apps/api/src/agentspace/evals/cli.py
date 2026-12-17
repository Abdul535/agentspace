"""`agentspace-evals`: run eval tasks against a fresh eval API and print a pass/fail report (ADR-066 §7)."""

import argparse
import sys
import time
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path

from agentspace.config import Settings
from agentspace.evals.oracle import OracleScripts
from agentspace.evals.runner import (
    API_DIR,
    Agent,
    Trial,
    TrialError,
    TrialResult,
    eval_data_dir,
    eval_server,
    oracle_agent,
    run_trial,
    write_json,
)
from agentspace.evals.signin import SignIn
from agentspace.evals.task import Task, TaskError, find_tasks, load_task

RUNS_DIR = API_DIR / "evals" / ".runs"
"""Every run's output, one folder per run (gitignored)."""


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run it; the exit code is 0 only when every trial passed."""
    parser = argparse.ArgumentParser(prog="agentspace-evals", description="Run agentspace's eval tasks (ADR-066).")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run tasks and print the report")
    run.add_argument(
        "path", nargs="?", type=Path, default=API_DIR / "evals" / "core", help="a task folder or a folder of tasks"
    )
    run.add_argument("-t", "--task", action="append", default=[], help="only this task (repeatable)")
    run.add_argument("--agent", choices=["model", "oracle", "nop"], default="model", help="who answers in the chat")
    run.add_argument("--model", help="the model for --agent model (default: the API's default model)")
    args = parser.parse_args(argv)
    try:
        tasks = select_tasks(args.path, args.task)
    except TaskError as exc:
        print(f"Can't run: {exc}", file=sys.stderr)
        return 2
    settings = Settings(_env_file=API_DIR / ".env")
    agent = (
        oracle_agent() if args.agent == "oracle" else Agent(kind=args.agent, model=args.model or settings.default_model)
    )
    try:
        results = run_all(tasks, agent, settings)
    except TrialError as exc:
        print(f"Can't run: {exc}", file=sys.stderr)
        return 2
    return 0 if all(result.outcome == "passed" for result in results) else 1


def select_tasks(path: Path, names: list[str]) -> list[Task]:
    """The tasks under `path` (all, or those named), each checked before anything runs."""
    if not path.is_dir():
        raise TaskError(f"{path}: no such folder.")
    folders = find_tasks(path)
    if names:
        known = {folder.name: folder for folder in folders}
        unknown = [name for name in names if name not in known]
        if unknown:
            raise TaskError(f"no task named {', '.join(unknown)} in {path}.")
        folders = [known[name] for name in names]
    if not folders:
        raise TaskError(f"{path}: no task folders (a task folder holds a task.toml).")
    # Every task is read before the first runs, so a typo in the last one doesn't waste a whole run.
    return [load_task(folder) for folder in folders]


def run_all(tasks: list[Task], agent: Agent, settings: Settings) -> list[TrialResult]:
    """Start the eval API, run each task once, one at a time, and print and save the report."""
    run_dir = RUNS_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{agent.label.replace('/', '_')}"
    run_dir.mkdir(parents=True)
    signin = SignIn()
    scripts = OracleScripts(run_dir / "oracle")
    print(f"Running {len(tasks)} task(s) as {agent.label}; output in {run_dir}")
    results: list[TrialResult] = []
    with eval_server(run_dir, signin, scripts.folder, settings) as url:
        local = settings.workspace_backend == "local"
        trial = Trial(
            api_url=url,
            signin=signin,
            scripts=scripts,
            openrouter_key=settings.openrouter_api_key,
            workspaces_dir=eval_data_dir(run_dir) / "workspaces" if local else None,
        )
        for task in tasks:
            print(f"  {task.name} ...", end="", flush=True)
            result = run_trial(task, agent, trial, run_dir / task.name)
            print(f"\r{line(result)}")
            results.append(result)
    print(summary(results))
    write_json(run_dir / "summary.json", {"agent": agent.label, "results": [asdict(r) for r in results]})
    return results


def line(result: TrialResult) -> str:
    """One task's line in the report."""
    mark = {"passed": "PASS ", "failed": "FAIL ", "errored": "ERROR"}[result.outcome]
    detail = f"  {result.error}" if result.error else ""
    return f"  {mark} {result.task}  ({result.seconds:.0f}s, ${result.cost_usd:.4f}){detail}"


def summary(results: list[TrialResult]) -> str:
    """Passed out of run, per capability and in total, and what the run cost."""
    by_capability: dict[str, list[TrialResult]] = defaultdict(list)
    for result in results:
        by_capability[result.capability].append(result)
    lines = ["", "By capability:"]
    for capability, group in sorted(by_capability.items()):
        lines.append(f"  {capability}: {sum(r.outcome == 'passed' for r in group)}/{len(group)}")
    passed = sum(r.outcome == "passed" for r in results)
    errored = sum(r.outcome == "errored" for r in results)
    cost = sum(r.cost_usd for r in results)
    lines.append(f"Total: {passed}/{len(results)} passed, {errored} errored, ${cost:.4f}")
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
