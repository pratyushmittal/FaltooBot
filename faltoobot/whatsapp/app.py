import asyncio
import logging
import signal
from collections import defaultdict
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from neonize.aioze.client import NewAClient
from neonize.aioze.events import (
    ConnectFailureEv,
    ConnectedEv,
    DisconnectedEv,
    LoggedOutEv,
    MessageEv,
    PairStatusEv,
)
from neonize.utils.jid import Jid2String, build_jid

from faltoobot import claude_cli, notify_queue
from faltoobot.config import (
    Config,
    build_config,
    load_toml,
    merge_config,
    normalize_chat,
)
from faltoobot.sessions import (
    Session,
    append_user_turn,
    get_messages,
    get_session,
    record_interrupted_response,
)

from . import login, runtime

logger = logging.getLogger("faltoobot")
DEBOUNCE_SECONDS = 3.0

__all__ = ["main"]

config: Config = build_config()
client = NewAClient(str(config.session_db))
tasks: set[asyncio.Task[Any]] = set()


@dataclass
class ChatState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    debounce_timer: asyncio.TimerHandle | None = None
    response_task: asyncio.Task[None] | None = None


chats: dict[str, ChatState] = defaultdict(ChatState)


async def _stop_response(session: Session) -> bool:
    chat = chats[session.chat_key]
    timer = chat.debounce_timer
    if timer is not None:
        timer.cancel()
        chat.debounce_timer = None
    task = chat.response_task
    if task is None or task.done():
        # comment: a turn Claude started by itself has no response task to cancel.
        return await claude_cli.interrupt(session) or timer is not None
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    record_interrupted_response(session)
    return True


pending_albums: dict[str, runtime.PendingAlbum] = {}
notifications_stop = asyncio.Event()
whatsapp_connected = asyncio.Event()
_allowlists_config_marker: tuple[str, int] | None = None


def _refresh_bot_allowlists() -> None:
    global _allowlists_config_marker
    path = config.config_file
    if not path.exists():
        # comment: tests and first-run setups may provide an in-memory config only.
        return
    marker = (path.as_posix(), path.stat().st_mtime_ns)
    if marker == _allowlists_config_marker:
        # comment: most messages arrive without config edits, so skip reparsing.
        return
    bot = merge_config(load_toml(path))["bot"]
    # comment: allowlists are often edited while the WhatsApp service is running.
    config.allow_group_chats = set(bot["allow_group_chats"])
    config.allowed_chats = set(bot["allowed_chats"])
    _allowlists_config_marker = marker


async def on_exit() -> None:
    logger.info("Stopping Faltoobot")
    notifications_stop.set()
    for chat in chats.values():
        if chat.debounce_timer is not None:
            chat.debounce_timer.cancel()
    for task in list(tasks):
        task.cancel()
    await claude_cli.stop_all()
    await client.stop()


async def _deliver_claude_turn(session: Session, events: claude_cli.TurnEvents) -> None:
    """Send the reply of a turn Claude started by itself, e.g. after background work."""
    answer = ""
    async for event in events:
        if event.type == "response.completed":
            answer = str(getattr(event.response, "output_text", ""))  # type: ignore
    if not answer.strip() or answer.strip() == "[noreply]":
        return
    user, server = session.chat_key.split("@", 1)
    await runtime.send_text(
        client,
        chat=build_jid(user, server),
        text=answer,
        workspace=Path(get_messages(session)["workspace"]),
    )


async def _process_notification_for_chat(
    chat_key: str, notification: notify_queue.Notification
) -> None:
    user, server = chat_key.split("@", 1)
    # comment: notify-queue items only store the string chat key. We rebuild the
    # JID object here because typing presence and the final reply both need it.
    chat_jid = build_jid(user, server)
    async with chats[chat_key].lock:
        session = get_session(chat_key=chat_key)
        turn: runtime.Turn = {
            "event": None,
            "chat": chat_jid,
            "message_ids": [notification["id"]],
            "prompt": notify_queue.format_notification_message(notification),
            "quoted_message_text": "",
            "attachments": [],
            "audio": None,
        }
        stored = await append_user_turn(
            session,
            question=turn["prompt"],
            attachments=turn["attachments"] or None,
            message_ids=turn["message_ids"],
        )
        if stored:
            await runtime.process_turn_locked(
                client,
                session,
                config=config,
                turn=turn,
            )


async def _wait_for_whatsapp_connection() -> bool:
    """Return once WhatsApp is connected, or False if shutdown starts first."""
    if whatsapp_connected.is_set():
        return True

    logger.info("Waiting for WhatsApp connection before processing notify queue")
    connected_task = asyncio.create_task(whatsapp_connected.wait())
    stopped_task = asyncio.create_task(notifications_stop.wait())
    try:
        done, pending = await asyncio.wait(
            {connected_task, stopped_task}, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        pending = [task for task in (connected_task, stopped_task) if not task.done()]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    return connected_task in done and whatsapp_connected.is_set()


async def _start_polling_notifications() -> None:
    recovered = notify_queue.recover_processing_notifications()
    if recovered:
        # comment: stale processing files mean a previous poller stopped mid-turn.
        logger.warning("Recovered %s stale notify-queue item(s)", recovered)
    while not notifications_stop.is_set():
        if not await _wait_for_whatsapp_connection():
            # A brief reconnect may clear before we wake. Only shutdown ends polling.
            continue
        for path, notification in notify_queue.claim_notifications(
            lambda item: (
                item["chat_key"] == "global"
                or item["chat_key"].endswith(("@lid", "@s.whatsapp.net", "@g.us"))
            )
        ):
            try:
                targets = [notification["chat_key"]]
                if notification["chat_key"] == "global":
                    targets = sorted(config.allowed_chats)
                for chat_key in targets:
                    await _process_notification_for_chat(chat_key, notification)
            except Exception:
                logger.exception(
                    "Notify-queue item %s failed; requeueing",
                    notification.get("id", path.name),
                )
                notify_queue.requeue_notification(path)
                continue
            notify_queue.ack_notification(path)
        try:
            await asyncio.wait_for(notifications_stop.wait(), timeout=1.0)
        except TimeoutError:
            continue


@client.event(ConnectedEv)
async def _on_connected(_: NewAClient, __: ConnectedEv) -> None:
    whatsapp_connected.set()
    logger.info("Faltoobot connected to WhatsApp")


@client.event(DisconnectedEv)
async def _on_disconnected(_: NewAClient, __: DisconnectedEv) -> None:
    whatsapp_connected.clear()
    logger.warning("Faltoobot disconnected from WhatsApp")


@client.event(ConnectFailureEv)
async def _on_connect_failure(_: NewAClient, __: ConnectFailureEv) -> None:
    whatsapp_connected.clear()
    logger.warning("Faltoobot WhatsApp connection failed")


@client.event(LoggedOutEv)
async def _on_logged_out(_: NewAClient, __: LoggedOutEv) -> None:
    whatsapp_connected.clear()
    logger.warning("Faltoobot logged out from WhatsApp")


@client.event(PairStatusEv)
async def _on_pair_status(_: NewAClient, event: PairStatusEv) -> None:
    logger.info("Pair status: %s", event.Status)


async def _handle_debounce_timer(
    current_client: NewAClient,
    *,
    chat_key: str,
    turn: runtime.Turn,
) -> None:
    async with chats[chat_key].lock:
        session = get_session(chat_key=chat_key)
        await runtime.process_turn_locked(
            current_client, session, config=config, turn=turn
        )


async def _handle_message(current_client: NewAClient, event: MessageEv) -> None:
    _refresh_bot_allowlists()
    source = event.Info.MessageSource
    chat_jid = Jid2String(source.Chat)
    chat_key = normalize_chat(chat_jid)
    chat = chats[chat_key]
    session = get_session(chat_key=chat_key)
    command_text = runtime.get_immediate_slash_command(event.Message)
    if (
        command_text
        and runtime.should_store_event(event, config=config)
        and await runtime.should_reply_now(current_client, event)
    ):
        await runtime.handle_slash_command(
            current_client,
            session=session,
            config=config,
            event=event,
            prompt=command_text,
            messages_json=get_messages(session),
            stop_response=partial(_stop_response, session),
        )
        return

    # comment: same-chat turn normalization and history updates must stay serialized
    # so album buffers and session writes never race within one chat.
    async with chat.lock:
        # comment: `turn` is the normalized user input for one model run, like the
        # combined question text plus any attachments gathered from the event(s).
        turn = await runtime.get_turn_locked(
            current_client,
            event,
            config=config,
            session=session,
            pending_albums=pending_albums,
        )
        if turn is None:
            return
        stored = bool(
            runtime.get_slash_command(turn["prompt"])
        ) or await append_user_turn(
            session,
            question=turn["prompt"],
            attachments=turn["attachments"] or None,
            message_ids=turn["message_ids"],
        )
    if not stored or not await runtime.should_reply_now(current_client, turn["event"]):
        return
    if chat.debounce_timer is not None:
        chat.debounce_timer.cancel()
    loop = asyncio.get_running_loop()

    def start_debounce_timer() -> None:
        chat.debounce_timer = None
        task = asyncio.create_task(
            _handle_debounce_timer(
                current_client,
                chat_key=chat_key,
                turn=turn,
            )
        )
        chat.response_task = task
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    chat.debounce_timer = loop.call_later(DEBOUNCE_SECONDS, start_debounce_timer)


@client.event(MessageEv)
async def _on_message(current_client: NewAClient, event: MessageEv) -> None:
    # comment: keep the Neonize event handler small and return quickly. `_handle_message`
    # does parsing, per-chat locking, typing, model call, and reply.
    task = asyncio.create_task(_handle_message(current_client, event))
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def main(this_config: Config | None = None) -> None:
    global \
        client, \
        config, \
        tasks, \
        chats, \
        pending_albums, \
        notifications_stop, \
        whatsapp_connected

    config = this_config or build_config()
    login.configure_logging(config.log_file)
    tasks = set()
    chats = defaultdict(ChatState)
    pending_albums = {}
    notifications_stop = asyncio.Event()
    whatsapp_connected = asyncio.Event()
    notify_task = asyncio.create_task(_start_polling_notifications())
    claude_cli.set_handler(_deliver_claude_turn)

    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, lambda: asyncio.create_task(on_exit()))

    logger.info("Using session DB: %s", config.session_db)
    logger.info("Using sessions dir: %s", config.sessions_dir)
    await client.connect()
    await client.idle()

    # comment: stop the background notify-queue poller and wait for its last loop to finish.
    notifications_stop.set()
    await notify_task

    if tasks:
        # comment: wait for already-started message handlers to settle during shutdown.
        await asyncio.gather(*tasks, return_exceptions=True)
