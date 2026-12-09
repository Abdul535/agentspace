"""Scale-in protection (ADR-038): a busy worker is protected, an idle one isn't, and ECS hears only changes."""

import asyncio
import json

import httpx
import pytest

from agentspace.scale_in import EcsAgent, ProtectionError, ScaleInGuard, from_environment

# TS: a module-level decorator for every test below; runs the `async def` tests on asyncio.
pytestmark = pytest.mark.anyio


class FakeAgent:
    """Records every protection call; fails the next ones while `failing` is set."""

    def __init__(self) -> None:
        self.calls: list[tuple[bool, int]] = []
        self.failing = False
        # Seconds each next call takes, in order; calls past the list are instant.
        self.delays: list[float] = []

    async def set_protection(self, enabled: bool, minutes: int) -> None:
        """Record the call, after its delay, unless failing."""
        await asyncio.sleep(self.delays.pop(0) if self.delays else 0)
        if self.failing:
            raise ProtectionError("throttled")
        self.calls.append((enabled, minutes))

    async def aclose(self) -> None:
        """Nothing to close."""


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def guard_for(agent: FakeAgent, busy: list[bool], clock: Clock) -> ScaleInGuard:
    """A guard whose "busy?" is `busy[0]`, so the test can flip it."""
    return ScaleInGuard(agent, lambda: busy[0], minutes=60, renew_seconds=900, clock=clock)


async def test_an_idle_worker_lifts_protection_once_and_a_busy_one_is_protected_once() -> None:
    agent, busy, clock = FakeAgent(), [False], Clock()
    guard = guard_for(agent, busy, clock)
    await guard.sync()
    await guard.sync()
    busy[0] = True
    await guard.sync()
    clock.now = 60
    await guard.sync()
    busy[0] = False
    await guard.sync()
    # One call per change, none for a sync that changes nothing.
    assert agent.calls == [(False, 60), (True, 60), (False, 60)]


async def test_a_worker_busy_for_long_renews_its_protection_before_it_expires() -> None:
    agent, busy, clock = FakeAgent(), [True], Clock()
    guard = guard_for(agent, busy, clock)
    await guard.sync()
    clock.now = 899
    await guard.sync()
    clock.now = 900
    await guard.sync()
    assert agent.calls == [(True, 60), (True, 60)]


async def test_a_failed_call_is_retried_on_the_next_sync(caplog: pytest.LogCaptureFixture) -> None:
    agent, busy, clock = FakeAgent(), [True], Clock()
    guard = guard_for(agent, busy, clock)
    agent.failing = True
    await guard.sync()
    assert "Setting scale-in protection to True failed: throttled" in caplog.text
    agent.failing = False
    await guard.sync()
    assert agent.calls == [(True, 60)]


async def test_a_lift_racing_a_protect_ends_protected_when_the_worker_is_busy() -> None:
    agent, busy, clock = FakeAgent(), [False], Clock()
    guard = guard_for(agent, busy, clock)
    # The lift is slow and the protect fast: unserialized, the lift would land last and leave a busy worker exposed.
    agent.delays = [0.05]
    # The idle tick starts lifting; a run is taken meanwhile and its sync waits for the lift to finish.
    lifting = asyncio.create_task(guard.sync())
    await asyncio.sleep(0.01)
    busy[0] = True
    await asyncio.gather(lifting, guard.sync())
    assert agent.calls[-1] == (True, 60)


async def test_the_ecs_agent_puts_the_state_and_raises_on_a_failure_answer() -> None:
    seen: list[httpx.Request] = []
    answers = [
        {"protection": {"ProtectionEnabled": True, "ExpirationDate": "2026-12-10T10:00:00Z", "TaskArn": "arn"}},
        {"failure": {"Arn": "arn", "Detail": None, "Reason": "TASK_NOT_VALID"}},
        {"error": {"Arn": "arn", "Code": "AccessDeniedException", "Message": "not allowed"}},
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=answers[len(seen) - 1])

    agent = EcsAgent("http://169.254.170.2/api/task", transport=httpx.MockTransport(answer))
    await agent.set_protection(True, 60)
    with pytest.raises(ProtectionError, match="TASK_NOT_VALID"):
        await agent.set_protection(False, 60)
    with pytest.raises(ProtectionError, match="AccessDeniedException"):
        await agent.set_protection(True, 60)
    await agent.aclose()

    assert seen[0].method == "PUT"
    assert seen[0].url == "http://169.254.170.2/api/task/task-protection/v1/state"
    assert json.loads(seen[0].content) == {"ProtectionEnabled": True, "ExpiresInMinutes": 60}
    # Lifting sends no expiry.
    assert json.loads(seen[1].content) == {"ProtectionEnabled": False}


def test_protection_outside_ecs_fails_at_start_rather_than_silently_never_protecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ECS_AGENT_URI", raising=False)
    assert from_environment(False, lambda: False) is None
    with pytest.raises(RuntimeError, match="ECS_AGENT_URI is not set"):
        from_environment(True, lambda: False)
