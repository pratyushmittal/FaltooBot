import asyncio
import logging
import signal
from collections import defaultdict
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

from faltoobot import notify_queue
from faltoobot.config import (
    Config,
    build_config,
    load_toml,
    merge_config,
    normalize_chat,
)
from faltoobot.sessions import append_user_turn, get_session

from . import login, runtime

logger = logging.getLogger("faltoobot")
DEBOUNCE_SECONDS = 3.0

__all__ = ["main"]

config: Config = build_config()
client = NewAClient(str(config.session_db))
tasks: set[asyncio.Task[Any]] = set()
# comment: serialize turns per WhatsApp chat so follow-up messages wait for the current
# turn to finish instead of racing and corrupting shared session history.
chat_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
debounce_timers: dict[str, asyncio.TimerHandle] = {}
pending_albums: dict[str, runtime.PendingAlbum] = {}
pending_notification_chats: set[str] = set()
unsent_replies: dict[str, tuple[str, Path]] = {}
notifications_stop = asyncio.Event()
whatsapp_connected = asyncio.Event()
_allowlists_config_marker: tuple[str, int] | None = None


def _clear_connected_if_disconnected(exc: BaseException) -> bool:
    if not runtime.is_disconnected_send_error(exc):
        return False
    # comment: wait for ConnectedEv instead of spinning against a closed socket.
    whatsapp_connected.clear()
    return True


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
    for handle in debounce_timers.values():
        handle.cancel()
    for task in list(tasks):
        task.cancel()
    await client.stop()


async def _append_notification(
    chat_key: str, notification: notify_queue.Notification
) -> bool:
    async with chat_locks[chat_key]:
        session = get_session(chat_key=chat_key)
        return await append_user_turn(
            session,
            question=notify_queue.format_notification_message(notification),
            message_ids=[notification["id"]],
        )


async def _deliver_chat_notifications(chat_key: str) -> None:
    user, server = chat_key.split("@", 1)
    # comment: notify-queue items only store the string chat key. We rebuild the
    # JID object here because typing presence and the final reply both need it.
    chat_jid = build_jid(user, server)
    async with chat_locks[chat_key]:
        if cached := unsent_replies.get(chat_key):
            reply_text, workspace = cached
            await runtime.send_text(
                client,
                chat=chat_jid,
                text=reply_text,
                event=None,
                workspace=workspace,
            )
            unsent_replies.pop(chat_key, None)

        if chat_key not in pending_notification_chats:
            return

        session = get_session(chat_key=chat_key)
        turn: runtime.Turn = {
            "event": None,
            "chat": chat_jid,
            "message_ids": [],
            "prompt": "",
            "quoted_message_text": "",
            "attachments": [],
            "audio": None,
        }
        try:
            await runtime.process_turn_locked(
                client,
                session,
                config=config,
                turn=turn,
                unsent_replies=unsent_replies,
            )
        except Exception:
            if chat_key in unsent_replies:
                # comment: LLM already replied and saved to history; only resend is left.
                pending_notification_chats.discard(chat_key)
            raise
        pending_notification_chats.discard(chat_key)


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


async def _claim_and_append_notifications() -> None:
    for path, notification in notify_queue.claim_notifications(
        lambda item: (
            item["chat_key"] == "global"
            or item["chat_key"].endswith(("@lid", "@s.whatsapp.net", "@g.us"))
        )
    ):
        try:
            targets = (
                sorted(config.allowed_chats)
                if notification["chat_key"] == "global"
                else [notification["chat_key"]]
            )
            for chat_key in targets:
                if await _append_notification(chat_key, notification):
                    pending_notification_chats.add(chat_key)
        except Exception:
            logger.exception(
                "Notify-queue item %s failed to append; requeueing",
                notification.get("id", path.name),
            )
            notify_queue.requeue_notification(path)
            continue
        notify_queue.ack_notification(path)


async def _start_polling_notifications() -> None:
    recovered = notify_queue.recover_processing_notifications()
    if recovered:
        # comment: stale processing files mean a previous poller stopped mid-turn.
        logger.warning("Recovered %s stale notify-queue item(s)", recovered)
    while not notifications_stop.is_set():
        if not await _wait_for_whatsapp_connection():
            break
        await _claim_and_append_notifications()

        for chat_key in sorted(pending_notification_chats | unsent_replies.keys()):
            try:
                await _deliver_chat_notifications(chat_key)
            except Exception as exc:
                logger.exception("Failed to deliver notifications for %s", chat_key)
                if _clear_connected_if_disconnected(exc):
                    break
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


def _clears_pending_notifications(turn: runtime.Turn) -> bool:
    """Return True if handling this turn consumes or resets pending notifications (unlike read-only slash commands)."""
    if turn["event"] is None or turn["attachments"]:
        return True
    command = runtime.get_slash_command(turn["prompt"])
    return not command or command == "/reset"


async def _handle_debounce_timer(
    current_client: NewAClient,
    *,
    chat_key: str,
    turn: runtime.Turn,
) -> None:
    async with chat_locks[chat_key]:
        session = get_session(chat_key=chat_key)
        try:
            await runtime.process_turn_locked(
                current_client,
                session,
                config=config,
                turn=turn,
                unsent_replies=unsent_replies,
            )
        except Exception as exc:
            if chat_key in unsent_replies:
                pending_notification_chats.discard(chat_key)
            if _clear_connected_if_disconnected(exc):
                logger.warning("WhatsApp send failed on disconnected socket: %s", exc)
                return
            raise
        if _clears_pending_notifications(turn):
            pending_notification_chats.discard(chat_key)


async def _handle_message(current_client: NewAClient, event: MessageEv) -> None:
    _refresh_bot_allowlists()
    source = event.Info.MessageSource
    chat_jid = Jid2String(source.Chat)
    chat_key = normalize_chat(chat_jid)

    # comment: same-chat turn normalization and history updates must stay serialized
    # so album buffers and session writes never race within one chat.
    async with chat_locks[chat_key]:
        session = get_session(chat_key=chat_key)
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
    current_timer = debounce_timers.pop(chat_key, None)
    if current_timer is not None:
        current_timer.cancel()
    loop = asyncio.get_running_loop()

    def start_debounce_timer() -> None:
        task = asyncio.create_task(
            _handle_debounce_timer(
                current_client,
                chat_key=chat_key,
                turn=turn,
            )
        )
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    debounce_timers[chat_key] = loop.call_later(DEBOUNCE_SECONDS, start_debounce_timer)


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
        chat_locks, \
        debounce_timers, \
        pending_albums, \
        pending_notification_chats, \
        unsent_replies, \
        notifications_stop, \
        whatsapp_connected

    config = this_config or build_config()
    login.configure_logging(config.log_file)
    tasks = set()
    chat_locks = defaultdict(asyncio.Lock)
    debounce_timers = {}
    pending_albums = {}
    pending_notification_chats = set()
    unsent_replies = {}
    notifications_stop = asyncio.Event()
    whatsapp_connected = asyncio.Event()
    notify_task = asyncio.create_task(_start_polling_notifications())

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
