import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PIL import Image
from openai.types.responses.response_output_item import ImageGenerationCall
from pytest_bdd import given, scenarios, then, when

from faltoobot import gpt_utils, migrate, sessions
from faltoobot.config import Config
from faltoobot.gpt_utils import IMAGE_PATH_KEY, MessageHistory

scenarios("features/session_history_size.feature")


def _make_config(tmp_path: Path) -> Config:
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
        openai_api_key="",
        openai_oauth="",
        openai_model="gpt-5.6-sol",
        openai_thinking="high",
        openai_fast=False,
        openai_transcription_model="gpt-4o-transcribe",
        allow_group_chats=set(),
        allowed_chats=set(),
        bot_name="Faltoo",
        browser_binary="",
    )


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    monkeypatch.setattr(sessions, "app_root", lambda: tmp_path / ".faltoobot")
    monkeypatch.setattr(
        sessions,
        "build_config",
        lambda: SimpleNamespace(openai_model="gpt-5", openai_oauth=""),
    )
    monkeypatch.setattr(sessions, "get_system_instructions", lambda *_: "system prompt")
    return {"tmp_path": tmp_path}


@given("a session with earlier turns before an auto-compaction reply")
def session_with_earlier_turns(
    ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    session = sessions.get_session(chat_key="123@lid")
    messages_json = asyncio.run(sessions.get_messages(session))
    messages_json["messages"] = [
        {"type": "message", "role": "user", "content": "old question"},
        {"type": "message", "role": "assistant", "content": "old answer"},
        {"type": "message", "role": "user", "content": "current question"},
    ]
    asyncio.run(sessions.set_messages(session, messages_json))

    async def compacting_reply(**kwargs: Any):
        history = cast(MessageHistory, kwargs["input"])
        history.append(
            {"type": "compaction", "id": "cmp_1", "encrypted_content": "summary"}
        )
        yield SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(output=[SimpleNamespace(type="compaction")]),
        )

    monkeypatch.setattr(sessions, "_get_streaming_reply", compacting_reply)
    ctx["session"] = session


@when("an answer turn triggers auto-compaction")
def trigger_auto_compaction(ctx: dict[str, Any]) -> None:
    async def run() -> None:
        session = cast(sessions.Session, ctx["session"])
        async for _ in sessions.get_answer_streaming(session):
            pass

    asyncio.run(run())


@then("pre-compaction items are moved to an archive file")
def pre_compaction_archived(ctx: dict[str, Any]) -> None:
    session = cast(sessions.Session, ctx["session"])
    archives = list(session.session_dir.glob("messages.archive.*.json"))
    assert len(archives) == 1
    archived = json.loads(archives[0].read_text(encoding="utf-8"))
    assert [m["content"] for m in archived["messages"]] == [
        "old question",
        "old answer",
    ]


@then("the active messages file keeps only the post-compaction window")
def active_keeps_post_compaction(ctx: dict[str, Any]) -> None:
    session = cast(sessions.Session, ctx["session"])
    active = asyncio.run(sessions.get_messages(session))["messages"]
    assert [m.get("type") for m in active] == ["message", "compaction"]
    assert active[0]["content"] == "current question"


@given("a session with a generated image response")
def session_with_generated_image(
    ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = cast(Path, ctx["tmp_path"])
    img_path = tmp_path / "src.png"
    Image.new("RGB", (4, 4), color="green").save(img_path)
    raw_bytes = img_path.read_bytes()
    encoded = base64.b64encode(raw_bytes).decode("ascii")
    image_call = ImageGenerationCall(
        id="ig_1", result=encoded, status="completed", type="image_generation_call"
    )

    async def fake_reply(**kwargs: Any):
        history = cast(MessageHistory, kwargs["input"])
        history.append(
            {
                "type": "image_generation_call",
                "id": image_call.id,
                "status": image_call.status,
                "result": image_call.result,
            }
        )
        yield SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(output=[image_call], output_text=""),
        )

    monkeypatch.setattr(sessions, "_get_streaming_reply", fake_reply)
    workspace = tmp_path / "ws"
    ctx["workspace"] = workspace
    ctx["encoded"] = encoded
    ctx["session"] = sessions.get_session(chat_key="123@lid", workspace=workspace)


@when("the assistant generates an image")
def run_image_turn(ctx: dict[str, Any]) -> None:
    async def run() -> None:
        session = cast(sessions.Session, ctx["session"])
        await sessions.append_user_turn(session, question="draw")
        async for _ in sessions.get_answer_streaming(session):
            pass

    asyncio.run(run())


@then("messages.json stores the image path instead of inline base64")
def messages_stores_image_path(ctx: dict[str, Any]) -> None:
    session = cast(sessions.Session, ctx["session"])
    raw = session.messages_path.read_text(encoding="utf-8")
    assert cast(str, ctx["encoded"]) not in raw
    image_item = next(
        m
        for m in asyncio.run(sessions.get_messages(session))["messages"]
        if m.get("type") == "image_generation_call"
    )
    assert "result" not in image_item
    assert image_item[IMAGE_PATH_KEY].startswith(".generated-images/")


@then("trimming history for a follow-up hydrates the image bytes from disk")
def trimming_hydrates_image(ctx: dict[str, Any]) -> None:
    session = cast(sessions.Session, ctx["session"])
    workspace = cast(Path, ctx["workspace"])
    stored = asyncio.run(sessions.get_messages(session))["messages"]
    # Without workspace, unhydratable image calls are dropped rather than sent without result.
    assert not any(
        m.get("type") == "image_generation_call" for m in gpt_utils.trim_input(stored)
    )
    trimmed = gpt_utils.trim_input(stored, workspace=workspace)
    image_item = next(m for m in trimmed if m.get("type") == "image_generation_call")
    assert image_item["result"] == ctx["encoded"]
    assert IMAGE_PATH_KEY not in image_item


@given("an existing normalized session")
def existing_normalized_session(ctx: dict[str, Any]) -> None:
    session = sessions.get_session(chat_key="123@lid")
    ctx["session"] = session
    ctx["inode"] = session.messages_path.stat().st_ino


@when("get_session is called again")
def reopen_session(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    session = cast(sessions.Session, ctx["session"])
    monkeypatch.setattr(
        sessions.orjson,
        "loads",
        lambda *_args, **_kwargs: pytest.fail(
            "get_session should not parse messages.json"
        ),
    )
    sessions.get_session(chat_key=session.chat_key, session_id=session.session_id)


@then("messages.json is not rewritten")
def messages_not_rewritten(ctx: dict[str, Any]) -> None:
    session = cast(sessions.Session, ctx["session"])
    assert session.messages_path.stat().st_ino == ctx["inode"]


@given("a legacy messages.json with pre-compaction turns and an inline generated image")
def legacy_bloated_messages(ctx: dict[str, Any]) -> None:
    tmp_path = cast(Path, ctx["tmp_path"])
    config = _make_config(tmp_path)
    workspace = tmp_path / "mig_ws"
    workspace.mkdir(parents=True)
    path = config.sessions_dir / "chat" / "sess" / "messages.json"
    path.parent.mkdir(parents=True)
    encoded = base64.b64encode(b"fake-png").decode("ascii")
    payload = {
        "id": "sess",
        "chat_key": "chat",
        "workspace": str(workspace),
        "system_prompt": "",
        "message_ids": [],
        "messages": [
            {"type": "message", "role": "user", "content": "ancient"},
            {"type": "message", "role": "user", "content": "recent"},
            {"type": "compaction", "id": "cmp_1", "encrypted_content": "blob"},
            {
                "type": "image_generation_call",
                "id": "ig_legacy",
                "status": "completed",
                "result": encoded,
            },
        ],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    ctx["config"] = config
    ctx["path"] = path
    ctx["workspace"] = workspace
    ctx["encoded"] = encoded


@when("session cleanup migrations run")
def run_cleanup_migrations(ctx: dict[str, Any]) -> None:
    ctx["changes"] = migrate.main(cast(Config, ctx["config"]))


@then("pre-compaction items are archived and inline generated images are offloaded")
def legacy_archived_and_offloaded(ctx: dict[str, Any]) -> None:
    path = cast(Path, ctx["path"])
    workspace = cast(Path, ctx["workspace"])
    assert ctx["changes"] == ["migration:compact-session-histories"]
    archives = list(path.parent.glob("messages.archive.*.json"))
    assert len(archives) == 1
    archived = json.loads(archives[0].read_text(encoding="utf-8"))
    assert [m["content"] for m in archived["messages"]] == ["ancient"]

    updated = json.loads(path.read_text(encoding="utf-8"))
    assert cast(str, ctx["encoded"]) not in path.read_text(encoding="utf-8")
    image_item = next(
        m for m in updated["messages"] if m.get("type") == "image_generation_call"
    )
    saved = workspace / image_item[IMAGE_PATH_KEY]
    assert saved.read_bytes() == b"fake-png"
