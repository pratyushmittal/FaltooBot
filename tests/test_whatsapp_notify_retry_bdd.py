import asyncio
from collections import defaultdict
from pathlib import Path
from typing import Any, cast

import pytest
from neonize.aioze.client import NewAClient
from pytest_bdd import given, scenarios, then, when

from faltoobot import notify_queue, sessions
from faltoobot.config import Config
from faltoobot.whatsapp import app as whatsapp_app
from faltoobot.whatsapp import runtime

scenarios("features/whatsapp_notify_retry.feature")


class _FlakyWhatsAppClient:
    def __init__(self) -> None:
        self.connected = False
        self.sent: list[str] = []

    async def send_chat_presence(self, *_args: object, **_kwargs: object) -> None:
        return None

    async def send_message(self, _chat: object, text: str, **_kwargs: object) -> None:
        if not self.connected:
            raise RuntimeError("failed to send message node: websocket not connected")
        self.sent.append(text)

    async def reply_message(self, text: str, _event: object, **_kwargs: object) -> None:
        self.sent.append(text)


def _config(tmp_path: Path) -> Config:
    home = tmp_path / "home"
    root = home / ".faltoobot"
    return Config(
        home=home,
        root=root,
        config_file=root / "config.toml",
        log_file=root / "faltoobot.log",
        sessions_dir=root / "sessions",
        session_db=root / "session.db",
        launch_agent=home / "Library" / "LaunchAgents" / "com.faltoobot.agent.plist",
        run_script=root / "run.sh",
        openai_api_key="test",
        openai_oauth="",
        openai_model="gpt-5.6-sol",
        openai_thinking="low",
        openai_fast=False,
        openai_transcription_model="gpt-4o-transcribe",
        allow_group_chats=set(),
        allowed_chats={"123@lid"},
        bot_name="Faltoo",
        browser_binary="",
    )


@pytest.fixture
def notify_ctx(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    config = _config(tmp_path)
    monkeypatch.setattr(sessions, "app_root", lambda: config.root)
    monkeypatch.setattr(notify_queue, "app_root", lambda: config.root)
    monkeypatch.setattr(sessions, "build_config", lambda: config)
    monkeypatch.setattr(whatsapp_app, "config", config)
    monkeypatch.setattr(whatsapp_app, "chat_locks", defaultdict(asyncio.Lock))
    monkeypatch.setattr(whatsapp_app, "pending_notification_chats", set())
    monkeypatch.setattr(whatsapp_app, "unsent_replies", {})
    monkeypatch.setattr(whatsapp_app, "notifications_stop", asyncio.Event())

    client = _FlakyWhatsAppClient()
    monkeypatch.setattr(whatsapp_app, "client", cast(NewAClient, client))

    connected = asyncio.Event()
    connected.set()
    monkeypatch.setattr(whatsapp_app, "whatsapp_connected", connected)

    return {
        "client": client,
        "connected": connected,
        "config": config,
        "llm_calls": 0,
        "seen_user_texts": [],
    }


@given("a queued WhatsApp notification while the network and socket are down")
def queued_notification_pre_answer_failure(
    notify_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = cast(_FlakyWhatsAppClient, notify_ctx["client"])

    async def fake_answer(session: sessions.Session) -> str:
        notify_ctx["llm_calls"] += 1
        if not client.connected:
            raise RuntimeError("network is unreachable")
        messages_json = await sessions.get_messages(session)
        notify_ctx["seen_user_texts"] = [
            str(m.get("content", ""))
            for m in messages_json["messages"]
            if m.get("role") == "user"
        ]
        messages_json["messages"].append(
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Consolidated reply"}],
            }
        )
        await sessions.set_messages(session, messages_json)
        return "Consolidated reply"

    monkeypatch.setattr(runtime, "get_answer", fake_answer)
    notify_queue.enqueue_notification(
        chat_key="123@lid",
        message="First alert",
        source="cron:test",
    )


@given(
    "a queued WhatsApp notification whose model reply succeeds while the socket is closed"
)
def queued_notification_post_answer_disconnect(
    notify_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_answer(session: sessions.Session) -> str:
        notify_ctx["llm_calls"] += 1
        messages_json = await sessions.get_messages(session)
        messages_json["messages"].append(
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Delivered reply"}],
            }
        )
        await sessions.set_messages(session, messages_json)
        return "Delivered reply"

    monkeypatch.setattr(runtime, "get_answer", fake_answer)
    notify_queue.enqueue_notification(
        chat_key="123@lid",
        message="Check server",
        source="cron:test",
    )


def _run_poller(
    notify_ctx: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    *,
    enqueue_second_before_reconnect: bool = False,
) -> None:
    client = cast(_FlakyWhatsAppClient, notify_ctx["client"])
    connected = cast(asyncio.Event, notify_ctx["connected"])
    orig_wait = whatsapp_app._wait_for_whatsapp_connection
    orig_deliver = whatsapp_app._deliver_chat_notifications

    async def fake_wait() -> bool:
        if not connected.is_set():
            notify_ctx["marked_disconnected"] = True
            if enqueue_second_before_reconnect:
                notify_queue.enqueue_notification(
                    chat_key="123@lid",
                    message="Second alert",
                    source="cron:test",
                )
            client.connected = True
            connected.set()
        return await orig_wait()

    async def tracked_deliver(chat_key: str) -> None:
        await orig_deliver(chat_key)
        whatsapp_app.notifications_stop.set()

    monkeypatch.setattr(whatsapp_app, "_wait_for_whatsapp_connection", fake_wait)
    monkeypatch.setattr(whatsapp_app, "_deliver_chat_notifications", tracked_deliver)
    monkeypatch.setattr(
        runtime,
        "keep_chat_typing",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )

    asyncio.run(whatsapp_app._start_polling_notifications())


@when(
    "the poller fails delivery, another notification arrives, and WhatsApp reconnects"
)
def run_poller_with_second_notification(
    notify_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_poller(notify_ctx, monkeypatch, enqueue_second_before_reconnect=True)


@when("the notification poller attempts delivery and then reconnects")
def run_poller_across_reconnect(
    notify_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_poller(notify_ctx, monkeypatch)


@then("WhatsApp was marked disconnected after the failed send")
def marked_disconnected(notify_ctx: dict[str, Any]) -> None:
    assert notify_ctx.get("marked_disconnected") is True


@then("both notifications are answered together in a single reply")
def both_notifications_batched(notify_ctx: dict[str, Any]) -> None:
    client = cast(_FlakyWhatsAppClient, notify_ctx["client"])
    assert client.sent == ["Consolidated reply"]
    assert ["First alert" in text for text in notify_ctx["seen_user_texts"]] == [
        True,
        False,
    ]
    assert ["Second alert" in text for text in notify_ctx["seen_user_texts"]] == [
        False,
        True,
    ]
    assert notify_queue.claim_notifications(lambda _item: True) == []
    assert not whatsapp_app.pending_notification_chats


@then("the reply is sent once without calling the model again")
def stashed_reply_sent_once(notify_ctx: dict[str, Any]) -> None:
    client = cast(_FlakyWhatsAppClient, notify_ctx["client"])
    assert client.sent == ["Delivered reply"]
    assert notify_ctx["llm_calls"] == 1
    assert notify_queue.claim_notifications(lambda _item: True) == []
    assert not whatsapp_app.unsent_replies
    assert not whatsapp_app.pending_notification_chats


@given("a chat has a pending notification waiting to be delivered")
def chat_has_pending_notification(notify_ctx: dict[str, Any]) -> None:
    whatsapp_app.pending_notification_chats.add("123@lid")
    notify_ctx["chat_key"] = "123@lid"


@when("a status slash command runs on that chat")
def run_status_slash_command(
    notify_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from neonize.utils.jid import build_jid

    client = cast(_FlakyWhatsAppClient, notify_ctx["client"])
    client.connected = True
    monkeypatch.setattr(
        runtime.group_approvals,
        "handle_command",
        lambda *_args, **_kwargs: asyncio.sleep(0, result=False),
    )
    jid = build_jid("123", "lid")
    empty_jid = build_jid("", "")
    event = SimpleNamespace(
        Info=SimpleNamespace(
            MessageSource=SimpleNamespace(
                Chat=jid,
                Sender=jid,
                SenderAlt=empty_jid,
                RecipientAlt=empty_jid,
                IsGroup=False,
            )
        )
    )
    turn: runtime.Turn = {
        "event": cast(Any, event),
        "chat": jid,
        "message_ids": [],
        "prompt": "/status",
        "quoted_message_text": "",
        "attachments": [],
        "audio": None,
    }
    asyncio.run(
        whatsapp_app._handle_debounce_timer(
            cast(NewAClient, client),
            chat_key="123@lid",
            turn=turn,
        )
    )


@then("the chat remains marked for pending notification delivery")
def chat_remains_pending(notify_ctx: dict[str, Any]) -> None:
    assert "123@lid" in whatsapp_app.pending_notification_chats
