"""Following a playbook in a run (ADR-057 §2, §3): the next step when the agent would stop, and each step's limits.

The plan lives in the transcript: the first `playbook_step` message of a start holds it, and every step's message
says which one it is. `Follower.resume` reads where a playbook stands from the messages alone, so a run, a resume
and the API's checks all agree with what the chat shows.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from agentspace.agent.hooks import BeforeToolCallContext, BeforeToolCallResult, FinishTurnContext, TurnDecision
from agentspace.agent.messages import AgentMessage, NoticeMessage, PlaybookStepMessage
from agentspace.agent.tool import Tool
from agentspace.ai.messages import AssistantMessage, UserMessage
from agentspace.playbooks.plan import PlanStep


def first_step(playbook_id: str, name: str, version: int, plan: list[PlanStep]) -> PlaybookStepMessage:
    """The message that starts a playbook: step 1, carrying the whole plan."""
    return _step_message(
        run=uuid.uuid4().hex,
        playbook_id=playbook_id,
        name=name,
        version=version,
        plan=plan,
        index=0,
        with_plan=True,
    )


def _step_message(
    *, run: str, playbook_id: str, name: str, version: int, plan: list[PlanStep], index: int, with_plan: bool
) -> PlaybookStepMessage:
    """Step `index` of `plan` as a transcript message."""
    step = plan[index]
    return PlaybookStepMessage(
        run=run,
        playbook_id=playbook_id,
        playbook=name,
        version=version,
        index=index,
        total=len(plan),
        title=step.title,
        prompt=step.prompt,
        tools=step.tools,
        source=step.source,
        plan=[s.model_dump() for s in plan] if with_plan else None,
    )


@dataclass
class Follower:
    """Where one playbook stands in a run, and the loop hooks that keep the run on its steps."""

    first: PlaybookStepMessage
    """Step 1's message, which holds the plan."""
    current: PlaybookStepMessage
    """The step sent last."""
    answered: bool
    """Whether the current step got a reply that ended well: the next step can be sent."""
    max_turns: int
    """Turns each step may use."""
    ran_out: bool = False
    """Set when a step used all its turns; the run then ends with a notice."""
    turns: int = field(default=0)
    """Turns the current step has used in this run."""

    @property
    def plan(self) -> list[PlanStep]:
        """The run's steps, from the first step's message."""
        return [PlanStep.model_validate(s) for s in self.first.plan or []]

    @property
    def has_next(self) -> bool:
        """Whether a step comes after the current one."""
        return self.current.index + 1 < self.current.total

    @classmethod
    def resume(cls, messages: Sequence[AgentMessage], max_turns: int) -> "Follower | None":
        """The playbook the transcript is in the middle of, or None when there is none to follow.

        None when there is no step, when the user wrote a message after the last one (they moved on), or when
        the first step's message (the plan) can't be found.
        """
        last = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], PlaybookStepMessage)), None)
        if last is None:
            return None
        current = messages[last]
        assert isinstance(current, PlaybookStepMessage)  # narrows for the type checker
        after = messages[last + 1 :]
        if any(isinstance(m, UserMessage) for m in after):
            return None
        first = next(
            (
                m
                for m in messages[: last + 1]
                if isinstance(m, PlaybookStepMessage) and m.run == current.run and m.index == 0
            ),
            None,
        )
        if first is None or not first.plan:
            return None
        replies = [m for m in after if isinstance(m, AssistantMessage)]
        answered = (
            bool(replies) and replies[-1].stop_reason not in ("error", "aborted") and not replies[-1].tool_calls()
        )
        return cls(first=first, current=current, answered=answered, max_turns=max_turns)

    @property
    def finished(self) -> bool:
        """The last step was answered: nothing is left to do."""
        return self.answered and not self.has_next

    def next_step(self) -> PlaybookStepMessage:
        """The message for the step after the current one, made current; the caller checks `has_next` first."""
        self.current = _step_message(
            run=self.first.run,
            playbook_id=self.first.playbook_id,
            name=self.first.playbook,
            version=self.first.version,
            plan=self.plan,
            index=self.current.index + 1,
            with_plan=False,
        )
        self.turns = 0
        self.answered = False
        return self.current

    def follow_ups(self, taken: list[AgentMessage]) -> list[AgentMessage]:
        """What the loop gets when it would stop: the user's queued messages first, else the next step, else none."""
        if taken or self.ran_out or not self.has_next:
            return taken
        return [self.next_step()]

    def offered(self, tools: Sequence[Tool]) -> list[Tool]:
        """The tools the current step may use."""
        allowed = self.current.tools
        return list(tools) if allowed is None else [t for t in tools if t.name in allowed]

    async def before_tool_call(self, ctx: BeforeToolCallContext) -> BeforeToolCallResult | None:
        """Refuse a tool the current step didn't allow, with a reason the model reads."""
        allowed = self.current.tools
        if allowed is None or ctx.tool_call.name in allowed:
            return None
        names = ", ".join(allowed) or "none"
        return BeforeToolCallResult(
            block=True,
            reason=f"This playbook step can't use {ctx.tool_call.name}. Its tools are: {names}.",
        )

    async def finish_turn(self, ctx: FinishTurnContext) -> TurnDecision | None:
        """End the run once a step has used all its turns, so one step can't spend the whole run."""
        self.turns += 1
        if self.turns >= self.max_turns and ctx.message.tool_calls():
            self.ran_out = True
            return "end"
        return None

    def out_of_turns_notice(self) -> NoticeMessage:
        """The chat's note when a step used all its turns."""
        step = self.current
        return NoticeMessage(
            text=f"Step {step.index + 1} of {step.total} ({step.title}) used all {self.max_turns} of its turns, "
            "so the playbook stopped. Press Resume to give it more."
        )
