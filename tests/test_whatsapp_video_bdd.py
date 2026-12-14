import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from neonize.proto.Neonize_pb2 import JID, MessageSource
from neonize.proto.waCommon.WACommon_pb2 import MessageKey
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
from pytest_bdd import given, scenarios, then, when

from faltoobot import sessions
from faltoobot.config import Config
from faltoobot.whatsapp import runtime

scenarios("features/whatsapp_video.feature")


class _FakeVideoClient:
    async def download_any(self, _message: object) -> bytes:
        return b"mp4 bytes"


def _config(tmp_path: Path) -> Config:
    return Config(
        home=tmp_path,
        root=tmp_path / ".faltoobot",
        config_file=tmp_path / ".faltoobot/config.toml",
        log_file=tmp_path / ".faltoobot/faltoobot.log",
        sessions_dir=tmp_path / ".faltoobot/sessions",
        session_db=tmp_path / ".faltoobot/session.db",
        launch_agent=tmp_path / "agent.plist",
        run_script=tmp_path / "run.sh",
        openai_api_key="",
        openai_oauth="",
        openai_model="gpt-6.3-astra",
        openai_thinking="medium",
        openai_fast=False,
        openai_transcription_model="gpt-4o-transcribe",
        allow_group_chats=set(),
        allowed_chats={"210625246564581@lid"},
        bot_name="Faltoo",
        browser_binary="",
    )


def _event(message: Message, *, message_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        Message=message,
        Info=SimpleNamespace(
            ID=message_id,
            MessageSource=MessageSource(
                Chat=JID(User="210625246564581", Server="lid"),
                Sender=JID(User="210625246564581", Server="lid"),
                IsGroup=False,
            ),
            Message=MessageKey(ID=message_id),
        ),
    )


@pytest.fixture
def video_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(sessions, "app_root", lambda: tmp_path / ".faltoobot")
    return {"config": _config(tmp_path)}


@given("an allowlisted WhatsApp chat")
def allowlisted_chat(video_ctx: dict[str, Any]) -> None:
    video_ctx["session"] = sessions.get_session(chat_key="210625246564581@lid")


@when("the user sends an 18-second video with a caption")
def send_video_with_caption(video_ctx: dict[str, Any]) -> None:
    message = Message()
    video = message.videoMessage
    video.mimetype = "video/mp4"
    video.fileLength = int(4.5 * 1024 * 1024)
    video.seconds = 18
    video.caption = "How can I get more sunlight on this lawn?"
    video_ctx["expected_file"] = ".whatsapp/vid-1.mp4"
    video_ctx["turn"] = asyncio.run(
        runtime.get_turn_locked(
            cast(Any, _FakeVideoClient()),
            cast(Any, _event(message, message_id="vid-1")),
            config=video_ctx["config"],
            session=video_ctx["session"],
            pending_albums={},
        )
    )


@when("the user sends a video note replying to an earlier message")
def send_video_note_reply(video_ctx: dict[str, Any]) -> None:
    message = Message()
    video = message.ptvMessage
    video.mimetype = "video/mp4"
    video.seconds = 7
    video.contextInfo.quotedMessage.conversation = "Show me the garden"
    video_ctx["expected_file"] = ".whatsapp/ptv-1.mp4"
    video_ctx["turn"] = asyncio.run(
        runtime.get_turn_locked(
            cast(Any, _FakeVideoClient()),
            cast(Any, _event(message, message_id="ptv-1")),
            config=video_ctx["config"],
            session=video_ctx["session"],
            pending_albums={},
        )
    )


@then("the video is saved in the session workspace")
def video_saved(video_ctx: dict[str, Any]) -> None:
    payload = asyncio.run(sessions.get_messages(video_ctx["session"]))
    saved = Path(payload["workspace"]) / video_ctx["expected_file"]
    assert saved.read_bytes() == b"mp4 bytes"


@then("the turn prompt includes the caption and video metadata")
def prompt_includes_caption_and_metadata(video_ctx: dict[str, Any]) -> None:
    turn = video_ctx["turn"]
    assert turn is not None
    assert turn["prompt"] == (
        "How can I get more sunlight on this lawn?\n\n"
        "User has sent a video named .whatsapp/vid-1.mp4 of 4.5mb (18s)."
    )


@then("the turn prompt includes the quoted message and video metadata")
def prompt_includes_quote_and_metadata(video_ctx: dict[str, Any]) -> None:
    turn = video_ctx["turn"]
    assert turn is not None
    assert "> Show me the garden" in turn["prompt"]
    assert (
        "User has sent a video named .whatsapp/ptv-1.mp4 of 9 bytes (7s)."
        in turn["prompt"]
    )
