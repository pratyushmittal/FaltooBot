import asyncio
import ctypes
import json
import os
from collections import defaultdict
from importlib.metadata import version as package_version
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from pytest_bdd import given, parsers, scenarios, then, when
from neonize.aioze.client import NewAClient
from neonize.aioze.events import MessageEv
from neonize.proto import Neonize_pb2
from neonize.proto.waCommon.WACommon_pb2 import MessageKey
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import (
    AlbumMessage,
    AudioMessage,
    ContextInfo,
    ExtendedTextMessage,
    ImageMessage,
    InteractiveResponseMessage,
    Message,
    MessageAssociation,
    MessageContextInfo,
)
from neonize.utils.enum import ChatPresence, ChatPresenceMedia
from neonize.utils.jid import Jid2String, build_jid
from PIL import Image

from faltoobot.config import (
    Config,
    default_config,
    normalize_chat,
    render_config,
)
from faltoobot import sessions
from faltoobot.sessions import get_messages, get_session, set_messages
from faltoobot.whatsapp import app as whatsapp_app
from faltoobot.whatsapp import audio, inspect, runtime
from faltoobot.whatsapp.allowlist import matches_allowed_chats
from faltoobot.whatsapp.runtime import keep_chat_typing, source_chat_ids

scenarios("features/whatsapp_stop.feature")


def test_neonize_send_response_preserves_nul_bytes() -> None:
    from neonize._binder import Bytes

    response = Neonize_pb2.SendMessageReturnFunction(Error="")
    response.SendResponse.SetInParent()
    payload = response.SerializePartialToString()
    raw = ctypes.create_string_buffer(payload)
    buffer = Bytes(ctypes.cast(raw, ctypes.c_void_p), len(payload))

    assert (
        Neonize_pb2.SendMessageReturnFunction.FromString(buffer.get_bytes()) == response
    )


def make_config(
    tmp_path: Path,
    *,
    allowed_chats: set[str],
    allow_group_chats: set[str] | None = None,
) -> Config:
    home = tmp_path / "home"
    root = home / ".faltoobot"
    return Config(
        home=home,
        root=root,
        config_file=root / "config.toml",
        log_file=root / "faltoobot.log",
        sessions_dir=root / "sessions",
        session_db=root / "session.db",
        launch_agent=root / "launch-agent.plist",
        run_script=root / "run.sh",
        openai_api_key="",
        openai_oauth="",
        openai_model="gpt-5.4",
        openai_thinking="high",
        openai_fast=False,
        openai_transcription_model="gpt-4o-transcribe",
        allow_group_chats=set() if allow_group_chats is None else allow_group_chats,
        allowed_chats=allowed_chats,
        bot_name="Faltoo",
        browser_binary="",
    )


def jid(user: str, server: str) -> Neonize_pb2.JID:
    return Neonize_pb2.JID(User=user, Server=server)


def fake_event(
    *, message_id: str = "msg-1", text: str = "", audio_seconds: int = 0
) -> MessageEv:
    source = Neonize_pb2.MessageSource(
        Chat=jid("15555555555555", "lid"),
        Sender=jid("15555555555555", "lid"),
    )
    message = Message(conversation=text)
    if audio_seconds:
        message.audioMessage.CopyFrom(
            AudioMessage(mimetype="audio/ogg", seconds=audio_seconds, PTT=True)
        )
    return cast(
        MessageEv,
        SimpleNamespace(
            Message=message,
            Info=SimpleNamespace(MessageSource=source, ID=message_id),
        ),
    )


def fake_direct_event(
    *,
    message_id: str = "direct-1",
    text: str = "",
    sender_phone: str = "15555550123",
) -> MessageEv:
    source = Neonize_pb2.MessageSource(
        Chat=jid(sender_phone, "s.whatsapp.net"),
        Sender=jid(sender_phone, "s.whatsapp.net"),
    )
    return cast(
        MessageEv,
        SimpleNamespace(
            Message=Message(conversation=text),
            Info=SimpleNamespace(MessageSource=source, ID=message_id),
        ),
    )


def turn_for_event(event: MessageEv, prompt: str | None = None) -> runtime.Turn:
    return {
        "event": event,
        "chat": event.Info.MessageSource.Chat,
        "message_ids": [event.Info.ID],
        "prompt": prompt if prompt is not None else event.Message.conversation,
        "quoted_message_text": "",
        "attachments": [],
        "audio": None,
    }


def fake_group_event(  # noqa: PLR0913
    *,
    message_id: str = "group-1",
    text: str = "hi",
    sender_phone: str = "15555550123",
    mentioned_jids: list[str] | None = None,
    reply: tuple[str, str] | None = None,
) -> MessageEv:
    source = Neonize_pb2.MessageSource(
        Chat=jid("120363000000000000", "g.us"),
        Sender=jid("15555555555555", "lid"),
        SenderAlt=jid(sender_phone, "s.whatsapp.net"),
        IsGroup=True,
    )
    message = Message()
    if mentioned_jids or reply:
        context_info = ContextInfo(mentionedJID=list(mentioned_jids or []))
        if reply:
            participant, quoted_text = reply
            context_info.participant = participant
            context_info.remoteJID = "120363000000000000@g.us"
            context_info.quotedMessage.CopyFrom(Message(conversation=quoted_text))
        message.extendedTextMessage.CopyFrom(
            ExtendedTextMessage(
                text=text,
                contextInfo=context_info,
            )
        )
    else:
        message.conversation = text
    return cast(
        MessageEv,
        SimpleNamespace(
            Message=message,
            Info=SimpleNamespace(MessageSource=source, ID=message_id),
        ),
    )


def fake_image_event(*, message_id: str = "img-1", caption: str = "") -> MessageEv:
    source = Neonize_pb2.MessageSource(
        Chat=jid("15555555555555", "lid"),
        Sender=jid("15555555555555", "lid"),
    )
    message = Message()
    message.imageMessage.CopyFrom(ImageMessage(mimetype="image/png", caption=caption))
    return cast(
        MessageEv,
        SimpleNamespace(
            Message=message,
            Info=SimpleNamespace(MessageSource=source, ID=message_id),
        ),
    )


def fake_album_event(*, message_id: str = "album-1", images: int = 2) -> MessageEv:
    source = Neonize_pb2.MessageSource(
        Chat=jid("15555555555555", "lid"),
        Sender=jid("15555555555555", "lid"),
    )
    message = Message()
    message.albumMessage.CopyFrom(AlbumMessage(expectedImageCount=images))
    return cast(
        MessageEv,
        SimpleNamespace(
            Message=message,
            Info=SimpleNamespace(MessageSource=source, ID=message_id),
        ),
    )


def _quoted_context(quoted_text: str) -> ContextInfo:
    return ContextInfo(
        stanzaID="quoted-1",
        participant="15555555555555@lid",
        remoteJID="15555555555555@lid",
        quotedMessage=Message(conversation=quoted_text),
    )


def fake_reply_text_event(
    *,
    message_id: str = "reply-1",
    text: str,
    quoted_text: str,
) -> MessageEv:
    source = Neonize_pb2.MessageSource(
        Chat=jid("15555555555555", "lid"),
        Sender=jid("15555555555555", "lid"),
    )
    message = Message()
    message.extendedTextMessage.CopyFrom(
        ExtendedTextMessage(text=text, contextInfo=_quoted_context(quoted_text))
    )
    return cast(
        MessageEv,
        SimpleNamespace(
            Message=message,
            Info=SimpleNamespace(MessageSource=source, ID=message_id),
        ),
    )


def fake_reply_audio_event(
    *,
    message_id: str = "voice-reply-1",
    quoted_text: str,
    audio_seconds: int = 7,
) -> MessageEv:
    source = Neonize_pb2.MessageSource(
        Chat=jid("15555555555555", "lid"),
        Sender=jid("15555555555555", "lid"),
    )
    message = Message()
    message.audioMessage.CopyFrom(
        AudioMessage(
            mimetype="audio/ogg",
            seconds=audio_seconds,
            PTT=True,
            contextInfo=_quoted_context(quoted_text),
        )
    )
    return cast(
        MessageEv,
        SimpleNamespace(
            Message=message,
            Info=SimpleNamespace(MessageSource=source, ID=message_id),
        ),
    )


def fake_album_child_event(
    *,
    message_id: str,
    parent_id: str,
    caption: str = "",
) -> MessageEv:
    source = Neonize_pb2.MessageSource(
        Chat=jid("15555555555555", "lid"),
        Sender=jid("15555555555555", "lid"),
    )
    message = Message()
    message.imageMessage.CopyFrom(ImageMessage(mimetype="image/png", caption=caption))
    message.messageContextInfo.CopyFrom(
        MessageContextInfo(
            messageAssociation=MessageAssociation(
                associationType=MessageAssociation.MEDIA_ALBUM,
                parentMessageKey=MessageKey(
                    remoteJID="15555555555555@lid",
                    fromMe=True,
                    ID=parent_id,
                ),
            )
        )
    )
    return cast(
        MessageEv,
        SimpleNamespace(
            Message=message,
            Info=SimpleNamespace(MessageSource=source, ID=message_id),
        ),
    )


class FakePresenceClient:
    def __init__(self, audio_bytes: bytes = b"voice-note", group_size: int = 3) -> None:
        self.audio_bytes = audio_bytes
        self.group_size = group_size
        self.calls: list[tuple[str, str]] = []
        self.replies: list[str] = []
        self.reply_ids: list[str] = []
        self.reply_mentions_are_lids: list[bool] = []
        self.sent_messages: list[str] = []
        self.sent_interactive_messages: list[Message] = []
        self.sent_message_chats: list[str] = []
        self.sent_images: list[dict[str, object | None]] = []
        self.sent_documents: list[dict[str, object | None]] = []
        self.downloads = 0
        self.get_me_calls = 0

    async def get_me(self) -> Neonize_pb2.Device:
        self.get_me_calls += 1
        return Neonize_pb2.Device(
            JID=jid("15555550999", "s.whatsapp.net"),
            LID=jid("15555550999", "lid"),
        )

    async def get_group_info(self, group: Neonize_pb2.JID) -> Neonize_pb2.GroupInfo:
        info = Neonize_pb2.GroupInfo(JID=group)
        info.GroupName.Name = "Engineering"
        for index in range(self.group_size):
            info.Participants.append(
                Neonize_pb2.GroupParticipant(
                    JID=jid(f"1555555000{index}", "s.whatsapp.net")
                )
            )
        return info

    async def send_chat_presence(
        self,
        jid: Neonize_pb2.JID,
        state: ChatPresence,
        media: ChatPresenceMedia,
    ) -> str:
        self.calls.append((state.name, media.name))
        return "ok"

    async def reply_message(
        self,
        text: str,
        event: object,
        *,
        mentions_are_lids: bool = False,
        **_: object,
    ) -> str:
        self.replies.append(text)
        self.reply_ids.append(str(getattr(getattr(event, "Info", None), "ID", "")))
        self.reply_mentions_are_lids.append(mentions_are_lids)
        return "ok"

    async def send_message(self, chat: Neonize_pb2.JID, text: str, **_: object) -> str:
        self.sent_message_chats.append(Jid2String(chat))
        self.sent_messages.append(text)
        return "ok"

    async def send_interactive_message(
        self, chat: Neonize_pb2.JID, message: Any
    ) -> str:
        self.sent_message_chats.append(Jid2String(chat))
        self.sent_interactive_messages.append(await message.prepare_asend(self))
        return "ok"

    async def build_reply_message(
        self, message: str, quoted: MessageEv, **_: object
    ) -> Message:
        return Message(
            extendedTextMessage=ExtendedTextMessage(
                contextInfo=ContextInfo(
                    stanzaID=quoted.Info.ID,
                    quotedMessage=quoted.Message,
                )
            )
        )

    async def send_image(
        self,
        chat: Neonize_pb2.JID,
        file: str | bytes,
        caption: str | None = None,
        quoted: object | None = None,
        **_: object,
    ) -> str:
        self.sent_images.append(
            {"file": str(file), "caption": caption, "quoted": quoted}
        )
        return "ok"

    async def send_document(  # noqa: PLR0913
        self,
        chat: Neonize_pb2.JID,
        file: str | bytes,
        caption: str | None = None,
        filename: str | None = None,
        mimetype: str | None = None,
        quoted: object | None = None,
        **_: object,
    ) -> str:
        self.sent_documents.append(
            {
                "file": str(file),
                "caption": caption,
                "filename": filename,
                "mimetype": mimetype,
                "quoted": quoted,
            }
        )
        return "ok"

    async def download_any(self, message: Message, path: str | None = None) -> bytes:
        self.downloads += 1
        return self.audio_bytes


async def handle_message(
    client: NewAClient,
    event: MessageEv,
    *,
    config: Config,
    chat_locks: dict[str, asyncio.Lock] | None = None,
    pending_albums: dict[str, runtime.PendingAlbum] | None = None,
) -> None:
    chat_locks = defaultdict(asyncio.Lock) if chat_locks is None else chat_locks
    source = event.Info.MessageSource
    chat_jid = Jid2String(source.Chat)
    session = get_session(chat_key=normalize_chat(chat_jid))
    async with chat_locks[chat_jid]:
        turn = await runtime.get_turn_locked(
            client,
            event,
            config=config,
            session=session,
            pending_albums=pending_albums,
        )
        if turn is None:
            return
        stored = bool(
            runtime.get_slash_command(turn["prompt"])
        ) or await sessions.append_user_turn(
            session,
            question=turn["prompt"],
            attachments=turn["attachments"] or None,
            message_ids=turn["message_ids"],
        )
        if stored and await runtime.should_reply_now(client, turn["event"]):
            await runtime.process_turn_locked(client, session, config=config, turn=turn)


def png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (4, 3), color="red").save(buffer, format="PNG")
    return buffer.getvalue()


def recording_append_user_turn(calls: list[dict[str, Any]]):
    async def fake_append_user_turn(
        session,
        *,
        question: str,
        attachments: list[Path] | None = None,
        message_ids: list[str] | tuple[str, ...] = (),
    ) -> bool:
        messages_json = get_messages(session)
        messages_json["messages"].append(
            {
                "type": "message",
                "role": "user",
                "content": question,
            }
        )
        messages_json["message_ids"].extend(message_ids)
        set_messages(session, messages_json)
        calls.append({"question": question, "attachments": list(attachments or [])})
        return True

    return fake_append_user_turn


def test_sender_id_prefers_primary_sender_for_mention_linkage() -> None:
    event = SimpleNamespace(
        Info=SimpleNamespace(
            MessageSource=Neonize_pb2.MessageSource(
                Sender=jid("15555555555555", "lid"),
                SenderAlt=jid("15555550123", "s.whatsapp.net"),
            )
        )
    )

    assert runtime._sender_id(cast(MessageEv, event)) == "15555555555555"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            Neonize_pb2.MessageSource(
                Chat=jid("15555555555555", "lid"),
                Sender=jid("15555555555555", "lid"),
                SenderAlt=jid("15555550123", "s.whatsapp.net"),
            ),
            {"15555555555555@lid", "15555550123@s.whatsapp.net"},
        ),
        (
            Neonize_pb2.MessageSource(
                Chat=jid("55555555555555", "lid"),
                Sender=jid("55555555555555:4", "lid"),
                SenderAlt=jid("15555550123:4", "s.whatsapp.net"),
            ),
            {"55555555555555@lid", "15555550123@s.whatsapp.net"},
        ),
    ],
)
def test_source_chat_ids_normalize_whatsapp_ids(
    source: Neonize_pb2.MessageSource, expected: set[str]
) -> None:
    assert source_chat_ids(source) == expected


@pytest.mark.parametrize(
    ("source", "allowed_chats", "expected"),
    [
        (
            Neonize_pb2.MessageSource(
                Chat=jid("15555555555555", "lid"),
                Sender=jid("15555555555555", "lid"),
                SenderAlt=jid("15555550123", "s.whatsapp.net"),
            ),
            {"15555550123@s.whatsapp.net"},
            True,
        ),
        (
            Neonize_pb2.MessageSource(
                Chat=jid("120363000000000000", "g.us"),
                Sender=jid("15555555555555", "lid"),
                SenderAlt=jid("15555550123", "s.whatsapp.net"),
                IsGroup=True,
            ),
            {"15555550123@s.whatsapp.net"},
            True,
        ),
        (
            Neonize_pb2.MessageSource(
                Chat=jid("919838502343", "s.whatsapp.net"),
                Sender=jid("919838502343", "s.whatsapp.net"),
            ),
            {"9838502343@s.whatsapp.net"},
            True,
        ),
        (
            Neonize_pb2.MessageSource(
                Chat=jid("919838502343", "s.whatsapp.net"),
                Sender=jid("919838502343", "s.whatsapp.net"),
            ),
            set(),
            False,
        ),
        (
            Neonize_pb2.MessageSource(
                Chat=jid("919838502343", "s.whatsapp.net"),
                Sender=jid("919838502343", "s.whatsapp.net"),
            ),
            {"2343@s.whatsapp.net"},
            False,
        ),
    ],
)
def test_matches_allowed_chats(
    source: Neonize_pb2.MessageSource,
    allowed_chats: set[str],
    expected: bool,
) -> None:
    assert (
        matches_allowed_chats(allowed_chats, runtime.source_chat_ids(source))
        is expected
    )


def _write_bot_allowlist_config(
    config: Config,
    *,
    group: str = "120363046573411792@g.us",
    direct: str = "919838502343@s.whatsapp.net",
) -> None:
    data = default_config()
    data["bot"]["allow_group_chats"] = [group]
    data["bot"]["allowed_chats"] = [direct]
    config.config_file.parent.mkdir(parents=True, exist_ok=True)
    config.config_file.write_text(render_config(data), encoding="utf-8")


def test_refresh_bot_allowlists_reads_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, allowed_chats=set())
    _write_bot_allowlist_config(config)
    monkeypatch.setattr(whatsapp_app, "config", config)

    whatsapp_app._refresh_bot_allowlists()

    assert config.allow_group_chats == {"120363046573411792@g.us"}
    assert config.allowed_chats == {"919838502343@s.whatsapp.net"}


def test_refresh_bot_allowlists_reloads_changed_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, allowed_chats=set())
    _write_bot_allowlist_config(config)
    monkeypatch.setattr(whatsapp_app, "config", config)

    whatsapp_app._refresh_bot_allowlists()
    _write_bot_allowlist_config(
        config,
        group="120363046573411793@g.us",
        direct="919838502344@s.whatsapp.net",
    )
    stat = config.config_file.stat()
    os.utime(config.config_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    whatsapp_app._refresh_bot_allowlists()

    assert config.allow_group_chats == {"120363046573411793@g.us"}
    assert config.allowed_chats == {"919838502344@s.whatsapp.net"}


def test_refresh_bot_allowlists_skips_unchanged_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, allowed_chats=set())
    _write_bot_allowlist_config(config)
    calls = 0
    original_load_toml = whatsapp_app.load_toml

    def counted_load_toml(path: Path) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return original_load_toml(path)

    monkeypatch.setattr(whatsapp_app, "config", config)
    monkeypatch.setattr(whatsapp_app, "load_toml", counted_load_toml)

    whatsapp_app._refresh_bot_allowlists()
    whatsapp_app._refresh_bot_allowlists()

    assert calls == 1


def test_empty_group_allowlist_blocks_group_messages() -> None:
    source = Neonize_pb2.MessageSource(
        Chat=jid("120363000000000000", "g.us"),
        Sender=jid("15555555555555", "lid"),
        SenderAlt=jid("15555550123", "s.whatsapp.net"),
        IsGroup=True,
    )

    assert (
        bool(set()) and matches_allowed_chats(set(), runtime.source_chat_ids(source))
    ) is False


@pytest.mark.anyio
async def test_get_turn_locked_uses_group_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats={"19999999999@s.whatsapp.net"},
        allow_group_chats={"120363000000000000@g.us"},
    )
    session = get_session(chat_key="120363000000000000@g.us")

    allowed_turn = await runtime.get_turn_locked(
        cast(NewAClient, FakePresenceClient()),
        fake_group_event(
            sender_phone="15555550123",
            mentioned_jids=["15555550999@s.whatsapp.net"],
        ),
        config=config,
        session=session,
    )
    other_sender_turn = await runtime.get_turn_locked(
        cast(NewAClient, FakePresenceClient()),
        fake_group_event(message_id="group-2", sender_phone="16666660123"),
        config=config,
        session=session,
    )

    assert allowed_turn is not None
    assert allowed_turn["prompt"] == "[from 15555555555555] hi"
    assert other_sender_turn is not None
    assert other_sender_turn["prompt"] == "[from 15555555555555] hi"


def test_should_store_event_ignores_group_when_group_jid_not_allowlisted(
    tmp_path: Path,
) -> None:
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"15555550123@s.whatsapp.net", "19999999999@g.us"},
    )
    allowed = runtime.should_store_event(
        fake_group_event(sender_phone="15555550123", text="hello group"),
        config=config,
    )

    assert allowed is False


@pytest.mark.anyio
async def test_get_turn_locked_stores_group_messages_without_bot_mention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    session = get_session(chat_key="120363000000000000@g.us")

    turn = await runtime.get_turn_locked(
        cast(NewAClient, FakePresenceClient()),
        fake_group_event(sender_phone="15555550123", text="hello group"),
        config=config,
        session=session,
    )

    assert turn is not None
    assert turn["prompt"] == "[from 15555555555555] hello group"


@pytest.mark.anyio
async def test_get_turn_locked_allows_group_messages_when_bot_lid_is_mentioned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    session = get_session(chat_key="120363000000000000@g.us")
    client = FakePresenceClient()

    turn = await runtime.get_turn_locked(
        cast(NewAClient, client),
        fake_group_event(
            sender_phone="15555550123",
            text="hi @faltoo",
            mentioned_jids=["15555550999@lid"],
        ),
        config=config,
        session=session,
    )

    assert turn is not None
    assert turn["prompt"] == "[from 15555555555555] hi @faltoo"


@pytest.mark.anyio
async def test_two_person_group_messages_auto_trigger_without_mention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    client = FakePresenceClient(group_size=2)

    async def fake_get_answer(session, **_: object) -> str:
        messages = get_messages(session)["messages"]
        assert messages[-1]["content"] == "[from 15555555555555] hello bot"
        return "Done"

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await handle_message(
        cast(NewAClient, client),
        fake_group_event(sender_phone="15555550123", text="hello bot"),
        config=config,
    )

    assert client.replies == ["Done"]


@pytest.mark.anyio
async def test_group_follow_up_mention_sees_other_sender_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    client = FakePresenceClient()
    seen: list[list[str]] = []

    async def fake_get_answer(session, **_: object) -> str:
        messages = get_messages(session)["messages"]
        seen.append(
            [
                str(message["content"])
                for message in messages
                if message["role"] == "user"
            ]
        )
        return "Done"

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await handle_message(
        cast(NewAClient, client),
        fake_group_event(
            sender_phone="16666660123", text="The production deploy is stuck"
        ),
        config=config,
    )
    await handle_message(
        cast(NewAClient, client),
        fake_group_event(
            message_id="group-2",
            sender_phone="15555550123",
            text="@faltoo what should we check?",
            mentioned_jids=["15555550999@s.whatsapp.net"],
        ),
        config=config,
    )

    assert client.replies == ["Done"]
    assert seen == [
        [
            "[from 15555555555555] The production deploy is stuck",
            "[from 15555555555555] @faltoo what should we check?",
        ]
    ]


@pytest.mark.anyio
async def test_group_follow_up_mention_sees_earlier_unmentioned_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    client = FakePresenceClient()
    seen: list[list[str]] = []

    async def fake_get_answer(session, **_: object) -> str:
        messages = get_messages(session)["messages"]
        seen.append(
            [
                str(message["content"])
                for message in messages
                if message["role"] == "user"
            ]
        )
        return "Done"

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await handle_message(
        cast(NewAClient, client),
        fake_group_event(
            sender_phone="15555550123", text="We need to order milk today"
        ),
        config=config,
    )
    await handle_message(
        cast(NewAClient, client),
        fake_group_event(
            message_id="group-2",
            sender_phone="15555550123",
            text="@faltoo find the best way to do this",
            mentioned_jids=["15555550999@s.whatsapp.net"],
        ),
        config=config,
    )

    assert client.replies == ["Done"]
    assert seen == [
        [
            "[from 15555555555555] We need to order milk today",
            "[from 15555555555555] @faltoo find the best way to do this",
        ]
    ]


@pytest.mark.anyio
async def test_get_turn_locked_prefers_group_push_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    session = get_session(chat_key="120363000000000000@g.us")
    event = fake_group_event(sender_phone="15555550123", text="hello group")
    cast(Any, event.Info).PushName = "Aditya"

    turn = await runtime.get_turn_locked(
        cast(NewAClient, FakePresenceClient()),
        event,
        config=config,
        session=session,
    )

    assert turn is not None
    assert turn["prompt"] == "[from Aditya - 15555555555555] hello group"


@pytest.mark.anyio
async def test_get_turn_locked_keeps_group_slash_command_unprefixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    session = get_session(chat_key="120363000000000000@g.us")

    turn = await runtime.get_turn_locked(
        cast(NewAClient, FakePresenceClient()),
        fake_group_event(sender_phone="15555550123", text="/status"),
        config=config,
        session=session,
    )

    assert turn is not None
    assert turn["prompt"] == "/status"


@pytest.mark.anyio
async def test_get_turn_locked_normalizes_addressed_group_slash_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    session = get_session(chat_key="120363000000000000@g.us")

    turn = await runtime.get_turn_locked(
        cast(NewAClient, FakePresenceClient()),
        fake_group_event(
            sender_phone="15555550123",
            text="@faltoo /status",
            mentioned_jids=["15555550999@s.whatsapp.net"],
        ),
        config=config,
        session=session,
    )

    assert turn is not None
    assert turn["prompt"] == "/status"


@pytest.mark.anyio
async def test_get_turn_locked_allows_group_messages_when_replying_to_bot_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats=set(),
        allow_group_chats={"120363000000000000@g.us"},
    )
    session = get_session(chat_key="120363000000000000@g.us")

    turn = await runtime.get_turn_locked(
        cast(NewAClient, FakePresenceClient()),
        fake_group_event(
            sender_phone="15555550123",
            text="thanks",
            reply=("15555550999@s.whatsapp.net", "Please share the file"),
        ),
        config=config,
        session=session,
    )

    assert turn is not None
    assert turn["prompt"] == (
        "[from 15555555555555]\n"
        "The user is replying to an earlier message.\n\n"
        "Earlier message:\n> Please share the file\n\n"
        "User reply:\nthanks"
    )
    assert turn["quoted_message_text"] == ""


@pytest.mark.anyio
async def test_unapproved_group_mention_requests_owner_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats={"15555550123@s.whatsapp.net"},
        allow_group_chats=set(),
    )
    config.config_file.parent.mkdir(parents=True, exist_ok=True)
    config.config_file.write_text(render_config(default_config()), encoding="utf-8")
    client = FakePresenceClient()

    event = fake_group_event(
        text="@faltoo please join",
        mentioned_jids=["15555550999@s.whatsapp.net"],
    )
    turn = await runtime.get_turn_locked(
        cast(NewAClient, client),
        event,
        config=config,
        session=get_session(chat_key="120363000000000000@g.us"),
    )

    assert turn is None
    assert client.sent_message_chats == ["15555550123@s.whatsapp.net"]
    assert client.sent_messages == []
    interactive = client.sent_interactive_messages[0].interactiveMessage
    assert interactive.header.title == "Group approval requested"
    assert interactive.body.text == "\n".join(
        [
            "Group: Engineering",
            "JID: 120363000000000000@g.us",
            "Requested by: 15555555555555",
            "Requester JID: 15555555555555@lid",
            "",
            "Message: @faltoo please join",
        ]
    )
    assert [
        json.loads(button.buttonParamsJSON)["id"]
        for button in interactive.nativeFlowMessage.buttons
    ] == [
        "/approve_group 120363000000000000@g.us",
        "/deny_group 120363000000000000@g.us",
    ]


@pytest.mark.anyio
async def test_unapproved_group_approval_request_is_deduped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats={"15555550123@s.whatsapp.net"},
        allow_group_chats=set(),
    )
    config.config_file.parent.mkdir(parents=True, exist_ok=True)
    config.config_file.write_text(render_config(default_config()), encoding="utf-8")
    client = FakePresenceClient()
    event = fake_group_event(
        text="@faltoo please join",
        mentioned_jids=["15555550999@s.whatsapp.net"],
    )

    session = get_session(chat_key="120363000000000000@g.us")
    await runtime.get_turn_locked(
        cast(NewAClient, client), event, config=config, session=session
    )
    await runtime.get_turn_locked(
        cast(NewAClient, client),
        fake_group_event(
            message_id="group-2",
            text="@faltoo again",
            mentioned_jids=["15555550999@s.whatsapp.net"],
        ),
        config=config,
        session=session,
    )

    assert len(client.sent_interactive_messages) == 1


@pytest.mark.anyio
async def test_approve_group_command_updates_config_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats={"15555550123@s.whatsapp.net"},
        allow_group_chats=set(),
    )
    data = default_config()
    data["bot"]["allowed_chats"] = ["15555550123@s.whatsapp.net"]
    config.config_file.parent.mkdir(parents=True, exist_ok=True)
    config.config_file.write_text(render_config(data), encoding="utf-8")
    client = FakePresenceClient()
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    event = fake_direct_event(
        text="/approve_group 120363000000000000@g.us",
        sender_phone="15555550123",
    )

    await runtime.handle_slash_command(
        cast(NewAClient, client),
        session=session,
        config=config,
        event=event,
        prompt=runtime.get_slash_command(runtime._message_text(event.Message)) or "",
        messages_json=get_messages(session),
    )

    assert client.replies == ["Approved group 120363000000000000@g.us."]
    assert config.allow_group_chats == {"120363000000000000@g.us"}
    assert (
        'allow_group_chats = ["120363000000000000@g.us"]'
        in config.config_file.read_text(encoding="utf-8")
    )


@pytest.mark.anyio
async def test_deny_group_command_updates_approval_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats={"15555550123@s.whatsapp.net"},
        allow_group_chats=set(),
    )
    data = default_config()
    data["bot"]["allowed_chats"] = ["15555550123@s.whatsapp.net"]
    config.config_file.parent.mkdir(parents=True, exist_ok=True)
    config.config_file.write_text(render_config(data), encoding="utf-8")
    client = FakePresenceClient()
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    event = fake_direct_event(
        text="/deny_group 120363000000000000@g.us",
        sender_phone="15555550123",
    )

    await runtime.handle_slash_command(
        cast(NewAClient, client),
        session=session,
        config=config,
        event=event,
        prompt=runtime.get_slash_command(runtime._message_text(event.Message)) or "",
        messages_json=get_messages(session),
    )

    approvals = json.loads((config.root / "group_approvals.json").read_text())
    record = approvals["120363000000000000@g.us"]
    assert client.replies == ["Denied group 120363000000000000@g.us."]
    assert record["status"] == "denied"
    assert record["decided_by"] == "15555550123@s.whatsapp.net"
    assert config.allow_group_chats == set()


@pytest.mark.anyio
async def test_non_approver_cannot_approve_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(
        tmp_path,
        allowed_chats={"15555550123@s.whatsapp.net"},
        allow_group_chats=set(),
    )
    config.config_file.parent.mkdir(parents=True, exist_ok=True)
    config.config_file.write_text(render_config(default_config()), encoding="utf-8")
    client = FakePresenceClient()
    session = get_session(chat_key="16666660123@s.whatsapp.net")
    event = fake_direct_event(
        text="/approve_group 120363000000000000@g.us",
        sender_phone="16666660123",
    )

    await runtime.handle_slash_command(
        cast(NewAClient, client),
        session=session,
        config=config,
        event=event,
        prompt=runtime.get_slash_command(runtime._message_text(event.Message)) or "",
        messages_json=get_messages(session),
    )

    assert client.replies == ["You are not allowed to approve WhatsApp groups."]
    assert config.allow_group_chats == set()


def test_keep_chat_typing_sends_composing_then_paused() -> None:
    async def run() -> list[tuple[str, str]]:
        client = FakePresenceClient()
        stop = asyncio.Event()
        task = asyncio.create_task(
            keep_chat_typing(
                cast(NewAClient, client), jid("15555550123", "s.whatsapp.net"), stop
            )
        )

        await asyncio.sleep(0)
        stop.set()
        await task
        return client.calls

    assert asyncio.run(run()) == [
        ("CHAT_PRESENCE_COMPOSING", "CHAT_PRESENCE_MEDIA_TEXT"),
        ("CHAT_PRESENCE_PAUSED", "CHAT_PRESENCE_MEDIA_TEXT"),
    ]


@pytest.mark.anyio
async def test_process_message_transcribes_voice_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats={"15555555555555@lid"})
    config.openai_api_key = "test-key"
    client = FakePresenceClient()
    prompts: list[str] = []

    async def fake_transcribe_audio(
        openai_client: object,
        audio_bytes: bytes,
        *,
        mimetype: str,
        prompt: str,
        model: str,
    ) -> str:
        assert audio_bytes == b"voice-note"
        assert mimetype == "audio/ogg"
        assert prompt == "Prefer English script."
        assert model == "gpt-4o-transcribe"
        return "Call mom at 6"

    async def fake_get_answer(session, **_: object) -> str:
        prompts.append(str(get_messages(session)["messages"][-1]["content"]))
        return "Done"

    monkeypatch.setattr(audio, "transcribe_audio", fake_transcribe_audio)
    monkeypatch.setattr(runtime, "TRANSCRIPTION_PROMPT", "Prefer English script.")
    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    event = fake_event(audio_seconds=7)
    await handle_message(
        cast(NewAClient, client),
        event,
        config=config,
        chat_locks=defaultdict(asyncio.Lock),
    )

    chat_key = normalize_chat(Jid2String(event.Info.MessageSource.Chat))
    session = get_session(chat_key=chat_key)
    assert client.downloads == 1
    assert client.replies == ["Done"]

    assert prompts == [
        "The user sent a voice note. "
        "The following text is a transcription of that voice note:\n\n"
        "Call mom at 6"
    ]
    assert get_messages(session)["message_ids"] == [event.Info.ID]


@pytest.mark.anyio
async def test_process_message_includes_reply_quote_text_in_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats={"15555555555555@lid"})
    client = FakePresenceClient()
    prompts: list[str] = []

    async def fake_get_answer(session, **_: object) -> str:
        prompts.append(str(get_messages(session)["messages"][-1]["content"]))
        return "Done"

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await handle_message(
        cast(NewAClient, client),
        fake_reply_text_event(
            text="Yes, do that", quoted_text="Please summarize the PDF"
        ),
        config=config,
        chat_locks=defaultdict(asyncio.Lock),
    )

    assert client.replies == ["Done"]
    assert prompts == [
        "The user is replying to an earlier message.\n\n"
        "Earlier message:\n> Please summarize the PDF\n\n"
        "User reply:\nYes, do that"
    ]


def test_prompt_with_reply_context_truncates_long_quotes() -> None:
    earlier = "x" * 510
    max_quoted_chars = 503

    prompt = runtime._prompt_with_reply_context("ok", earlier)

    assert "> " in prompt
    assert "...\n\nUser reply:\nok" in prompt
    assert (
        len(prompt.split("Earlier message:\n", 1)[1].split("\n\nUser reply:", 1)[0])
        <= max_quoted_chars
    )


@pytest.mark.anyio
async def test_process_message_includes_reply_quote_text_for_voice_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats={"15555555555555@lid"})
    config.openai_api_key = "test-key"
    client = FakePresenceClient()
    prompts: list[str] = []

    async def fake_transcribe_audio(
        openai_client: object,
        audio_bytes: bytes,
        *,
        mimetype: str,
        prompt: str,
        model: str,
    ) -> str:
        return "Sure, tomorrow morning"

    async def fake_get_answer(session, **_: object) -> str:
        prompts.append(str(get_messages(session)["messages"][-1]["content"]))
        return "Done"

    monkeypatch.setattr(audio, "transcribe_audio", fake_transcribe_audio)
    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await handle_message(
        cast(NewAClient, client),
        fake_reply_audio_event(quoted_text="Can you send the update by tomorrow?"),
        config=config,
        chat_locks=defaultdict(asyncio.Lock),
    )

    assert client.replies == ["Done"]
    assert prompts == [
        "The user is replying to an earlier message.\n\n"
        "Earlier message:\n> Can you send the update by tomorrow?\n\n"
        "User reply:\nThe user sent a voice note. "
        "The following text is a transcription of that voice note:\n\n"
        "Sure, tomorrow morning"
    ]


@pytest.mark.anyio
async def test_process_message_rejects_long_voice_notes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats={"15555555555555@lid"})
    client = FakePresenceClient()

    async def fake_get_answer(*args: object, **kwargs: object) -> str:
        raise AssertionError(
            "get_answer_for_whatsapp should not run for oversized voice notes"
        )

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    event = fake_event(audio_seconds=audio.DEFAULT_AUDIO_MAX_SECONDS + 1)
    await handle_message(
        cast(NewAClient, client),
        event,
        config=config,
        chat_locks=defaultdict(asyncio.Lock),
    )

    chat_key = normalize_chat(Jid2String(event.Info.MessageSource.Chat))
    session = get_session(chat_key=chat_key)
    assert client.downloads == 0
    assert client.replies == [
        f"Voice note is too long. Keep it under {audio.DEFAULT_AUDIO_MAX_SECONDS} seconds."
    ]
    assert get_messages(session)["message_ids"] == []


@pytest.mark.anyio
async def test_audio_prompt_returns_transcript_without_second_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakePresenceClient()
    event = fake_event(audio_seconds=7)
    calls: list[str] = []

    class FakeTranscriptions:
        async def create(self, **kwargs: object) -> str:
            calls.append("transcribe")
            return "ہیلو دنیا"

    async def fake_close() -> None:
        return None

    openai_client = SimpleNamespace(
        audio=SimpleNamespace(transcriptions=FakeTranscriptions()),
        close=fake_close,
    )

    monkeypatch.setattr(audio, "AsyncOpenAI", lambda api_key=None: openai_client)

    transcript = await audio.audio_prompt(
        client,
        event,
        openai_api_key="key",
        transcription_prompt="Use English letters only.",
    )

    assert transcript == (
        "The user sent a voice note. "
        "The following text is a transcription of that voice note:\n\n"
        "ہیلو دنیا"
    )
    assert calls == ["transcribe"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("caption", "answer", "expected_question"),
    [
        ("what is in this image?", "nice cat", "what is in this image?"),
        ("", "looks good", ""),
    ],
)
async def test_process_message_handles_whatsapp_image_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caption: str,
    answer: str,
    expected_question: str,
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats={"15555555555555@lid"})
    client = FakePresenceClient(audio_bytes=png_bytes())
    calls: list[dict[str, Any]] = []

    async def fake_get_answer(session, **_: object) -> str:
        return answer

    monkeypatch.setattr(sessions, "append_user_turn", recording_append_user_turn(calls))
    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await handle_message(
        cast(NewAClient, client),
        fake_image_event(caption=caption),
        config=config,
        chat_locks=defaultdict(asyncio.Lock),
    )

    assert client.downloads == 1
    assert client.replies == [answer]
    assert len(calls) == 1
    assert calls[0]["question"] == expected_question
    assert len(calls[0]["attachments"]) == 1
    assert calls[0]["attachments"][0].suffix == ".png"
    assert calls[0]["attachments"][0].is_file() is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        {
            "album_id": "album-1",
            "first_child": fake_album_child_event(
                message_id="img-1",
                parent_id="album-1",
                caption="compare these",
            ),
            "second_child": fake_album_child_event(
                message_id="img-2", parent_id="album-1"
            ),
            "expected_question": "compare these",
        },
        {
            "album_id": "album-2",
            "first_child": fake_album_child_event(
                message_id="img-3", parent_id="album-2"
            ),
            "second_child": fake_album_child_event(
                message_id="img-4", parent_id="album-2"
            ),
            "expected_question": "",
        },
    ],
)
async def test_process_message_groups_whatsapp_album_images_into_one_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: dict[str, object],
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats={"15555555555555@lid"})
    client = FakePresenceClient(audio_bytes=png_bytes())
    calls: list[dict[str, Any]] = []
    pending_albums: dict[str, runtime.PendingAlbum] = {}
    chat_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
    expected_images = 2

    async def fake_get_answer(session, **_: object) -> str:
        return "done"

    monkeypatch.setattr(sessions, "append_user_turn", recording_append_user_turn(calls))
    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await handle_message(
        cast(NewAClient, client),
        fake_album_event(message_id=str(case["album_id"]), images=expected_images),
        config=config,
        chat_locks=chat_locks,
        pending_albums=pending_albums,
    )
    await handle_message(
        cast(NewAClient, client),
        cast(MessageEv, case["first_child"]),
        config=config,
        chat_locks=chat_locks,
        pending_albums=pending_albums,
    )
    assert calls == []
    assert client.replies == []

    await handle_message(
        cast(NewAClient, client),
        cast(MessageEv, case["second_child"]),
        config=config,
        chat_locks=chat_locks,
        pending_albums=pending_albums,
    )

    assert pending_albums == {}
    assert client.downloads == expected_images
    assert client.replies == ["done"]
    assert client.reply_ids == [str(case["album_id"])]
    assert len(calls) == 1
    assert calls[0]["question"] == str(case["expected_question"])
    assert len(calls[0]["attachments"]) == expected_images
    if case["expected_question"]:
        chat_key = normalize_chat("15555555555555@lid")
        session = get_session(chat_key=chat_key)
        assert get_messages(session)["message_ids"] == [
            str(case["album_id"]),
            "img-1",
            "img-2",
        ]


@pytest.mark.anyio
async def test_status_command_reports_version_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    client = FakePresenceClient()
    config = make_config(tmp_path, allowed_chats={"15555550123@s.whatsapp.net"})
    config.root.mkdir(parents=True, exist_ok=True)
    config.config_file.parent.mkdir(parents=True, exist_ok=True)

    data = default_config()
    data["openai"]["api_key"] = "sk-test"
    data["openai"]["model"] = "gpt-5.2-codex"
    data["browser"]["binary"] = (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    )
    data["bot"]["allowed_chats"] = ["15555550123@s.whatsapp.net"]
    config.config_file.write_text(render_config(data), encoding="utf-8")

    async def fake_get_answer(*args: object, **kwargs: object) -> str:
        raise AssertionError("get_answer should not run for /status")

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    event = fake_event(message_id="status-1", text="/status")

    await runtime.handle_slash_command(
        cast(NewAClient, client),
        session=session,
        config=config,
        event=event,
        prompt="/status",
        messages_json=get_messages(session),
    )
    assert client.replies == [
        "\n".join(
            [
                "Faltoobot status",
                "",
                f"Version: {package_version('faltoobot')}",
                "",
                "Session",
                f"• session_id={json.dumps(session.session_id)}",
                '• backend="openai"',
                f"• workspace={json.dumps(get_messages(session)['workspace'])}",
                "",
                "Config status",
                '• llm_backend="openai"',
                '• openai_api_key="<set>"',
                '• openai_oauth=""',
                '• openai_model="gpt-5.2-codex"',
                '• openai_thinking="high"',
                "• openai_fast=false",
                "• openai_websocket=false",
                '• openai_transcription_model="gpt-4o-transcribe"',
                '• openrouter_api_key=""',
                '• claude_binary="claude"',
                '• claude_model="opus"',
                '• claude_effort="medium"',
                '• claude_permission_mode="bypassPermissions"',
                "• claude_idle_timeout=600",
                '• gemini_gemini_api_key=""',
                '• gemini_model="gemini-3.1-flash-image-preview"',
                '• google_places_api_key=""',
                "• hooks_enabled=false",
                '• ui_theme=""',
                (
                    '• browser_binary="/Applications/Google Chrome.app/Contents/MacOS/'
                    'Google Chrome"'
                ),
                "• bot_allow_group_chats=[]",
                '• bot_allowed_chats=["15555550123@s.whatsapp.net"]',
                '• bot_bot_name="Faltoo"',
            ]
        )
    ]
    assert client.reply_ids == ["status-1"]


@pytest.mark.anyio
async def test_inspect_command_reports_recent_tool_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    client = FakePresenceClient()
    config = make_config(tmp_path, allowed_chats=set())

    async def fake_get_answer(*args: object, **kwargs: object) -> str:
        raise AssertionError("get_answer should not run for /inspect")

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    messages_json = get_messages(session)
    messages_json["messages"] = [
        {
            "type": "function_call",
            "name": "run_shell_call",
            "arguments": json.dumps(
                {"command_summary": f"tool-call-{index:02d}", "command": "echo hi"}
            ),
        }
        for index in range(22)
    ]
    messages_json["messages"].append(
        {"type": "web_search_call", "action": {"query": "latest faltoobot"}}
    )
    set_messages(session, messages_json)
    event = fake_event(message_id="inspect-1", text="/inspect")

    await runtime.handle_slash_command(
        cast(NewAClient, client),
        session=session,
        config=config,
        event=event,
        prompt="/inspect",
        messages_json=get_messages(session),
    )

    lines = client.replies[0].splitlines()
    assert lines[0] == "Recent tool calls:"
    assert len(lines) == inspect.TOOL_INSPECT_LIMIT + 1
    assert lines[1] == "1. run_shell_call: tool-call-03"
    assert "tool-call-00" not in client.replies[0]
    assert "tool-call-02" not in client.replies[0]
    assert "tool-call-21" in client.replies[0]
    assert lines[-1] == "20. web_search: latest faltoobot"
    assert client.reply_ids == ["inspect-1"]


@pytest.mark.anyio
async def test_inspect_command_handles_empty_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    client = FakePresenceClient()
    config = make_config(tmp_path, allowed_chats=set())
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    event = fake_event(message_id="inspect-empty", text="/inspect")

    await runtime.handle_slash_command(
        cast(NewAClient, client),
        session=session,
        config=config,
        event=event,
        prompt="/inspect",
        messages_json=get_messages(session),
    )

    assert client.replies == ["No tool calls yet."]
    assert client.reply_ids == ["inspect-empty"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("compacted", "reply"),
    [(True, "Memory compacted."), (False, "Nothing to compact.")],
)
async def test_compact_command(
    stop_bdd: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    compacted: bool,
    reply: str,
) -> None:
    client = stop_bdd.client
    loop = FakeDebounceLoop()
    monkeypatch.setattr(whatsapp_app.asyncio, "get_running_loop", lambda: loop)
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    calls: list[sessions.Session] = []

    async def fake_compact_message_history(session: sessions.Session) -> bool:
        calls.append(session)
        return compacted

    async def fake_get_answer(*args: object, **kwargs: object) -> str:
        raise AssertionError("get_answer should not run for /compact")

    monkeypatch.setattr(
        runtime, "compact_message_history", fake_compact_message_history
    )
    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await _send_stop_test_message(stop_bdd, "/compact", "compact-1")
    assert calls == []
    assert client.replies == []

    loop.handles[0][1].fire()
    await whatsapp_app.chats[session.chat_key].response_task  # type: ignore

    assert calls == [session]
    assert client.replies == [reply]


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["/reset please", "/help me write a summary"])
async def test_simple_slash_command_with_trailing_text_goes_to_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats={"15555550123@s.whatsapp.net"})
    client = FakePresenceClient()
    prompts: list[str] = []

    async def fake_get_answer(session, **_: object) -> str:
        prompts.append(str(get_messages(session)["messages"][-1]["content"]))
        return "Done"

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await handle_message(
        cast(NewAClient, client),
        fake_direct_event(text=text),
        config=config,
        chat_locks=defaultdict(asyncio.Lock),
    )

    assert prompts == [text]
    assert client.replies == ["Done"]


@pytest.mark.anyio
async def test_process_message_reset_creates_new_session_for_chat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")

    config = make_config(tmp_path, allowed_chats={"8960294979@s.whatsapp.net"})
    config.root.mkdir(parents=True, exist_ok=True)
    client = FakePresenceClient()
    chat_key = "8960294979@s.whatsapp.net"
    first = get_session(chat_key=chat_key)
    original = get_messages(first)
    original["messages"].append({"type": "message", "role": "user", "content": "hi"})
    original["message_ids"] = ["msg-1"]
    (Path(original["workspace"]) / "AGENTS.md").write_text(
        "remember this", encoding="utf-8"
    )
    set_messages(first, original)

    source = Neonize_pb2.MessageSource(
        Chat=jid("8960294979", "s.whatsapp.net"),
        Sender=jid("8960294979", "s.whatsapp.net"),
    )
    event = cast(
        MessageEv,
        SimpleNamespace(
            Message=Message(conversation="/reset"),
            Info=SimpleNamespace(MessageSource=source, ID="msg-2"),
        ),
    )

    await handle_message(
        cast(NewAClient, client),
        event,
        config=config,
        chat_locks=defaultdict(asyncio.Lock),
    )

    second = get_session(chat_key=chat_key)
    assert second != first
    assert client.replies == ["Memory cleared for this chat."]
    assert get_messages(first)["messages"] == [
        {"type": "message", "role": "user", "content": "hi"}
    ]
    assert get_messages(second)["messages"] == []
    assert get_messages(second)["message_ids"] == ["msg-1"]
    assert (Path(get_messages(second)["workspace"]) / "AGENTS.md").read_text(
        encoding="utf-8"
    ) == "remember this"


class _DummyClient:
    def event(self, _event: object):
        def decorator(function):
            return function

        return decorator

    async def connect(self) -> None:
        return None

    async def idle(self) -> None:
        return None

    async def stop(self) -> None:
        return None


class FakeTimerHandle:
    def __init__(self, callback) -> None:
        self.callback = callback
        self.was_cancelled = False

    def cancel(self) -> None:
        self.was_cancelled = True

    def cancelled(self) -> bool:
        return self.was_cancelled

    def fire(self) -> None:
        if not self.was_cancelled:
            self.callback()


class FakeDebounceLoop:
    def __init__(self) -> None:
        self.handles: list[tuple[float, FakeTimerHandle]] = []

    def call_later(self, delay: float, callback) -> FakeTimerHandle:
        handle = FakeTimerHandle(callback)
        self.handles.append((delay, handle))
        return handle


@pytest.mark.anyio
async def test_run_bot_allows_oauth_without_api_key(
    tmp_path: Path, monkeypatch
) -> None:
    config = make_config(tmp_path, allowed_chats=set())
    config.openai_oauth = "auth.json"

    monkeypatch.setattr(whatsapp_app.login, "configure_logging", lambda path: None)
    monkeypatch.setattr(whatsapp_app, "client", _DummyClient())

    class _DummyLoop:
        def add_signal_handler(self, *_: object) -> None:
            return None

    monkeypatch.setattr(whatsapp_app.asyncio, "get_running_loop", lambda: _DummyLoop())

    await whatsapp_app.main(config)


@pytest.mark.anyio
async def test_handle_message_uses_normalized_chat_key_for_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_key = "normalized@chat"
    monkeypatch.setattr(
        whatsapp_app, "config", make_config(tmp_path, allowed_chats=set())
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    monkeypatch.setattr(runtime, "should_store_event", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(whatsapp_app, "normalize_chat", lambda value: expected_key)
    monkeypatch.setattr(
        whatsapp_app, "get_session", lambda chat_key: (chat_key, "session-1")
    )

    async def fake_get_turn_locked(
        client: NewAClient,
        event: MessageEv,
        *,
        config: Config,
        session,
        pending_albums: dict[str, runtime.PendingAlbum] | None = None,
    ) -> None:
        return None

    monkeypatch.setattr(runtime, "get_turn_locked", fake_get_turn_locked)

    await whatsapp_app._handle_message(
        cast(NewAClient, FakePresenceClient()),
        fake_event(text="hello"),
    )

    assert list(whatsapp_app.chats.keys()) == [expected_key]


@pytest.mark.anyio
async def test_handle_message_debounces_reply_until_timer_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = FakeDebounceLoop()
    event = fake_event(text="hello")
    turn: runtime.Turn = {
        "event": event,
        "chat": event.Info.MessageSource.Chat,
        "message_ids": [event.Info.ID],
        "prompt": "hello",
        "quoted_message_text": "",
        "attachments": [],
        "audio": None,
    }
    calls: list[str] = []

    monkeypatch.setattr(
        whatsapp_app, "config", make_config(tmp_path, allowed_chats=set())
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    monkeypatch.setattr(runtime, "should_store_event", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        whatsapp_app, "normalize_chat", lambda value: "chat@s.whatsapp.net"
    )
    monkeypatch.setattr(
        whatsapp_app, "get_session", lambda chat_key: (chat_key, "session-1")
    )
    monkeypatch.setattr(whatsapp_app.asyncio, "get_running_loop", lambda: loop)

    async def fake_get_turn_locked(*args: object, **kwargs: object) -> runtime.Turn:
        return turn

    async def fake_store_turn_locked(*args: object, **kwargs: object) -> bool:
        calls.append("store")
        return True

    async def fake_process_turn_locked(*args: object, **kwargs: object) -> None:
        calls.append("process")

    monkeypatch.setattr(runtime, "get_turn_locked", fake_get_turn_locked)
    monkeypatch.setattr(whatsapp_app, "append_user_turn", fake_store_turn_locked)
    monkeypatch.setattr(runtime, "process_turn_locked", fake_process_turn_locked)

    await whatsapp_app._handle_message(cast(NewAClient, FakePresenceClient()), event)

    assert calls == ["store"]
    assert len(loop.handles) == 1
    assert loop.handles[0][0] == whatsapp_app.DEBOUNCE_SECONDS

    loop.handles[0][1].fire()
    await asyncio.sleep(0)

    assert calls == ["store", "process"]


@pytest.mark.anyio
async def test_handle_message_schedules_debounce_outside_chat_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = fake_event(text="hello")
    chat_key = "chat@s.whatsapp.net"
    turn: runtime.Turn = {
        "event": event,
        "chat": event.Info.MessageSource.Chat,
        "message_ids": [event.Info.ID],
        "prompt": "hello",
        "quoted_message_text": "",
        "attachments": [],
        "audio": None,
    }
    seen: list[bool] = []

    class LockCheckingLoop(FakeDebounceLoop):
        def call_later(self, delay: float, callback) -> FakeTimerHandle:
            seen.append(whatsapp_app.chats[chat_key].lock.locked())
            return super().call_later(delay, callback)

    loop = LockCheckingLoop()
    monkeypatch.setattr(
        whatsapp_app, "config", make_config(tmp_path, allowed_chats=set())
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    monkeypatch.setattr(runtime, "should_store_event", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(whatsapp_app, "normalize_chat", lambda value: chat_key)
    monkeypatch.setattr(
        whatsapp_app, "get_session", lambda chat_key: (chat_key, "session-1")
    )
    monkeypatch.setattr(whatsapp_app.asyncio, "get_running_loop", lambda: loop)

    async def fake_get_turn_locked(*args: object, **kwargs: object) -> runtime.Turn:
        return turn

    async def fake_store_turn_locked(*args: object, **kwargs: object) -> bool:
        return True

    monkeypatch.setattr(runtime, "get_turn_locked", fake_get_turn_locked)
    monkeypatch.setattr(whatsapp_app, "append_user_turn", fake_store_turn_locked)

    await whatsapp_app._handle_message(cast(NewAClient, FakePresenceClient()), event)

    assert seen == [False]


@pytest.mark.anyio
async def test_handle_message_resets_existing_debounce_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = FakeDebounceLoop()
    events = [
        fake_event(message_id="msg-1", text="one"),
        fake_event(message_id="msg-2", text="two"),
    ]
    turns: list[runtime.Turn] = [
        {
            "event": events[0],
            "chat": events[0].Info.MessageSource.Chat,
            "message_ids": [events[0].Info.ID],
            "prompt": "one",
            "quoted_message_text": "",
            "attachments": [],
            "audio": None,
        },
        {
            "event": events[1],
            "chat": events[1].Info.MessageSource.Chat,
            "message_ids": [events[1].Info.ID],
            "prompt": "two",
            "quoted_message_text": "",
            "attachments": [],
            "audio": None,
        },
    ]
    processed: list[str] = []

    monkeypatch.setattr(
        whatsapp_app, "config", make_config(tmp_path, allowed_chats=set())
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    monkeypatch.setattr(runtime, "should_store_event", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        whatsapp_app, "normalize_chat", lambda value: "chat@s.whatsapp.net"
    )
    monkeypatch.setattr(
        whatsapp_app, "get_session", lambda chat_key: (chat_key, "session-1")
    )
    monkeypatch.setattr(whatsapp_app.asyncio, "get_running_loop", lambda: loop)

    async def fake_get_turn_locked(*args: object, **kwargs: object) -> runtime.Turn:
        return turns.pop(0)

    async def fake_store_turn_locked(*args: object, **kwargs: object) -> bool:
        return True

    async def fake_process_turn_locked(*args: object, **kwargs: Any) -> None:
        processed.append(str(cast(runtime.Turn, kwargs["turn"])["prompt"]))

    monkeypatch.setattr(runtime, "get_turn_locked", fake_get_turn_locked)
    monkeypatch.setattr(whatsapp_app, "append_user_turn", fake_store_turn_locked)
    monkeypatch.setattr(runtime, "process_turn_locked", fake_process_turn_locked)

    await whatsapp_app._handle_message(
        cast(NewAClient, FakePresenceClient()), events[0]
    )
    first_handle = loop.handles[0][1]
    await whatsapp_app._handle_message(
        cast(NewAClient, FakePresenceClient()), events[1]
    )
    second_handle = loop.handles[1][1]

    assert first_handle.was_cancelled is True

    first_handle.fire()
    await asyncio.sleep(0)
    assert processed == []

    second_handle.fire()
    await asyncio.sleep(0)
    assert processed == ["two"]


@pytest.mark.anyio
async def test_debounce_timer_processes_under_same_chat_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = FakeDebounceLoop()
    event = fake_event(text="hello")
    turn: runtime.Turn = {
        "event": event,
        "chat": event.Info.MessageSource.Chat,
        "message_ids": [event.Info.ID],
        "prompt": "hello",
        "quoted_message_text": "",
        "attachments": [],
        "audio": None,
    }
    seen: list[bool] = []
    chat_key = "chat@s.whatsapp.net"

    monkeypatch.setattr(
        whatsapp_app, "config", make_config(tmp_path, allowed_chats=set())
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    monkeypatch.setattr(runtime, "should_store_event", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(whatsapp_app, "normalize_chat", lambda value: chat_key)
    monkeypatch.setattr(
        whatsapp_app, "get_session", lambda chat_key: (chat_key, "session-1")
    )
    monkeypatch.setattr(whatsapp_app.asyncio, "get_running_loop", lambda: loop)

    async def fake_get_turn_locked(*args: object, **kwargs: object) -> runtime.Turn:
        return turn

    async def fake_store_turn_locked(*args: object, **kwargs: object) -> bool:
        return True

    async def fake_process_turn_locked(*args: object, **kwargs: object) -> None:
        seen.append(whatsapp_app.chats[chat_key].lock.locked())

    monkeypatch.setattr(runtime, "get_turn_locked", fake_get_turn_locked)
    monkeypatch.setattr(whatsapp_app, "append_user_turn", fake_store_turn_locked)
    monkeypatch.setattr(runtime, "process_turn_locked", fake_process_turn_locked)

    await whatsapp_app._handle_message(cast(NewAClient, FakePresenceClient()), event)
    loop.handles[0][1].fire()
    await asyncio.sleep(0)

    assert seen == [True]


@pytest.mark.anyio
async def test_handle_message_stores_turn_without_reply_when_not_addressed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = FakeDebounceLoop()
    event = fake_group_event(text="hello")
    turn: runtime.Turn = {
        "event": event,
        "chat": event.Info.MessageSource.Chat,
        "message_ids": [event.Info.ID],
        "prompt": "[from 15555550123] hello",
        "quoted_message_text": "",
        "attachments": [],
        "audio": None,
    }
    calls: list[str] = []

    monkeypatch.setattr(
        whatsapp_app, "config", make_config(tmp_path, allowed_chats=set())
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    monkeypatch.setattr(runtime, "should_store_event", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        whatsapp_app, "normalize_chat", lambda value: "120363000000000000@g.us"
    )
    monkeypatch.setattr(
        whatsapp_app, "get_session", lambda chat_key: (chat_key, "session-1")
    )
    monkeypatch.setattr(whatsapp_app.asyncio, "get_running_loop", lambda: loop)

    async def fake_get_turn_locked(*args: object, **kwargs: object) -> runtime.Turn:
        return turn

    async def fake_store_turn_locked(*args: object, **kwargs: object) -> bool:
        calls.append("store")
        return True

    async def fake_process_turn_locked(*args: object, **kwargs: object) -> None:
        calls.append("process")

    async def fake_should_reply_now(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(runtime, "get_turn_locked", fake_get_turn_locked)
    monkeypatch.setattr(whatsapp_app, "append_user_turn", fake_store_turn_locked)
    monkeypatch.setattr(runtime, "process_turn_locked", fake_process_turn_locked)
    monkeypatch.setattr(runtime, "should_reply_now", fake_should_reply_now)

    await whatsapp_app._handle_message(cast(NewAClient, FakePresenceClient()), event)

    assert calls == ["store"]
    assert loop.handles == []


@pytest.mark.anyio
async def test_process_turn_locked_retries_incomplete_chunked_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(runtime.asyncio, "sleep", fake_sleep)
    config = make_config(tmp_path, allowed_chats=set())
    client = FakePresenceClient()
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    expected_attempts = 2
    attempts = 0

    async def fake_get_answer(session: object) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError(
                "peer closed connection without sending complete message body "
                "(incomplete chunked read)"
            )
        return "Done"

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await runtime.process_turn_locked(
        cast(NewAClient, client),
        session,
        config=config,
        turn={
            "event": None,
            "chat": jid("15555550123", "s.whatsapp.net"),
            "message_ids": ["msg-1"],
            "prompt": "hello",
            "quoted_message_text": "",
            "attachments": [],
            "audio": None,
        },
    )

    assert attempts == expected_attempts
    assert client.sent_messages == ["Done"]


@pytest.mark.anyio
async def test_process_turn_locked_retries_empty_read_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")

    class ReadError(Exception):
        pass

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(runtime.asyncio, "sleep", fake_sleep)
    config = make_config(tmp_path, allowed_chats=set())
    client = FakePresenceClient()
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    expected_attempts = 2
    attempts = 0

    async def fake_get_answer(session: object) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ReadError
        return "Done"

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    await runtime.process_turn_locked(
        cast(NewAClient, client),
        session,
        config=config,
        turn={
            "event": None,
            "chat": jid("15555550123", "s.whatsapp.net"),
            "message_ids": ["msg-1"],
            "prompt": "hello",
            "quoted_message_text": "",
            "attachments": [],
            "audio": None,
        },
    )

    assert attempts == expected_attempts
    assert client.sent_messages == ["Done"]


@pytest.mark.anyio
async def test_get_answer_with_retry_uses_stream_retry_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")

    class ReadError(Exception):
        pass

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    attempts = 0

    async def fake_get_answer(session: object) -> str:
        nonlocal attempts
        attempts += 1
        if attempts <= runtime.STREAM_MAX_RETRIES:
            raise ReadError
        return "Done"

    monkeypatch.setattr(runtime.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    answer = await runtime._get_answer_with_retry(
        get_session(chat_key="15555550123@s.whatsapp.net")
    )

    assert answer == "Done"
    assert attempts == runtime.STREAM_MAX_RETRIES + 1
    assert len(sleeps) == runtime.STREAM_MAX_RETRIES


@pytest.mark.anyio
async def test_get_answer_with_retry_does_not_retry_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")

    class APIStatusError(Exception):
        status_code = 429

    attempts = 0

    async def fake_get_answer(session: object) -> str:
        nonlocal attempts
        attempts += 1
        raise APIStatusError

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)

    with pytest.raises(APIStatusError):
        await runtime._get_answer_with_retry(
            get_session(chat_key="15555550123@s.whatsapp.net")
        )

    assert attempts == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answer", "expected_messages"),
    [("queued reply", ["queued reply"]), ("[noreply]", [])],
)
async def test_process_turn_locked_handles_notification_turn_answers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    expected_messages: list[str],
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    client = FakePresenceClient()
    config = make_config(tmp_path, allowed_chats=set())
    seen: dict[str, object] = {}
    session = get_session(chat_key="15555550123@s.whatsapp.net")

    async def fake_get_answer(session, **_: object) -> str:
        seen["question"] = get_messages(session)["messages"][-1]["content"]
        return answer

    monkeypatch.setattr(runtime, "get_answer", fake_get_answer)
    turn: runtime.Turn = {
        "event": None,
        "chat": jid("15555550123", "s.whatsapp.net"),
        "message_ids": ["notify_1"],
        "prompt": "queued user message",
        "quoted_message_text": "",
        "attachments": [],
        "audio": None,
    }

    stored = await sessions.append_user_turn(
        session,
        question=turn["prompt"],
        attachments=turn["attachments"] or None,
        message_ids=turn["message_ids"],
    )
    assert stored is True
    await runtime.process_turn_locked(
        cast(NewAClient, client),
        session,
        config=config,
        turn=turn,
    )

    assert seen["question"] == "queued user message"
    assert client.sent_messages == expected_messages
    assert client.replies == []


class FakeResponseStream:
    def __init__(self, events: list[Any]) -> None:
        self.events = events

    async def __aenter__(self) -> "FakeResponseStream":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    def __aiter__(self) -> "FakeResponseStream":
        return self

    async def __anext__(self) -> Any:
        if not self.events:
            raise StopAsyncIteration
        return self.events.pop(0)


@pytest.mark.anyio
@pytest.mark.parametrize("chat_key", ["code@test", "15555550123@s.whatsapp.net"])
async def test_compact_message_history_replaces_messages_with_compacted_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_key: str
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats=set())
    session = get_session(chat_key=chat_key)
    messages_json = get_messages(session)
    messages_json["messages"] = [
        {"type": "message", "role": "user", "content": "old"},
        {"type": "compaction", "id": "cmp_1", "encrypted_content": "secret"},
        {
            "type": "message",
            "role": "assistant",
            "content": "hi",
            "usage": {"total_tokens": 3},
        },
        {
            "type": "message",
            "role": "user",
            "content": "again",
            "response_id": "resp_1",
        },
    ]
    messages_json["message_ids"] = ["msg-1"]
    set_messages(session, messages_json)
    archived_before_compact = json.loads(
        session.messages_path.read_text(encoding="utf-8")
    )

    raw_compacted_output = [
        {"type": "message", "role": "user", "content": "summary seed"},
        {"type": "compaction", "id": "cmp_2", "encrypted_content": "new"},
    ]
    saved_compacted_output = [
        raw_compacted_output[0],
        {**raw_compacted_output[1], sessions.STANDALONE_COMPACTION_KEY: True},
    ]

    class FakeResponses:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def compact(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return SimpleNamespace(output=raw_compacted_output)

    class FakeClient:
        def __init__(self) -> None:
            self.responses = FakeResponses()
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    client = FakeClient()
    monkeypatch.setattr(sessions, "build_config", lambda: config)
    monkeypatch.setattr(sessions, "get_openai_client", lambda _: client)
    monkeypatch.setattr(sessions, "get_system_instructions", lambda *_: "system prompt")

    assert await sessions.compact_message_history(session) is True

    saved = get_messages(session)
    assert saved[
        "messages"
    ] == saved_compacted_output + sessions._get_new_message_history(chat_key)
    assert saved["message_ids"] == ["msg-1"]
    assert saved["system_prompt"] == "system prompt"
    archive_paths = list(session.session_dir.glob("messages.archive.*.json"))
    assert len(archive_paths) == 1
    archive_json = json.loads(archive_paths[0].read_text(encoding="utf-8"))
    assert archive_json == {
        **archived_before_compact,
        "system_prompt": "system prompt",
    }
    assert client.closed is True
    assert client.responses.calls == [
        {
            "model": "gpt-5.4",
            "input": [
                {"type": "message", "role": "user", "content": "old"},
                {"type": "compaction", "id": "cmp_1", "encrypted_content": "secret"},
                {"type": "message", "role": "assistant", "content": "hi"},
                {"type": "message", "role": "user", "content": "again"},
            ],
            "instructions": "system prompt",
            "prompt_cache_key": session.session_id,
        }
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("chat_key", ["code@test", "15555550123@s.whatsapp.net"])
async def test_compact_message_history_uses_response_stream_for_codex_oauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_key: str
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats=set())
    config.openai_oauth = "auth.json"
    session = get_session(chat_key=chat_key)
    messages_json = get_messages(session)
    messages_json["messages"] = [{"type": "message", "role": "user", "content": "old"}]
    set_messages(session, messages_json)

    events = [
        SimpleNamespace(
            type="response.output_item.done",
            item={
                "type": "compaction",
                "id": "cmp_2",
                "encrypted_content": "new",
            },
        ),
        SimpleNamespace(type="response.completed"),
    ]

    create = AsyncMock(return_value=FakeResponseStream(events))
    client = SimpleNamespace(
        responses=SimpleNamespace(create=create),
        close=AsyncMock(),
    )
    monkeypatch.setattr(sessions, "build_config", lambda: config)
    monkeypatch.setattr(sessions, "get_openai_client", lambda _: client)
    monkeypatch.setattr(sessions, "get_system_instructions", lambda *_: "system prompt")

    assert await sessions.compact_message_history(session) is True
    assert get_messages(session)["messages"] == [
        {
            "type": "compaction",
            "id": "cmp_2",
            "encrypted_content": "new",
            sessions.STANDALONE_COMPACTION_KEY: True,
        }
    ] + sessions._get_new_message_history(chat_key)
    create.assert_awaited_once_with(
        model="gpt-5.4",
        input=[
            {"type": "message", "role": "user", "content": "old"},
            {"type": "compaction_trigger"},
        ],
        instructions="system prompt",
        prompt_cache_key=session.session_id,
        store=False,
        stream=True,
    )


@pytest.mark.anyio
async def test_compact_message_history_creates_archive_file_per_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats=set())
    session = get_session(chat_key="15555550123@s.whatsapp.net")
    messages_json = get_messages(session)
    messages_json["messages"] = [
        {"type": "message", "role": "user", "content": "old"},
    ]
    set_messages(session, messages_json)

    raw_outputs = [
        [{"type": "message", "role": "user", "content": "first compact"}],
        [{"type": "message", "role": "user", "content": "second compact"}],
    ]

    class FakeResponses:
        async def compact(self, **_: Any) -> Any:
            return SimpleNamespace(output=raw_outputs.pop(0))

    class FakeClient:
        def __init__(self) -> None:
            self.responses = FakeResponses()

        async def close(self) -> None:
            return None

    monkeypatch.setattr(sessions, "build_config", lambda: config)
    monkeypatch.setattr(sessions, "get_openai_client", lambda _: FakeClient())
    monkeypatch.setattr(sessions, "get_system_instructions", lambda *_: "system prompt")

    first_snapshot = json.loads(session.messages_path.read_text(encoding="utf-8"))
    assert await sessions.compact_message_history(session) is True
    second_snapshot = json.loads(session.messages_path.read_text(encoding="utf-8"))
    assert await sessions.compact_message_history(session) is True

    archived_snapshots = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in session.session_dir.glob("messages.archive.*.json")
    ]
    assert sorted(
        archived_snapshots, key=lambda snapshot: snapshot["messages"][0]["content"]
    ) == [
        {**second_snapshot, "system_prompt": "system prompt"},
        {**first_snapshot, "system_prompt": "system prompt"},
    ]


@pytest.mark.anyio
async def test_compact_message_history_rejects_openrouter_without_changing_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "app_root", lambda: tmp_path / ".faltoobot")
    config = make_config(tmp_path, allowed_chats=set())
    config.openai_model = "anthropic/claude-sonnet-5.5"
    monkeypatch.setattr(sessions, "build_config", lambda: config)
    session = get_session(chat_key="code@test")
    sessions.append_developer_message(session, "Review this project.")
    saved = session.messages_path.read_text()

    with pytest.raises(
        ValueError, match="Compaction is not supported for OpenRouter models"
    ):
        await sessions.compact_message_history(session)

    assert session.messages_path.read_text() == saved
    assert not list(session.session_dir.glob("messages.archive.*.json"))


@pytest.mark.anyio
@pytest.mark.parametrize("chat_key", ["code@test", "15555550123@s.whatsapp.net"])
async def test_compact_message_history_skips_empty_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_key: str
) -> None:
    monkeypatch.setattr("faltoobot.sessions.app_root", lambda: tmp_path / ".faltoobot")
    session = get_session(chat_key=chat_key)

    assert await sessions.compact_message_history(session) is False
    assert get_messages(session)["messages"] == sessions._get_new_message_history(
        chat_key
    )


def _set_whatsapp_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    connected = asyncio.Event()
    connected.set()
    monkeypatch.setattr(whatsapp_app, "whatsapp_connected", connected)


@pytest.mark.anyio
async def test_start_polling_notifications_claims_and_acks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_whatsapp_connected(monkeypatch)
    calls: list[str] = []

    monkeypatch.setattr(whatsapp_app, "client", cast(NewAClient, FakePresenceClient()))
    monkeypatch.setattr(
        whatsapp_app, "config", make_config(tmp_path, allowed_chats=set())
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    monkeypatch.setattr(whatsapp_app, "notifications_stop", asyncio.Event())
    monkeypatch.setattr(
        whatsapp_app.notify_queue,
        "claim_notifications",
        lambda matches: [
            (
                tmp_path / "notify.json",
                {
                    "id": "notify_1",
                    "chat_key": "15555550123@s.whatsapp.net",
                    "message": "queued user message",
                    "created_at": "2026-04-05T00:00:00+00:00",
                },
            )
        ],
    )

    async def fake_store_turn_locked(*args: object, **kwargs: Any) -> bool:
        calls.append(str(kwargs["question"]))
        return True

    async def fake_process_turn_locked(*args: object, **kwargs: Any) -> None:
        whatsapp_app.notifications_stop.set()

    monkeypatch.setattr(whatsapp_app, "append_user_turn", fake_store_turn_locked)
    monkeypatch.setattr(
        whatsapp_app.runtime, "process_turn_locked", fake_process_turn_locked
    )
    monkeypatch.setattr(
        whatsapp_app.notify_queue, "ack_notification", lambda path: calls.append("ack")
    )
    monkeypatch.setattr(
        whatsapp_app.notify_queue,
        "requeue_notification",
        lambda path: calls.append("requeue"),
    )

    await whatsapp_app._start_polling_notifications()

    assert calls == [
        "# Background update\n\n## message\nqueued user message",
        "ack",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        {
            "filename": "chart.png",
            "payload": png_bytes(),
            "text": "Here.\n![Chart](chart.png)",
            "sent_messages": ["Here."],
            "sent_images": [{"file": "chart.png", "caption": "Chart", "quoted": None}],
            "sent_documents": [],
        },
        {
            "filename": "report.pdf",
            "payload": b"%PDF-1.4",
            "text": "![Quarterly report](report.pdf)",
            "sent_messages": [],
            "sent_images": [],
            "sent_documents": [
                {
                    "file": "report.pdf",
                    "caption": "Quarterly report",
                    "filename": "report.pdf",
                    "mimetype": "application/pdf",
                    "quoted": None,
                }
            ],
        },
    ],
)
async def test_send_text_sends_local_media_markdown(
    tmp_path: Path,
    case: dict[str, object],
) -> None:
    client = FakePresenceClient()
    media = tmp_path / str(case["filename"])
    media.write_bytes(cast(bytes, case["payload"]))

    await runtime.send_text(
        cast(NewAClient, client),
        chat=build_jid("123", "s.whatsapp.net"),
        text=str(case["text"]),
        workspace=tmp_path,
    )

    assert client.sent_messages == cast(list[str], case["sent_messages"])
    assert client.sent_images == [
        {**item, "file": str(media)}
        for item in cast(list[dict[str, object | None]], case["sent_images"])
    ]
    assert client.sent_documents == [
        {**item, "file": str(media)}
        for item in cast(list[dict[str, object | None]], case["sent_documents"])
    ]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (
            {"id": "/approve_group 120363000000000000@g.us"},
            "/approve_group 120363000000000000@g.us",
        ),
        ({"selected_id": "one"}, "Approve"),
    ],
)
def test_message_text_reads_interactive_reply(
    params: dict[str, str], expected: str
) -> None:
    message = Message(
        interactiveResponseMessage=InteractiveResponseMessage(
            body=InteractiveResponseMessage.Body(text="Approve"),
            nativeFlowResponseMessage=InteractiveResponseMessage.NativeFlowResponseMessage(
                name="quick_reply",
                paramsJSON=json.dumps(params),
            ),
        )
    )

    assert runtime._message_text(message) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("server", "expected"),
    [("g.us", True), ("s.whatsapp.net", False)],
)
async def test_send_text_uses_lid_mentions_for_groups(
    tmp_path: Path, server: str, expected: bool
) -> None:
    client = FakePresenceClient()

    await runtime.send_text(
        cast(NewAClient, client),
        chat=build_jid("123", server),
        text="@15555555555555 hello",
        event=fake_event(),
        workspace=tmp_path,
    )

    assert client.reply_mentions_are_lids == [expected]


@pytest.mark.anyio
async def test_send_text_renders_text_and_table_as_whatsapp_rich_message(
    tmp_path: Path,
) -> None:
    client = FakePresenceClient()
    event = fake_event()
    image = tmp_path / "chart.png"
    image.write_bytes(png_bytes())

    await runtime.send_text(
        cast(NewAClient, client),
        chat=build_jid("123", "s.whatsapp.net"),
        text=(
            "Current status:\n\n"
            "| Name | Status |\n"
            "| --- | --- |\n"
            "| | Ready |\n"
            "| Faltoobot | Running |\n\n"
            "Everything is operating normally.\n\n"
            "![Chart](chart.png)"
        ),
        event=event,
        workspace=tmp_path,
    )

    sent = client.sent_interactive_messages[0]
    rich_response = sent.botForwardedMessage.message.richResponseMessage
    assert rich_response.submessages[0].messageText == "Current status:"
    table = rich_response.submessages[1].tableMetadata
    assert [list(row.items) for row in table.rows] == [
        ["Name", "Status"],
        ["", "Ready"],
        ["Faltoobot", "Running"],
    ]
    assert rich_response.submessages[2].messageText == (
        "Everything is operating normally."
    )
    assert rich_response.contextInfo.stanzaID == event.Info.ID
    assert client.sent_messages == []
    assert client.sent_images == [
        {"file": str(image), "caption": "Chart", "quoted": None}
    ]


@pytest.mark.anyio
async def test_send_text_keeps_malformed_markdown_table_as_text(
    tmp_path: Path,
) -> None:
    client = FakePresenceClient()
    text = "| Name | Status |\n| Faltoobot | Ready |"

    await runtime.send_text(
        cast(NewAClient, client),
        chat=build_jid("123", "s.whatsapp.net"),
        text=text,
        workspace=tmp_path,
    )

    assert client.sent_interactive_messages == []
    assert client.sent_messages == [text]


@pytest.mark.anyio
async def test_send_text_propagates_rich_table_send_failures(tmp_path: Path) -> None:
    class FailingRichClient(FakePresenceClient):
        async def send_interactive_message(
            self, chat: Neonize_pb2.JID, message: Any
        ) -> str:
            raise RuntimeError("send failed")

    client = FailingRichClient()

    with pytest.raises(RuntimeError, match="send failed"):
        await runtime.send_text(
            cast(NewAClient, client),
            chat=build_jid("123", "s.whatsapp.net"),
            text="| Name | Status |\n| --- | --- |\n| Faltoobot | Ready |",
            workspace=tmp_path,
        )

    assert client.sent_messages == []


@pytest.mark.anyio
async def test_send_text_quotes_media_replies_with_the_full_event(
    tmp_path: Path,
) -> None:
    client = FakePresenceClient()
    image = tmp_path / "chart.png"
    image.write_bytes(png_bytes())
    event = fake_event(text="hello")

    await runtime.send_text(
        cast(NewAClient, client),
        chat=build_jid("123", "s.whatsapp.net"),
        text=f"![Chart]({image.name})",
        event=event,
        workspace=tmp_path,
    )

    assert client.sent_images == [
        {"file": str(image), "caption": "Chart", "quoted": event}
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("text", "create_image", "expected_messages"),
    [
        ("Look ![Missing](missing.png)", False, ["Look ![Missing](missing.png)"]),
        ("Here. ![Chart](chart.png)", True, ["Here. ![Chart](chart.png)"]),
    ],
)
async def test_send_text_keeps_non_standalone_media_markdown_as_text(
    tmp_path: Path,
    text: str,
    create_image: bool,
    expected_messages: list[str],
) -> None:
    client = FakePresenceClient()
    if create_image:
        (tmp_path / "chart.png").write_bytes(png_bytes())

    await runtime.send_text(
        cast(NewAClient, client),
        chat=build_jid("123", "s.whatsapp.net"),
        text=text,
        workspace=tmp_path,
    )

    assert client.sent_messages == expected_messages
    assert client.sent_images == []
    assert client.sent_documents == []


@pytest.mark.anyio
async def test_start_polling_global_notification_targets_allowed_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_whatsapp_connected(monkeypatch)
    stored: list[str] = []
    processed: list[str] = []
    expected_targets = 1

    monkeypatch.setattr(whatsapp_app, "client", cast(NewAClient, FakePresenceClient()))
    monkeypatch.setattr(
        whatsapp_app,
        "config",
        make_config(
            tmp_path,
            allowed_chats={"15555550123@s.whatsapp.net"},
            allow_group_chats={"120363000000000000@g.us"},
        ),
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    (
        tmp_path / "home" / ".faltoobot" / "sessions" / "19999999999@s.whatsapp.net"
    ).mkdir(parents=True)
    monkeypatch.setattr(whatsapp_app, "notifications_stop", asyncio.Event())
    monkeypatch.setattr(
        whatsapp_app.notify_queue,
        "claim_notifications",
        lambda matches: [
            (
                tmp_path / "notify.json",
                {
                    "id": "notify_1",
                    "chat_key": "global",
                    "message": "Faltoobot updated",
                    "created_at": "2026-04-05T00:00:00+00:00",
                },
            )
        ],
    )

    async def fake_store_turn_locked(*args: object, **kwargs: Any) -> bool:
        stored.append(str(kwargs["question"]))
        return True

    async def fake_process_turn_locked(*args: object, **kwargs: Any) -> None:
        processed.append(Jid2String(cast(runtime.Turn, kwargs["turn"])["chat"]))
        if len(processed) == expected_targets:
            whatsapp_app.notifications_stop.set()

    monkeypatch.setattr(whatsapp_app, "append_user_turn", fake_store_turn_locked)
    monkeypatch.setattr(
        whatsapp_app.runtime, "process_turn_locked", fake_process_turn_locked
    )
    monkeypatch.setattr(
        whatsapp_app.notify_queue,
        "ack_notification",
        lambda path: processed.append("ack"),
    )
    monkeypatch.setattr(
        whatsapp_app.notify_queue,
        "requeue_notification",
        lambda path: processed.append("requeue"),
    )

    await whatsapp_app._start_polling_notifications()

    assert stored == ["# Background update\n\n## message\nFaltoobot updated"]
    assert processed == ["15555550123@s.whatsapp.net", "ack"]


@pytest.mark.anyio
async def test_start_polling_notifications_waits_until_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    connected = asyncio.Event()
    monkeypatch.setattr(whatsapp_app, "whatsapp_connected", connected)
    monkeypatch.setattr(whatsapp_app, "notifications_stop", asyncio.Event())
    monkeypatch.setattr(
        whatsapp_app.notify_queue, "recover_processing_notifications", lambda: 0
    )

    def fake_claim(_matches: object) -> list[object]:
        events.append("claim")
        whatsapp_app.notifications_stop.set()
        return []

    monkeypatch.setattr(whatsapp_app.notify_queue, "claim_notifications", fake_claim)

    poller = asyncio.create_task(whatsapp_app._start_polling_notifications())
    await asyncio.sleep(0)

    assert events == []

    connected.set()
    await poller

    assert events == ["claim"]


@pytest.mark.anyio
async def test_start_polling_notification_requeues_failure_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_whatsapp_connected(monkeypatch)
    events: list[str] = []
    notification = {
        "id": "notify_1",
        "chat_key": "15555550123@s.whatsapp.net",
        "message": "Check backups",
        "created_at": "2026-04-05T00:00:00+00:00",
    }

    monkeypatch.setattr(whatsapp_app, "notifications_stop", asyncio.Event())
    monkeypatch.setattr(
        whatsapp_app.notify_queue, "recover_processing_notifications", lambda: 0
    )
    monkeypatch.setattr(
        whatsapp_app.notify_queue,
        "claim_notifications",
        lambda _matches: [(tmp_path / "notify.json", notification)],
    )

    async def fail_process(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    def fake_requeue(_path: Path) -> None:
        events.append("requeue")
        whatsapp_app.notifications_stop.set()

    monkeypatch.setattr(whatsapp_app, "_process_notification_for_chat", fail_process)
    monkeypatch.setattr(whatsapp_app.notify_queue, "requeue_notification", fake_requeue)
    monkeypatch.setattr(
        whatsapp_app.notify_queue,
        "ack_notification",
        lambda _path: events.append("ack"),
    )

    await whatsapp_app._start_polling_notifications()

    assert events == ["requeue"]


STOP_CHAT_KEY = "15555550123@s.whatsapp.net"


@pytest.fixture
def stop_bdd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    ctx = SimpleNamespace(
        client=FakePresenceClient(),
        started=asyncio.Event(),
        resumed=asyncio.Event(),
        cancelled=False,
        response_calls=0,
    )
    monkeypatch.setattr(sessions, "app_root", lambda: tmp_path / ".faltoobot")
    monkeypatch.setattr(
        whatsapp_app, "config", make_config(tmp_path, allowed_chats={STOP_CHAT_KEY})
    )
    monkeypatch.setattr(whatsapp_app, "chats", defaultdict(whatsapp_app.ChatState))
    monkeypatch.setattr(whatsapp_app, "pending_albums", {})
    monkeypatch.setattr(whatsapp_app, "tasks", set())
    monkeypatch.setattr(whatsapp_app, "_refresh_bot_allowlists", lambda: None)
    return ctx


async def _send_stop_test_message(
    ctx: SimpleNamespace, text: str, message_id: str
) -> None:
    await whatsapp_app._handle_message(
        cast(NewAClient, ctx.client),
        fake_direct_event(message_id=message_id, text=text),
    )


@given("WhatsApp with a blocking model response")
def whatsapp_with_blocking_model_response(
    stop_bdd: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(whatsapp_app, "DEBOUNCE_SECONDS", 0)

    async def get_answer(session: sessions.Session) -> str:
        stop_bdd.response_calls += 1
        if stop_bdd.response_calls > 1:
            stop_bdd.resumed.set()
            return "Done"
        history = get_messages(session)
        history["messages"].extend(
            [
                {
                    "type": "function_call",
                    "name": "run_shell_call",
                    "arguments": '{"command":"sleep 30"}',
                    "call_id": "call_stop",
                },
                {"type": "message", "role": "user", "content": "# Background update"},
            ]
        )
        set_messages(session, history)
        stop_bdd.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stop_bdd.cancelled = True
            stop_bdd.reply_at_cancellation = stop_bdd.client.replies[-1]
            raise
        return ""

    monkeypatch.setattr(runtime, "get_answer", get_answer)


@when("the user checks status, stops the response, resumes, and stops pending work")
def user_stops_and_resumes_work(
    stop_bdd: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        await _send_stop_test_message(stop_bdd, "work on this", "prompt-1")
        await stop_bdd.started.wait()
        await _send_stop_test_message(stop_bdd, "/status", "status-1")
        await _send_stop_test_message(stop_bdd, "/stop", "stop-1")
        await _send_stop_test_message(stop_bdd, "new work", "prompt-2")
        await stop_bdd.resumed.wait()
        await whatsapp_app.chats[STOP_CHAT_KEY].response_task  # type: ignore
        monkeypatch.setattr(whatsapp_app, "DEBOUNCE_SECONDS", 60)
        await _send_stop_test_message(stop_bdd, "pending work", "prompt-3")
        stop_bdd.timer = whatsapp_app.chats[STOP_CHAT_KEY].debounce_timer
        await _send_stop_test_message(stop_bdd, "/stop", "stop-2")
        await _send_stop_test_message(stop_bdd, "/stop", "stop-3")

    asyncio.run(asyncio.wait_for(run(), timeout=2))


@then("commands respond immediately and only the requested responses run")
def commands_respond_and_work_is_cancelled(stop_bdd: SimpleNamespace) -> None:
    assert stop_bdd.cancelled
    assert stop_bdd.reply_at_cancellation == "Stopping response..."
    assert stop_bdd.client.replies[0].startswith("Faltoobot status")
    assert stop_bdd.client.replies[1:] == [
        "Stopping response...",
        "Stopped.",
        "Done",
        "Stopping response...",
        "Stopped.",
        "Stopping response...",
        "Nothing to stop.",
    ]
    expected_responses = 2
    assert stop_bdd.response_calls == expected_responses
    assert stop_bdd.timer.cancelled()
    assert whatsapp_app.chats[STOP_CHAT_KEY].debounce_timer is None


@then("tool history is repaired without losing notifications or user prompts")
def history_is_repaired_and_retained(stop_bdd: SimpleNamespace) -> None:
    messages = get_messages(get_session(chat_key=STOP_CHAT_KEY))["messages"]
    assert [item["type"] for item in messages] == [
        "message",
        "function_call",
        "function_call_output",
        "message",
        "message",
        "message",
        "message",
    ]
    assert messages[2]["call_id"] == messages[1]["call_id"]
    assert messages[2]["output"] == sessions.MISSING_FUNCTION_CALL_OUTPUT
    assert messages[4]["role"] == "developer"
    assert "clean up temporary processes" in messages[4]["content"][0]["text"]
    assert [item["content"] for item in messages if item.get("role") == "user"] == [
        "work on this",
        "# Background update",
        "new work",
        "pending work",
    ]


@given("an allowed group with a pending response")
def allowed_group_with_pending_response(
    stop_bdd: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop_bdd.group_key = "120363000000000000@g.us"
    whatsapp_app.config.allow_group_chats = {stop_bdd.group_key}
    monkeypatch.setattr(runtime, "BOT_IDENTITY_CACHE", {})
    stop_bdd.timer = FakeTimerHandle(lambda: None)
    whatsapp_app.chats[stop_bdd.group_key].debounce_timer = stop_bdd.timer  # type: ignore


@when(parsers.parse('a stop command mentions "{recipient}"'))
def stop_command_mentions_recipient(stop_bdd: SimpleNamespace, recipient: str) -> None:
    asyncio.run(
        whatsapp_app._handle_message(
            cast(NewAClient, stop_bdd.client),
            fake_group_event(
                text=f"@{recipient} /stop",
                mentioned_jids=[f"{recipient}@s.whatsapp.net"],
            ),
        )
    )


@then(parsers.parse('the pending response is "{outcome}"'))
def pending_response_outcome(stop_bdd: SimpleNamespace, outcome: str) -> None:
    cancelled = outcome == "cancelled"
    assert stop_bdd.timer.was_cancelled is cancelled
    assert stop_bdd.client.replies == (
        ["Stopping response...", "Stopped."] if cancelled else []
    )


@pytest.mark.anyio
async def test_notification_polling_survives_fleeting_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = asyncio.Event()

    class Connection(asyncio.Event):
        async def wait(self) -> bool:
            waiting.set()
            return await super().wait()

    connected = Connection()
    stop = asyncio.Event()
    monkeypatch.setattr(whatsapp_app, "whatsapp_connected", connected)
    monkeypatch.setattr(whatsapp_app, "notifications_stop", stop)
    monkeypatch.setattr(
        whatsapp_app.notify_queue, "recover_processing_notifications", lambda: 0
    )
    claims: list[bool] = []

    def claim(_matches: object) -> list[object]:
        claims.append(connected.is_set())
        stop.set()
        return []

    monkeypatch.setattr(whatsapp_app.notify_queue, "claim_notifications", claim)
    poller = asyncio.create_task(whatsapp_app._start_polling_notifications())
    await asyncio.wait_for(waiting.wait(), timeout=1)
    waiting.clear()
    connected.set()
    connected.clear()
    await asyncio.wait_for(waiting.wait(), timeout=1)
    connected.set()
    await asyncio.wait_for(poller, timeout=1)
    assert claims == [True]
