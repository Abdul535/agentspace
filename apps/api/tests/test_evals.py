"""Evals (ADR-066): task folders, the oracle's scripted model, the runner's sign-in, rewards and waiting for quiet.

The whole runner against a real eval API is proven by running it: `agentspace-evals run --agent oracle` must pass
every task and `--agent nop` fail every one. These tests cover the parts with rules of their own.
"""

import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import anyio
import jwt
import pytest

from agentspace.ai.messages import TextContent, ToolCall, ToolResultMessage
from agentspace.ai.provider import AssistantEvent, Context, DoneEvent, ErrorEvent
from agentspace.ai.providers.fake import text_reply
from agentspace.auth import TokenVerifier
from agentspace.evals.api import EvalApi
from agentspace.evals.cli import run_trials
from agentspace.evals.grade import last_reply
from agentspace.evals.oracle import (
    ORACLE_MODEL,
    OracleError,
    OracleProvider,
    OracleReply,
    OracleScripts,
    memory_id,
    play,
    read_script,
    todo_id,
)
from agentspace.evals.runner import (
    QUIET_SECONDS,
    Trial,
    TrialError,
    TrialResult,
    checkout_database_url,
    cost_of,
    eval_database,
    failure_in,
    model_failure,
    read_reward,
    settle,
)
from agentspace.evals.signin import ISSUER_BASE, PublicKey, SignIn
from agentspace.evals.task import SINGLE_STEP, TaskError, find_tasks, load_task

CORE = Path(__file__).resolve().parents[1] / "evals" / "core"


# --- Task folders -------------------------------------------------------------------------------------------------


def write(folder: Path, files: dict[str, str]) -> Path:
    """Make a task folder from `{relative path: text}`."""
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return folder


ONE_STEP = {
    "task.toml": '[metadata]\ncapability = "files"\n',
    "instruction.md": "Write hours.md\n",
    "tests/test.py": "",
}

TWO_STEPS = {
    "task.toml": '[metadata]\ncapability = "approvals"\n[session]\napproval_mode = "ask"\n'
    '[[steps]]\nname = "ask"\n[[steps]]\nname = "allow"\naction = "allow"\n',
    "steps/ask/instruction.md": "Remember I like lists",
    "steps/ask/tests/test.py": "",
    "steps/ask/solution/oracle.json": "[]",
    "steps/allow/tests/test.py": "",
}


def test_every_shipped_task_loads_and_has_an_oracle_script() -> None:
    folders = find_tasks(CORE)
    assert folders, "evals/core has no tasks"
    for folder in folders:
        task = load_task(folder)
        for step in task.steps:
            assert step.oracle is not None, f"{task.name}/{step.name} has no solution/oracle.json"
            read_script(step.oracle)  # raises if the script is malformed


def test_a_task_without_steps_is_one_step_at_the_top(tmp_path: Path) -> None:
    task = load_task(write(tmp_path / "file-write-hours", ONE_STEP))
    assert task.capability == "files"
    assert task.approval_mode == "full"
    assert task.timeout_sec == 300
    (step,) = task.steps
    assert (step.name, step.message, step.action, step.oracle) == (SINGLE_STEP, "Write hours.md", None, None)


def test_steps_are_messages_or_approval_answers(tmp_path: Path) -> None:
    task = load_task(write(tmp_path / "memory-asks-first", TWO_STEPS))
    assert task.approval_mode == "ask"
    ask, allow = task.steps
    assert (ask.message, ask.action) == ("Remember I like lists", None)
    assert ask.oracle is not None
    assert (allow.message, allow.action) == (None, "allow")


def test_a_yes_step_sends_its_message_and_a_new_chat_step_says_so(tmp_path: Path) -> None:
    files = {
        "task.toml": '[metadata]\ncapability = "approvals"\n'
        '[[steps]]\nname = "ask"\n[[steps]]\nname = "yes"\naction = "yes"\nnew_chat = true\n',
        "steps/ask/instruction.md": "Delete old-plan.md",
        "steps/ask/tests/test.py": "",
        "steps/yes/instruction.md": "Yes, delete it.",
        "steps/yes/tests/test.py": "",
    }
    ask, yes = load_task(write(tmp_path / "delete-task", files)).steps
    assert (ask.action, ask.new_chat) == (None, False)
    assert (yes.message, yes.action, yes.new_chat) == ("Yes, delete it.", "yes", True)


def test_a_task_can_start_with_the_todo_server(tmp_path: Path) -> None:
    files = {"instruction.md": "Add milk", "tests/test.py": ""}
    metadata = '[metadata]\ncapability = "mcp"\n'
    with_it = write(tmp_path / "with-it", files | {"task.toml": metadata + "[setup]\ntodo_server = true\n"})
    without = write(tmp_path / "without", files | {"task.toml": metadata})
    assert (load_task(with_it).todo_server, load_task(without).todo_server) == (True, False)


AGENT = '[[group]]\nname = "{}"\ninstructions = "Be brief."\n'


def test_a_task_can_be_a_group_of_agents(tmp_path: Path) -> None:
    toml = '[metadata]\ncapability = "groups"\n' + AGENT.format("Ada") + 'tools = ["read"]\n' + AGENT.format("Linus")
    task = load_task(write(tmp_path / "group-task", ONE_STEP | {"task.toml": toml}))
    assert [(a.name, a.instructions, a.tools) for a in task.group] == [
        ("Ada", "Be brief.", ("read",)),
        ("Linus", "Be brief.", ()),
    ]


@pytest.mark.parametrize(
    ("toml", "error"),
    [
        (AGENT.format("Ada"), "2 to 6 agents"),
        (AGENT.format("Ada") + AGENT.format("Linus") + '[[steps]]\nname = "a"\nnew_chat = true\n', "new_chat"),
    ],
)
def test_a_group_task_that_cannot_run_is_refused(tmp_path: Path, toml: str, error: str) -> None:
    files = ONE_STEP | {"task.toml": '[metadata]\ncapability = "groups"\n' + toml}
    with pytest.raises(TaskError, match=error):
        load_task(write(tmp_path / "group-task", files))


def test_setup_workspace_files_are_read_with_their_paths(tmp_path: Path) -> None:
    files = {**ONE_STEP, "setup/workspace/old-plan.md": "old", "setup/workspace/plans/b.md": "b"}
    task = load_task(write(tmp_path / "seeded-task", files))
    assert task.workspace == (("old-plan.md", b"old"), ("plans/b.md", b"b"))
    assert load_task(write(tmp_path / "no-files", ONE_STEP)).workspace == ()


@pytest.mark.parametrize(
    ("files", "error"),
    [
        ({**ONE_STEP, "task.toml": '[metadata]\ncapabilty = "files"\n'}, "capabilty"),
        (
            {**ONE_STEP, "task.toml": '[metadata]\ncapability = "x"\n[[steps]]\nname = "main"\naction = "yes"\n'},
            "instruction.md",
        ),
        ({**ONE_STEP, "task.toml": "[metadata\n"}, "not valid TOML"),
        ({**ONE_STEP, "task.toml": '[metadata]\ncapability = "x"\n[agent]\ntimeout_sec = 0\n'}, "timeout_sec"),
        ({**ONE_STEP, "instruction.md": "  \n"}, "missing or empty"),
        ({"task.toml": ONE_STEP["task.toml"], "instruction.md": "hi"}, "every step has a grader"),
        ({**TWO_STEPS, "steps/allow/instruction.md": "yes"}, "sends no message"),
        (
            {**ONE_STEP, "task.toml": '[metadata]\ncapability = "x"\n[[steps]]\nname = "a"\n[[steps]]\nname = "a"\n'},
            "same name",
        ),
    ],
)
def test_a_broken_task_is_refused_with_its_file_and_problem(tmp_path: Path, files: dict[str, str], error: str) -> None:
    with pytest.raises(TaskError, match=error):
        load_task(write(tmp_path / "broken-task", files))


def test_setup_skills_are_read_as_the_users_own(tmp_path: Path) -> None:
    skill = "---\nname: meeting-notes\ndescription: Our notes format.\n---\n\nStart with DRAFT.\n"
    task = load_task(write(tmp_path / "skill-task", {**ONE_STEP, "setup/skills/meeting-notes/SKILL.md": skill}))
    assert [(s.name, s.description, s.body) for s in task.skills] == [
        ("meeting-notes", "Our notes format.", "Start with DRAFT.\n")
    ]
    assert load_task(write(tmp_path / "no-skills", ONE_STEP)).skills == ()
    # The one step of a one-step task shares the task's folder, but its skills are saved once, before it.
    assert task.steps[0].skills == ()


def test_a_steps_own_setup_skills_belong_to_that_step_only(tmp_path: Path) -> None:
    skill = "---\nname: meeting-notes\ndescription: Our notes format.\n---\n\nStart with DRAFT.\n"
    task = load_task(
        write(tmp_path / "mid-chat", {**TWO_STEPS, "steps/allow/setup/skills/meeting-notes/SKILL.md": skill})
    )
    ask, allow = task.steps
    assert task.skills == () and ask.skills == ()
    assert [(s.name, s.body) for s in allow.skills] == [("meeting-notes", "Start with DRAFT.\n")]


def test_a_steps_setup_memories_add_or_edit_a_memory(tmp_path: Path) -> None:
    lines = "Likes short answers.\n\nPrefers British English. => Prefers American English.\n"
    task = load_task(write(tmp_path / "mid-chat", {**TWO_STEPS, "steps/allow/setup/memories.txt": lines}))
    ask, allow = task.steps
    assert ask.memories == ()
    assert [(m.content, m.replaces) for m in allow.memories] == [
        ("Likes short answers.", None),
        ("Prefers American English.", "Prefers British English."),
    ]


def test_a_setup_memory_edit_with_one_side_empty_is_refused(tmp_path: Path) -> None:
    with pytest.raises(TaskError, match="both sides"):
        load_task(write(tmp_path / "mid-chat", {**TWO_STEPS, "steps/allow/setup/memories.txt": " => New text.\n"}))


def test_a_setup_skill_the_app_would_skip_is_refused(tmp_path: Path) -> None:
    broken = {**ONE_STEP, "setup/skills/notes/SKILL.md": "---\nname: notes\n---\nNo description.\n"}
    with pytest.raises(TaskError, match="no description"):
        load_task(write(tmp_path / "skill-task", broken))


def test_a_folder_without_task_toml_is_refused(tmp_path: Path) -> None:
    (tmp_path / "empty-task").mkdir()
    with pytest.raises(TaskError, match="missing"):
        load_task(tmp_path / "empty-task")


def test_evals_get_a_database_of_their_own_next_to_a_checkouts_own_database() -> None:
    host = "postgresql+asyncpg://postgres:pw@127.0.0.1:55322"
    assert eval_database(f"{host}/postgres") == "agentspace_evals"
    assert eval_database(f"{host}/agentspace_feat_x") == "agentspace_feat_x_evals"
    assert len(eval_database(f"{host}/{'a' * 63}")) == 63


def test_evals_use_the_database_pnpm_db_own_wrote_for_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENTSPACE_DATABASE_URL", raising=False)
    env = tmp_path / ".worktree.env"
    assert checkout_database_url("pg://h/postgres", env) == "pg://h/postgres"
    env.write_text("export API_PORT=8600\nexport AGENTSPACE_DATABASE_URL=pg://h/agentspace_feat_x\n")
    assert checkout_database_url("pg://h/postgres", env) == "pg://h/agentspace_feat_x"
    monkeypatch.setenv("AGENTSPACE_DATABASE_URL", "pg://h/set")
    assert checkout_database_url("pg://h/set", env) == "pg://h/set"


# --- The oracle's scripted model ----------------------------------------------------------------------------------


def tool_result(text: str) -> ToolResultMessage:
    """A `memory` tool result as the model reads it."""
    return ToolResultMessage(tool_call_id="c1", tool_name="memory", content=[TextContent(text=text)])


def test_memory_id_is_read_from_the_prompt_or_a_tool_result_newest_first() -> None:
    context = Context(
        system_prompt="<memory>\n- (about the user) Runs a bakery [id: old]\n- (about the user) Likes lists [id: l1]",
        messages=[tool_result("Saved to memory [id: new]: Runs operations at a Bakery chain.")],
    )
    assert memory_id("bakery", context) == "new"
    assert memory_id("lists", context) == "l1"


def test_a_placeholder_with_no_matching_memory_is_an_oracle_error() -> None:
    with pytest.raises(OracleError, match="mentions 'bakery'"):
        memory_id("bakery", Context(system_prompt="nothing here"))


def test_todo_id_is_the_newest_match_in_the_todo_servers_reply() -> None:
    old = tool_result('{"id":"a1","title":"Call the dentist","done":true}')
    new = tool_result('{"todos":[{"id":"b2","title":"Dentist at 9","done":false},{"id":"c3","title":"Milk"}]}')
    context = Context(system_prompt="", messages=[old, new])
    assert todo_id("dentist", context) == "b2"
    with pytest.raises(OracleError, match="mentions 'bakery'"):
        todo_id("bakery", context)


def test_play_fills_placeholders_and_makes_unique_call_ids() -> None:
    reply = OracleReply.model_validate(
        {"text": "Forgetting", "tool_calls": [{"name": "memory", "arguments": {"id": "{{memory_id:bakery}}"}}]}
    )
    message = play(reply, Context(system_prompt="- bakery [id: m1]"), call_number=3)
    assert message.stop_reason == "tool_use"
    text, call = message.content
    assert text == TextContent(text="Forgetting")
    assert call == ToolCall(id="oracle_3_0", name="memory", arguments={"id": "m1"})
    assert play(OracleReply(text="Done"), Context(), 4).stop_reason == "stop"


def test_scripts_pop_in_order_and_run_out(tmp_path: Path) -> None:
    scripts = OracleScripts(tmp_path)
    scripts.write("u1", [OracleReply(text="one"), OracleReply(text="two")])
    scripts.write("u2", [OracleReply(text="other user")])

    async def pops() -> list[tuple[OracleReply | None, int]]:
        return [await scripts.pop("u1") for _ in range(3)]

    first, second, empty = anyio.run(pops)
    assert (first[0], first[1]) == (OracleReply(text="one"), 0)
    assert (second[0], second[1]) == (OracleReply(text="two"), 1)
    assert empty == (None, 2)
    # Writing the next step's script keeps counting calls, so call ids stay unique in the chat.
    scripts.write("u1", [OracleReply(text="three")])
    assert anyio.run(scripts.pop, "u1") == (OracleReply(text="three"), 2)


class RealProvider:
    """Stands in for the user's OpenRouter provider."""

    name = "openrouter"

    async def stream(self, model: str, context: Context) -> AsyncIterator[AssistantEvent]:
        yield DoneEvent(message=text_reply(f"real {model}"))


async def last_event(provider: OracleProvider, model: str) -> AssistantEvent:
    """The final event of one model call."""
    events = [event async for event in provider.stream(model, Context())]
    return events[-1]


@pytest.mark.anyio
async def test_the_oracle_model_plays_the_script_and_others_go_to_the_real_provider(tmp_path: Path) -> None:
    scripts = OracleScripts(tmp_path)
    scripts.write("u1", [OracleReply(text="scripted")])
    provider = OracleProvider("openrouter", scripts, "u1", RealProvider())
    done = await last_event(provider, ORACLE_MODEL)
    assert isinstance(done, DoneEvent)
    assert done.message.content == [TextContent(text="scripted")]
    real = await last_event(provider, "anthropic/claude-haiku-5.5")
    assert isinstance(real, DoneEvent)
    assert real.message.content == [TextContent(text="real anthropic/claude-haiku-5.5")]


@pytest.mark.anyio
async def test_a_spent_script_or_missing_key_ends_the_call_with_an_error_not_a_raise(tmp_path: Path) -> None:
    provider = OracleProvider("openrouter", OracleScripts(tmp_path), "u1", real=None)
    spent = await last_event(provider, ORACLE_MODEL)
    assert isinstance(spent, ErrorEvent)
    assert spent.message.error_message == "No scripted reply left."
    no_key = await last_event(provider, "anthropic/claude-haiku-5.5")
    assert isinstance(no_key, ErrorEvent)
    assert "No openrouter key" in (no_key.message.error_message or "")


# --- The runner's sign-in -----------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_eval_api_accepts_the_runners_tokens_and_no_others() -> None:
    signin = SignIn()
    verifier = TokenVerifier(ISSUER_BASE, keys=PublicKey(signin.public_jwk()))
    user = await verifier.verify(signin.token("user-1"))
    assert user.id == "user-1"
    with pytest.raises(jwt.InvalidSignatureError):
        await verifier.verify(SignIn().token("user-1"))


# --- Rewards ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"saved": 1, "reward": 1}', {"saved": 1, "reward": 1}),
        ('{"saved": 0, "reward": 0}', {"saved": 0, "reward": 0}),
        ('{"saved": 1}', None),  # no reward key
        ('{"saved": 0.7, "reward": 1}', None),  # every value is 0 or 1
        ("[1]", None),
        ("not json", None),
    ],
)
def test_a_reward_file_counts_only_when_well_formed(tmp_path: Path, text: str, expected: dict[str, int] | None) -> None:
    path = tmp_path / "reward.json"
    path.write_text(text)
    assert read_reward(path) == expected


def test_a_missing_reward_file_counts_as_none(tmp_path: Path) -> None:
    assert read_reward(tmp_path / "reward.json") is None


# --- Waiting for the chat to settle -------------------------------------------------------------------------------


class Clock:
    """A clock that moves only when the runner sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class ChatApi:
    """The routes `settle` polls, answering from a script of states, one per poll (the last repeats)."""

    def __init__(self, states: list[dict[str, Any]]) -> None:
        self.states = states
        self.polls = 0
        self.answers: list[tuple[str, str]] = []

    def _state(self) -> dict[str, Any]:
        """The state of the current poll."""
        return self.states[min(self.polls - 1, len(self.states) - 1)]

    def session(self, session_id: str) -> dict[str, Any]:
        self.polls += 1
        state = self._state()
        return {"running": state.get("running", False), "awaiting_approval": "waiting" in state}

    def waiting_approval(self, session_id: str) -> dict[str, Any] | None:
        state = self._state()
        return {"tool_call_id": state["waiting"], "tool_name": "memory"} if "waiting" in state else None

    def running_tasks(self, session_id: str) -> int:
        return self._state().get("tasks", 0)

    def answer(self, session_id: str, tool_call_id: str, decision: str) -> None:
        self.answers.append((tool_call_id, decision))


def settle_on(api: ChatApi, timeout: float = 60, answer: Any = None, quiet: float = QUIET_SECONDS) -> tuple[str, float]:
    """Run `settle` on a fake chat and clock; what it returned and when."""
    clock = Clock()
    trial = Trial(api_url="", signin=SignIn(), scripts=cast(OracleScripts, None), openrouter_key=None)
    trial.clock, trial.sleep = (lambda: clock.now), clock.sleep
    return settle(cast(EvalApi, api), "s1", timeout, answer, trial, quiet), clock.now


def test_a_step_settles_only_after_the_chat_stays_quiet() -> None:
    # Running, then a quiet moment, then a background task, then quiet for good.
    api = ChatApi([{"running": True}, {}, {"tasks": 1}, {}])
    settled, at = settle_on(api)
    assert settled == "quiet"
    # The first quiet moment didn't count: the task restarted the wait at the 4th poll (t=3).
    assert at == 3 + QUIET_SECONDS


def test_with_no_quiet_window_a_step_settles_at_its_first_quiet_look() -> None:
    # `nop` steps: nobody acts, so the first quiet poll is final instead of waiting QUIET_SECONDS more.
    settled, at = settle_on(ChatApi([{"running": True}, {}]), quiet=0)
    assert settled == "quiet"
    assert at == 1


def test_a_step_settles_when_the_agent_asks_for_approval() -> None:
    settled, _ = settle_on(ChatApi([{"running": True}, {"running": True, "waiting": "c1"}]))
    assert settled == "waiting on memory"


def test_an_approval_step_answers_each_waiting_call_once_then_waits_for_quiet() -> None:
    waiting = {"running": True, "waiting": "c1"}
    api = ChatApi([waiting, waiting, {"running": True}, {"running": True, "waiting": "c2"}, {}])
    settled, _ = settle_on(api, answer="once")
    assert settled == "quiet"
    assert api.answers == [("c1", "once"), ("c2", "once")]


def test_a_chat_that_never_settles_errors_the_trial_at_its_timeout() -> None:
    with pytest.raises(TrialError, match="still busy after 30s"):
        settle_on(ChatApi([{"running": True}]), timeout=30)


# --- Running trials side by side ---------------------------------------------------------------------------------


def result_of(name: str) -> TrialResult:
    """A passed trial result for task `name`."""
    return TrialResult(task=name, capability="c", outcome="passed", steps=[])


def test_trials_run_side_by_side_and_come_back_in_task_order() -> None:
    tasks = [load_task(folder) for folder in find_tasks(CORE)[:3]]
    # Each trial waits until all three have started: run one at a time, the barrier would time out.
    started = threading.Barrier(len(tasks), timeout=10)
    finish_order = [tasks[2].name, tasks[0].name, tasks[1].name]
    turn = threading.Condition()
    reported: list[str] = []

    def run_one(task: Any) -> TrialResult:
        started.wait()
        with turn:
            # Finish in a different order from the tasks', so the results' order is the runner's doing. A trial ends
            # only once the one before it was reported: two ending together could be reported either way round.
            turn.wait_for(lambda: finish_order[len(reported)] == task.name, timeout=10)
        return result_of(task.name)

    def report(result: TrialResult) -> None:
        """Note the result and let the next trial end."""
        with turn:
            reported.append(result.task)
            turn.notify_all()

    results = run_trials(tasks, run_one, 3, report)
    assert reported == finish_order
    assert [result.task for result in results] == [task.name for task in tasks]


def test_one_job_runs_the_trials_in_order() -> None:
    tasks = [load_task(folder) for folder in find_tasks(CORE)[:3]]
    running = threading.Semaphore(1)

    def run_one(task: Any) -> TrialResult:
        assert running.acquire(blocking=False), "two trials ran at once"
        running.release()
        return result_of(task.name)

    reported: list[str] = []
    run_trials(tasks, run_one, 1, lambda result: reported.append(result.task))
    assert reported == [task.name for task in tasks]


def test_a_trial_that_breaks_stops_the_run_and_starts_no_queued_trial() -> None:
    tasks = [load_task(folder) for folder in find_tasks(CORE)[:4]]
    ran: list[str] = []
    release = threading.Event()

    def run_one(task: Any) -> TrialResult:
        ran.append(task.name)
        if task.name == tasks[0].name:
            raise RuntimeError("a bug in the runner")
        release.wait(10)  # the one worker stays busy, so the rest are still queued when the run stops
        return result_of(task.name)

    with pytest.raises(RuntimeError, match="a bug in the runner"):
        run_trials(tasks, run_one, 1, lambda result: None)
    release.set()
    assert set(ran) <= {tasks[0].name, tasks[1].name}


# --- Failures that aren't the agent's ----------------------------------------------------------------------------


def test_a_failed_model_call_is_reported_as_the_models_failure() -> None:
    out_of_credits = {"role": "assistant", "stop_reason": "error", "error_message": "Out of credits", "content": []}
    answered = {"role": "assistant", "stop_reason": "stop", "content": []}
    user = {"role": "user", "content": "hi"}
    assert model_failure([user, out_of_credits]) == "Out of credits"
    # Only the newest reply counts: a failure the auto-retry got past is history.
    assert model_failure([user, out_of_credits, answered]) is None
    assert model_failure([user]) is None


class GroupApi:
    """A group whose first member's model call failed, as `EvalApi` reads it."""

    def session(self, session_id: str) -> dict[str, Any]:
        """The group: one turn that cost money and failed, then one that answered."""
        failed = {"role": "member_turn", "outcome": "failed", "text": "", "cost": {"total": 0.25}}
        said = {"role": "member_turn", "outcome": "said", "text": "Hello", "cost": {"total": 0.5}}
        passed = {"role": "member_turn", "outcome": "passed", "text": "", "cost": {"total": 0.25}}
        members = [{"session_id": "ada"}, {"session_id": "linus"}]
        return {"messages": [{"role": "user", "content": "hi"}, failed, said, passed], "members": members}

    def transcript(self, session_id: str) -> list[dict[str, Any]]:
        """The members' own chats: Ada's call failed, Linus answered."""
        error = {"role": "assistant", "stop_reason": "error", "error_message": "Out of credits", "content": []}
        return [error if session_id == "ada" else {"role": "assistant", "stop_reason": "stop", "content": []}]


def test_a_groups_failures_cost_and_last_reply_come_from_its_members() -> None:
    api = cast(EvalApi, GroupApi())
    assert failure_in(api, "group") == "Out of credits"
    assert cost_of(api, "group") == 1.0
    assert last_reply(api.session("group")["messages"]) == "Hello"
