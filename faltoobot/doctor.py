import json
import os
from pathlib import Path
from typing import cast

from faltoobot.config import Config
from faltoobot.gpt_utils import MessageHistory, trim_compacted_prefix
from faltoobot.sessions import (
    LAST_USED_FILE,
    MESSAGES_FILE,
    ensure_function_call_outputs,
)


def _last_used_available(chat_root: Path) -> bool:
    path = chat_root / LAST_USED_FILE
    if not path.exists():
        return False
    try:
        session_id = path.read_text(encoding="utf-8").strip()
    except OSError:
        # comment: unreadable marker should be rebuilt from current session mtimes.
        return False
    if not session_id or session_id in {".", ".."} or "/" in session_id:
        # comment: corrupt marker should not be trusted.
        return False
    return (chat_root / session_id / MESSAGES_FILE).exists()


def _latest_session_id(chat_root: Path) -> str | None:
    message_paths = list(chat_root.glob(f"*/{MESSAGES_FILE}"))
    if not message_paths:
        return None
    message_paths.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return message_paths[0].parent.name


def heal_last_used_files(config: Config) -> bool:
    sessions_dir = config.sessions_dir
    if not sessions_dir.exists():
        # comment: fresh installs do not have session roots to heal.
        return False

    changed = False
    for chat_root in sessions_dir.iterdir():
        if not chat_root.is_dir() or _last_used_available(chat_root):
            continue
        session_id = _latest_session_id(chat_root)
        if session_id is None:
            # comment: chats without any messages.json have no usable session.
            continue
        (chat_root / LAST_USED_FILE).write_text(f"{session_id}\n", encoding="utf-8")
        changed = True
    return changed


def _write_history_preserving_mtime(path: Path, data: object) -> None:
    stat = path.stat()
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def _heal_session_histories(
    config: Config,
    *,
    prune_compacted: bool,
    repair_function_outputs: bool,
) -> tuple[bool, bool]:
    sessions_dir = config.sessions_dir
    if not sessions_dir.exists():
        # comment: fresh installs do not have histories to heal.
        return False, False

    pruned = False
    repaired = False
    for path in sessions_dir.rglob("messages.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # comment: leave unreadable/corrupt history files untouched during doctor runs.
            continue
        messages = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(messages, list):
            # comment: skip old/corrupt session files that are not normal histories.
            continue

        history = cast(MessageHistory, messages)
        path_pruned = False
        path_repaired = False
        if prune_compacted:
            trimmed = trim_compacted_prefix(history)
            if len(trimmed) < len(history):
                data["messages"] = trimmed
                history = trimmed
                path_pruned = True
        if repair_function_outputs:
            path_repaired = ensure_function_call_outputs(history)
        if not path_pruned and not path_repaired:
            continue

        _write_history_preserving_mtime(path, data)
        pruned |= path_pruned
        repaired |= path_repaired
    return pruned, repaired


def prune_compacted_history_prefixes(config: Config) -> bool:
    pruned, _ = _heal_session_histories(
        config, prune_compacted=True, repair_function_outputs=False
    )
    return pruned


def heal_function_call_outputs(config: Config) -> bool:
    _, repaired = _heal_session_histories(
        config, prune_compacted=False, repair_function_outputs=True
    )
    return repaired


def main(config: Config) -> list[str]:
    changes: list[str] = []
    if heal_last_used_files(config):
        changes.append("doctor:heal-last-used")
    pruned, repaired = _heal_session_histories(
        config, prune_compacted=True, repair_function_outputs=True
    )
    if pruned:
        changes.append("doctor:prune-compacted-history-prefixes")
    if repaired:
        changes.append("doctor:heal-function-call-outputs")
    return changes
