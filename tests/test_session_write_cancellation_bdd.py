import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest
from pytest_bdd import given, scenarios, then, when

from faltoobot import sessions

scenarios("features/session_write_cancellation.feature")


@pytest.fixture
def cancel_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    root = tmp_path / ".faltoobot"
    monkeypatch.setattr(sessions, "app_root", lambda: root)
    session = sessions.get_session(chat_key="123@lid")
    return {"session": session}


@given("a session with a delayed first set_messages write")
def delayed_first_write(
    cancel_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_started = threading.Event()
    release_write = threading.Event()
    real_write_atomic = sessions.write_atomic
    first_call = True

    def slow_first_write(path: Path, value: Any) -> None:
        nonlocal first_call
        if first_call:
            first_call = False
            write_started.set()
            release_write.wait(timeout=5.0)
        real_write_atomic(path, value)

    monkeypatch.setattr(sessions, "write_atomic", slow_first_write)
    cancel_ctx["write_started"] = write_started
    cancel_ctx["release_write"] = release_write


@when("the first write task is cancelled and a newer turn writes after cancellation")
def cancel_and_write_newer_turn(cancel_ctx: dict[str, Any]) -> None:
    session: sessions.Session = cancel_ctx["session"]
    write_started: threading.Event = cancel_ctx["write_started"]
    release_write: threading.Event = cancel_ctx["release_write"]

    async def scenario() -> None:
        base = await sessions.get_messages(session)
        stale: sessions.MessagesJson = {
            **base,
            "messages": [{"role": "user", "content": "stale"}],
        }
        fresh: sessions.MessagesJson = {
            **base,
            "messages": [{"role": "user", "content": "fresh"}],
        }

        first_task = asyncio.create_task(sessions.set_messages(session, stale))
        while not write_started.is_set():
            await asyncio.sleep(0.005)

        first_task.cancel()
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, release_write.set)

        try:
            await first_task
        except asyncio.CancelledError:
            cancel_ctx["raised_cancelled"] = True
            cancel_ctx["released_before_unwind"] = release_write.is_set()
        else:
            cancel_ctx["raised_cancelled"] = False
            cancel_ctx["released_before_unwind"] = False

        # Simulate the next turn saving after cancellation cleared the caller's lock.
        await sessions.set_messages(session, fresh)
        # Wait past the delayed release so any leaked worker thread finishes overwriting.
        await asyncio.sleep(0.1)
        cancel_ctx["final_messages"] = (await sessions.get_messages(session))[
            "messages"
        ]

    asyncio.run(scenario())


@then("the cancelled task raises CancelledError only after its write completes")
def verify_cancelled_after_write(cancel_ctx: dict[str, Any]) -> None:
    assert cancel_ctx["raised_cancelled"] is True
    assert cancel_ctx["released_before_unwind"] is True


@then("messages.json preserves the newer turn")
def verify_newer_turn_preserved(cancel_ctx: dict[str, Any]) -> None:
    assert cancel_ctx["final_messages"] == [{"role": "user", "content": "fresh"}]
