import asyncio
import hashlib
import logging
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, ParamSpec, TypedDict, TypeVar, cast
from uuid import uuid4

import orjson

from openai import AsyncOpenAI, omit
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseFunctionToolCallOutputItem,
    ResponseOutputItem,
    ResponseOutputMessage,
    ResponseOutputText,
)
from openai.types.responses.response_output_item import ImageGenerationCall

from faltoobot.config import Config, app_root, build_config
from faltoobot.gpt_utils import (
    IMAGE_PATH_KEY,
    MessageHistory,
    STANDALONE_COMPACTION_KEY,
    StreamingReplyItem,
    Tool,
    get_compaction_start_index,
    get_openai_client,
    get_streaming_reply,
    trim_input,
)
from faltoobot.images import (
    generated_image_markdown,
    inline_image_item,
    save_generated_image,
    upload_attachment,
)
from faltoobot.instructions import get_system_instructions
from faltoobot.mcp import get_mcp_tools
from faltoobot.openai_auth import inlines_uploads, uses_chatgpt_oauth, uses_openrouter
from faltoobot.prompts.coding_agent import DEVELOPER_PROMPT
from faltoobot.skills import get_load_skill_tool
from faltoobot.tools import (
    get_generate_image_tool,
    get_load_image_tool,
    get_run_shell_call_tool,
)
from faltoobot.websockets import invalidate_history as invalidate_websocket_history
from faltoobot.websockets import prewarm as websocket_prewarm
from faltoobot.websockets import streaming_reply as websocket_streaming_reply

MESSAGES_FILE = "messages.json"
LAST_USED_FILE = "last_used"
WORKSPACE_DIR = "workspace"

logger = logging.getLogger("faltoobot")


class MessagesJson(TypedDict):
    id: str
    chat_key: str
    workspace: str
    system_prompt: str
    messages: MessageHistory
    message_ids: list[str]


Attachment = str | Path


@dataclass
class Session:
    chat_key: str
    session_id: str

    @property
    def chat_root(self) -> Path:
        return _chat_root(self.chat_key)

    @property
    def session_dir(self) -> Path:
        return self.chat_root / _validate_session_id(self.session_id)

    @property
    def messages_path(self) -> Path:
        return self.session_dir / MESSAGES_FILE


def _validate_chat_key(chat_key: str) -> str:
    if not chat_key or chat_key in {".", ".."} or "/" in chat_key:
        raise ValueError(f"Invalid chat key: {chat_key!r}")
    return chat_key


def _validate_session_id(session_id: str) -> str:
    if not session_id or session_id in {".", ".."} or "/" in session_id:
        raise ValueError(f"Invalid session id: {session_id!r}")
    return session_id


def _chat_root(chat_key: str) -> Path:
    return app_root() / "sessions" / _validate_chat_key(chat_key)


def get_dir_chat_key(workspace: Path, *, is_sub_agent: bool = False) -> str:
    resolved = workspace.resolve()
    name = resolved.name or "root"
    digest = hashlib.md5(str(resolved).encode("utf-8")).hexdigest()[-6:]
    prefix = "sub-agent" if is_sub_agent else "code"
    return f"{prefix}@{name}-{digest}"


def _get_new_message_history(chat_key: str) -> MessageHistory:
    # WhatsApp and sub-agent chats use their own instructions.
    if not chat_key.startswith("code@"):
        return []
    return [{"type": "message", "role": "developer", "content": DEVELOPER_PROMPT}]


def _normalized_messages_json(
    chat_key: str,
    session_id: str,
    session_dir: Path,
    payload: dict[str, Any],
    workspace: Path | None = None,
) -> MessagesJson:
    """Fill defaults for missing session fields and bind the payload to chat_key and session_id."""
    if workspace is None:
        saved_workspace = payload.get("workspace")
        workspace = (
            Path(saved_workspace)
            if isinstance(saved_workspace, str)
            else session_dir / WORKSPACE_DIR
        )
    else:
        workspace = workspace.expanduser()

    system_prompt = payload.get("system_prompt")
    return {
        "id": session_id,
        "chat_key": chat_key,
        "workspace": str(workspace),
        "system_prompt": system_prompt if isinstance(system_prompt, str) else "",
        "messages": list(payload.get("messages", _get_new_message_history(chat_key))),
        "message_ids": [item for item in payload.get("message_ids", [])],
    }


def write_atomic(path: Path, value: str | bytes | Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(value, Mapping):
        # comment: compact UTF-8 JSON via orjson cuts file size, peak RAM, and serialization time.
        raw = orjson.dumps(value) + b"\n"
    elif isinstance(value, str):
        raw = value.encode("utf-8")
    else:
        raw = value
    temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    temp.write_bytes(raw)
    temp.replace(path)


def _get_last_used_session_id(chat_key: str) -> str | None:
    chat_root = _chat_root(chat_key)
    try:
        session_id = _validate_session_id(
            (chat_root / LAST_USED_FILE).read_text(encoding="utf-8").strip()
        )
    except (OSError, ValueError):
        session_id = None

    if session_id and (chat_root / session_id / MESSAGES_FILE).exists():
        return session_id

    for path in chat_root.glob(f"*/{MESSAGES_FILE}"):
        logger.warning("Missing last_used for %s; using %s", chat_key, path.parent.name)
        return path.parent.name
    return None


def set_last_used(session: Session) -> None:
    last_used_path = session.chat_root / LAST_USED_FILE
    target = f"{_validate_session_id(session.session_id)}\n"
    try:
        if last_used_path.read_text(encoding="utf-8") == target:
            return
    except OSError:
        pass
    write_atomic(last_used_path, target)


def get_session(
    chat_key: str,
    session_id: str | None = None,
    workspace: Path | None = None,
) -> Session:
    chat_key = _validate_chat_key(chat_key)
    session_id = _validate_session_id(
        session_id or _get_last_used_session_id(chat_key) or str(uuid4())
    )
    session = Session(chat_key=chat_key, session_id=session_id)
    session_dir = session.session_dir
    messages_path = session.messages_path
    messages_exists = messages_path.exists()
    if messages_exists and workspace is None:
        # comment: existing sessions do not need full JSON parsing just to open them.
        set_last_used(session)
        return session
    # comment: load saved state, normalize it, then ensure the workspace and message file exist.
    messages_payload = (
        orjson.loads(messages_path.read_bytes()) if messages_exists else {}
    )
    messages_json = _normalized_messages_json(
        chat_key,
        session_id,
        session_dir,
        messages_payload,
        workspace,
    )
    session_dir.mkdir(parents=True, exist_ok=True)
    workspace_path = Path(messages_json["workspace"])
    workspace_path.mkdir(parents=True, exist_ok=True)
    # comment: new workspaces should always have AGENTS.md so long-term notes have a stable home.
    (workspace_path / "AGENTS.md").touch(exist_ok=True)
    if not messages_exists or messages_payload != messages_json:
        write_atomic(messages_path, messages_json)
    set_last_used(session)
    return session


def set_session_name(session: Session, name: str) -> None:
    new_session_id = _validate_session_id(name.strip() or str(uuid4()))
    if new_session_id == session.session_id:
        return

    old_session_dir = session.session_dir
    new_session_dir = session.chat_root / new_session_id
    if new_session_dir.exists():
        raise ValueError(f"Session already exists: {new_session_id}")

    try:
        was_last_used = (session.chat_root / LAST_USED_FILE).read_text(
            encoding="utf-8"
        ).strip() == session.session_id
    except OSError:
        # comment: old histories may not have an explicit last-used marker yet.
        was_last_used = False

    # comment: rename the whole folder so the session id is the user-visible name.
    old_session_dir.rename(new_session_dir)
    # comment: mutate the current session so active streams keep writing to the renamed folder.
    session.session_id = new_session_id
    if was_last_used:
        # comment: preserve the current-session marker across rename.
        set_last_used(session)


def _session_label(session_id: str, messages_path: Path) -> str:
    updated_at = datetime.fromtimestamp(messages_path.stat().st_mtime)
    return f"{session_id} - {updated_at.day} {updated_at:%b}"


def list_sessions(chat_key: str) -> list[dict[str, str]]:
    chat_key = _validate_chat_key(chat_key)
    last_used = _get_last_used_session_id(chat_key)
    message_paths = list(_chat_root(chat_key).glob(f"*/{MESSAGES_FILE}"))
    message_paths.sort(
        key=lambda path: (path.parent.name != last_used, -path.stat().st_mtime)
    )
    return [
        {
            "id": path.parent.name,
            "name": _session_label(path.parent.name, path),
        }
        for path in message_paths
    ]


P = ParamSpec("P")
R = TypeVar("R")


def to_thread(
    func: Callable[P, R],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """Run a blocking function in a worker thread, finishing before propagating cancellation."""

    @wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
        cancelled: asyncio.CancelledError | None = None
        # comment: cancelling `asyncio.to_thread` stops awaiting immediately while the worker
        # thread keeps running. Wait for the thread to finish before re-raising cancellation
        # so an in-flight disk write cannot outlive the caller's lock and overwrite a newer turn.
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None:
            raise cancelled
        return result

    return wrapper


@to_thread
def get_messages(session: Session) -> MessagesJson:
    messages_path = session.messages_path
    payload = orjson.loads(messages_path.read_bytes()) if messages_path.exists() else {}
    if not payload:
        get_session(chat_key=session.chat_key, session_id=session.session_id)
        payload = orjson.loads(messages_path.read_bytes())
    return _normalized_messages_json(
        session.chat_key,
        session.session_id,
        session.session_dir,
        payload,
    )


async def get_last_usage(session: Session) -> dict[str, Any] | None:
    for item in reversed((await get_messages(session))["messages"]):
        if not isinstance(item, dict):
            continue
        usage = item.get("usage")
        if isinstance(usage, dict):
            return cast(dict[str, Any], usage)
    return None


async def _compact_codex_history(
    client: AsyncOpenAI,
    *,
    model: str,
    input_items: MessageHistory,
    instructions: str,
    prompt_cache_key: str,
) -> MessageHistory:
    """Compact Codex OAuth history through the streamed Responses API.

    The request ends with `compaction_trigger`; its compacted window arrives as one
    `response.output_item.done` compaction item before `response.completed`.
    """
    stream = await client.responses.create(
        model=model,
        input=cast(Any, [*input_items, {"type": "compaction_trigger"}]),
        instructions=instructions or omit,
        prompt_cache_key=prompt_cache_key,
        store=False,
        stream=True,
    )
    output: MessageHistory = []
    completed = False
    async with stream:
        async for event in stream:
            if event.type == "response.completed":
                completed = True
            elif event.type == "response.output_item.done":
                item = getattr(event, "item", None)
                item = item.to_dict() if hasattr(item, "to_dict") else item
                if isinstance(item, dict) and item.get("type") == "compaction":
                    output.append(item)

    if not completed or len(output) != 1:
        raise ValueError(
            "Codex compaction did not return one completed compaction item"
        )
    return output


async def compact_message_history(session: Session) -> bool:
    config = build_config()
    messages_json = await get_messages(session)
    if not messages_json["messages"] or messages_json[
        "messages"
    ] == _get_new_message_history(session.chat_key):
        # New coding sessions contain only guidance, not a conversation to compact.
        return False

    # comment: OpenRouter has no Responses compaction endpoint.
    if uses_openrouter(config):
        raise ValueError("Compaction is not supported for OpenRouter models.")

    workspace = Path(messages_json["workspace"])
    instructions = get_system_instructions(config, session.chat_key, workspace)
    codex_oauth = uses_chatgpt_oauth(config)
    input_items = trim_input(
        messages_json["messages"],
        replace_unavailable_uploads=codex_oauth,
        workspace=workspace,
    )
    client = get_openai_client(config)
    try:
        if codex_oauth:
            raw_output = await _compact_codex_history(
                client,
                model=config.openai_model,
                input_items=input_items,
                instructions=instructions,
                prompt_cache_key=messages_json["id"],
            )
        else:
            compacted = await client.responses.compact(
                model=config.openai_model,
                input=cast(Any, input_items),
                instructions=instructions or omit,
                prompt_cache_key=messages_json["id"],
            )
            raw_output = compacted.output
    finally:
        await client.close()

    output: MessageHistory = []
    for raw_item in raw_output:
        item = raw_item if isinstance(raw_item, dict) else raw_item.to_dict()
        if not isinstance(item, dict):
            # comment: compaction output should be a response input item.
            raise TypeError(f"Expected compacted item dict, got {type(item).__name__}")
        if item.get("type") == "compaction":
            # comment: standalone compact output must be replayed as one canonical window.
            item = {**item, STANDALONE_COMPACTION_KEY: True}
        output.append(item)
    if not output:
        # comment: avoid losing history if the compaction endpoint returns no window.
        return False

    messages_json["system_prompt"] = instructions
    # comment: create an archive snapshot file before replacing messages.json.
    await set_messages(
        session,
        messages_json,
        path=session.session_dir / f"messages.archive.{uuid4().hex}.json",
    )
    messages_json["messages"] = output + _get_new_message_history(session.chat_key)
    await set_messages(session, messages_json)
    return True


@to_thread
def set_messages(
    session: Session,
    messages_json: MessagesJson,
    *,
    path: Path | None = None,
) -> None:
    write_atomic(path or session.messages_path, messages_json)


async def _upload_attachments(
    attachments: Sequence[Attachment],
    workspace: Path,
    config: Config,
) -> list[dict[str, Any]]:
    if inlines_uploads(config):
        # comment: Codex OAuth and OpenRouter cannot read platform file uploads.
        # Inline images keep attachments working there.
        return [
            inline_image_item(workspace, source).to_dict() for source in attachments
        ]

    client = AsyncOpenAI(api_key=config.openai_api_key)
    try:
        return [
            (await upload_attachment(client, workspace, source)).to_dict()
            for source in attachments
        ]
    finally:
        await client.close()


def _output_text(response: Response, output: list[ResponseOutputItem]) -> str:
    try:
        output_text = getattr(response, "output_text", "")
    except TypeError:
        # comment: OpenAI SDK output_text can crash when response.output is None.
        output_text = ""
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()

    for item in reversed(output):
        if not isinstance(item, ResponseOutputMessage):
            continue
        text = "".join(
            part.text for part in item.content if isinstance(part, ResponseOutputText)
        ).strip()
        if text:
            return text
    return ""


def generated_image_developer_message(path: str) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "developer",
        "content": [
            {
                "type": "input_text",
                "text": generated_image_markdown(path),
            }
        ],
    }


def _append_generated_image_messages(
    messages: MessageHistory, output: list[ResponseOutputItem], workspace: Path
) -> str:
    # Completed output has already been appended as the current history suffix.
    output_start = len(messages) - len(output)
    images = [
        (output_start + offset, item, item.result)
        for offset, item in enumerate(output)
        if isinstance(item, ImageGenerationCall) and isinstance(item.result, str)
    ]
    for index, item, _ in images:
        if not 0 <= index < len(messages) or messages[index].get("id") != item.id:
            # A transport ordering bug must fail instead of corrupting saved history.
            raise ValueError("Generated image output is not in the history suffix")

    saved = [
        (index, save_generated_image(result, workspace)) for index, _, result in images
    ]
    # Replace inline base64 with the saved file path; insert developer notes backwards.
    for index, path in reversed(saved):
        messages[index].pop("result", None)
        messages[index][IMAGE_PATH_KEY] = path
        messages.insert(index + 1, generated_image_developer_message(path))

    return "".join(f"\n\n{generated_image_markdown(path)}" for _, path in saved)


def _tool_image_markdown(
    messages: MessageHistory, result: ResponseFunctionToolCallOutputItem
) -> str:
    # comment: calls are saved before their outputs; bare fake events have no call id.
    call = next(
        (
            item
            for item in reversed(messages)
            if item.get("type") == "function_call"
            and item.get("call_id") == getattr(result, "call_id", None)
        ),
        {},
    )
    output = str(result.output)
    # comment: `generate_image` returns image markdown on success and plain text on errors.
    if call.get("name") == "generate_image" and output.startswith("!["):
        return f"\n\n{output}"
    return ""


async def append_user_turn(
    session: Session,
    *,
    question: str,
    attachments: Sequence[Attachment] | None = None,
    message_ids: Sequence[str] = (),
) -> bool:
    config = build_config()
    # comment: load the current session payload and skip fully-duplicate message ids.
    messages_json = await get_messages(session)
    fresh_message_ids = [
        item for item in message_ids if item not in messages_json["message_ids"]
    ]
    if message_ids and not fresh_message_ids:
        logger.info(
            "Skipping duplicate user turn; message_ids=%s",
            len(message_ids),
        )
        return False

    # comment: convert the user turn into the exact content shape expected by the model.
    workspace = Path(messages_json["workspace"])
    text = question.strip()
    if attachments:
        content: str | list[dict[str, Any]] = []
        if text:
            content.append({"type": "input_text", "text": text})
        content.extend(await _upload_attachments(attachments, workspace, config))
        if not content:
            raise ValueError("Question or attachments required")
    else:
        if not text:
            raise ValueError("Question or attachments required")
        content = text

    # comment: append the normalized user turn and persist the updated session history.
    messages_json["messages"].append(
        {
            "type": "message",
            "role": "user",
            "content": content,
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
    )
    messages_json["message_ids"].extend(fresh_message_ids)
    await set_messages(session, messages_json)
    logger.info(
        "Appended user turn; attachments=%s message_ids=%s",
        len(attachments or ()),
        len(fresh_message_ids),
    )
    return True


def _session_tools(messages_json: MessagesJson, config: Config) -> list[Tool]:
    workspace = Path(messages_json["workspace"])
    chat_key = messages_json["chat_key"]
    tools: list[Tool] = [
        get_run_shell_call_tool(workspace),
        get_load_image_tool(workspace),
    ]
    available_skills, load_skill_tool = get_load_skill_tool(
        workspace,
        chat_key=chat_key,
    )
    if available_skills:
        tools.append(load_skill_tool)
    if uses_chatgpt_oauth(config):
        # comment: hosted image_generation is skipped for Codex OAuth in `_cloud_tools`.
        tools.append(get_generate_image_tool(workspace))
    tools.extend(get_mcp_tools(config))
    return tools


async def _get_streaming_reply(  # noqa: PLR0913
    *,
    config: Config,
    instructions: str,
    input: MessageHistory,
    tools: list[Tool],
    prompt_cache_key: str,
    workspace: Path | None = None,
) -> AsyncIterator[StreamingReplyItem]:
    # comment: OpenRouter has no websocket transport, so it always streams over HTTP.
    if (
        not uses_openrouter(config)
        and getattr(config, "openai_websocket", False)
        and (config.openai_api_key or config.openai_oauth)
    ):
        async for item in websocket_streaming_reply(
            config,
            instructions=instructions,
            input=input,
            tools=tools,
            prompt_cache_key=prompt_cache_key,
            workspace=workspace,
        ):
            yield item
        return

    async for item in get_streaming_reply(
        config,
        instructions=instructions,
        input=input,
        tools=tools,
        prompt_cache_key=prompt_cache_key,
        workspace=workspace,
    ):
        yield item


async def get_answer_streaming(
    session: Session,
) -> AsyncIterator[StreamingReplyItem]:
    """Stream one assistant response and persist updates to messages.json."""
    logger.info("Starting answer stream")
    config = build_config()
    messages_json = await get_messages(session)
    workspace = Path(messages_json["workspace"])
    tools = _session_tools(messages_json, config)

    instructions = get_system_instructions(config, session.chat_key, workspace)
    if messages_json["system_prompt"] != instructions:
        messages_json["system_prompt"] = instructions
        await set_messages(session, messages_json)

    async for event in _get_streaming_reply(
        config=config,
        instructions=instructions,
        input=messages_json["messages"],
        tools=tools,
        prompt_cache_key=messages_json["id"],
        workspace=workspace,
    ):
        image_markdown = ""
        if event.type == "response.completed":
            completed = cast(ResponseCompletedEvent, event)
            output = cast(
                list[ResponseOutputItem],
                completed.response.output
                or getattr(completed.response, "codex_output", []),
            )
            image_markdown = _append_generated_image_messages(
                messages_json["messages"], output, workspace
            )
            archived = False
            # Auto-compaction can discard the original developer message and obsoletes earlier items.
            if any(item.type == "compaction" for item in output):
                messages = messages_json["messages"]
                cut = get_compaction_start_index(messages)
                if cut > 0:
                    await set_messages(
                        session,
                        {**messages_json, "messages": messages[:cut]},
                        path=session.session_dir
                        / f"messages.archive.{uuid4().hex}.json",
                    )
                    # comment: mutate in-place so active streaming transports keep the same list reference.
                    del messages[:cut]
                    archived = True
                messages.extend(_get_new_message_history(session.chat_key))
            if (image_markdown or archived) and getattr(
                config, "openai_websocket", False
            ):
                # Middle insertions or prefix pruning invalidate the websocket's cached history prefix.
                invalidate_websocket_history(
                    messages_json["id"], len(messages_json["messages"])
                )

        if event.type == "function_call_output":
            image_markdown = _tool_image_markdown(
                messages_json["messages"],
                cast(ResponseFunctionToolCallOutputItem, event),
            )

        if event.type in {"function_call_output", "response.completed"}:
            await set_messages(session, messages_json)
        if image_markdown:
            yield cast(
                StreamingReplyItem,
                SimpleNamespace(
                    type="faltoobot.generated_image",
                    delta=image_markdown,
                ),
            )
        yield event

    logger.info("Finished answer stream")


async def prewarm_openai_websocket(session: Session) -> None:
    config = build_config()
    if not getattr(config, "openai_websocket", False):
        return
    # comment: Only authenticated OpenAI/Codex sessions can prewarm a websocket.
    if uses_openrouter(config) or not (config.openai_api_key or config.openai_oauth):
        return
    messages_json = await get_messages(session)
    workspace = Path(messages_json["workspace"])
    try:
        await websocket_prewarm(
            config,
            instructions=get_system_instructions(config, session.chat_key, workspace),
            input=messages_json["messages"],
            tools=_session_tools(messages_json, config),
            prompt_cache_key=messages_json["id"],
            workspace=workspace,
        )
    except Exception:
        logger.exception("OpenAI websocket prewarm failed")
        raise


async def get_answer(session: Session) -> str:
    # Completion text arrives after generated-image events.
    answer = ""
    generated_images = ""
    async for event in get_answer_streaming(session):
        if event.type == "response.completed":
            completed = cast(ResponseCompletedEvent, event)
            output = cast(
                list[ResponseOutputItem],
                completed.response.output
                or getattr(completed.response, "codex_output", []),
            )
            answer = _output_text(completed.response, output)
        elif event.type == "faltoobot.generated_image":
            generated_images += str(getattr(event, "delta", ""))
    return f"{answer}{generated_images}".strip()
