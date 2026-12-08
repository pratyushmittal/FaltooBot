import os
from itertools import chain
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import orjson

from faltoobot.config import (
    Config,
    MODEL_OPTIONS,
    build_config,
    load_toml,
    merge_config,
    render_config,
)
from faltoobot.gpt_utils import IMAGE_PATH_KEY, get_compaction_start_index
from faltoobot.sessions import (
    MESSAGES_FILE,
    generated_image_developer_message,
    save_generated_image,
    write_atomic,
)


def _version_tuple(version: str | None) -> tuple[int, ...]:
    if not version:
        return ()
    return tuple(int(part) for part in version.split(".") if part.isdigit())


def _upgrading_across(
    previous_version: str | None,
    current_version: str | None,
    target_version: str,
) -> bool:
    previous = _version_tuple(previous_version)
    current = _version_tuple(current_version)
    target = _version_tuple(target_version)
    return bool(previous and current and previous < target <= current)


def update_default_openai_model(config: Config) -> bool:
    path = config.config_file
    if not path.exists():
        # comment: fresh installs will be created with the current default model.
        return False
    data = merge_config(load_toml(path))
    if data["openai"]["model"] not in ("gpt-5.4", "gpt-5.5"):
        # comment: only move users who were still on an earlier default.
        return False
    data["openai"]["model"] = MODEL_OPTIONS[0]
    path.write_text(render_config(data), encoding="utf-8")
    return True


def disable_default_openai_websocket(
    config: Config,
    *,
    previous_version: str | None,
    current_version: str | None,
) -> bool:
    if not _upgrading_across(previous_version, current_version, "7.0.0"):
        # comment: keep the default flip tied to this release only.
        return False
    path = config.config_file
    if not path.exists():
        # comment: fresh installs will be created with websocket disabled.
        return False
    data = merge_config(load_toml(path))
    if data["openai"]["websocket"] is not True:
        # comment: false configs are already using the safer SDK streaming path.
        return False
    data["openai"]["websocket"] = False
    path.write_text(render_config(data), encoding="utf-8")
    return True


def _generated_image_message_path(item: dict[str, Any]) -> str | None:
    match item:
        case {"role": "developer", "content": [*parts]}:
            for part in parts:
                if not isinstance(part, dict):
                    continue
                text = str(part.get("text") or "")
                if text.startswith(
                    "![Generated image](.generated-images/"
                ) and text.endswith(")"):
                    return text.removeprefix("![Generated image](").removesuffix(")")
    return None


def _migrated_generated_image_messages(
    messages: list[dict[str, Any]], workspace: Path
) -> tuple[list[dict[str, Any]], bool]:
    migrated: list[dict[str, Any]] = []
    for index, item in enumerate(messages):
        migrated.append(item)
        result = item.get("result")
        if item.get("type") != "image_generation_call" or not isinstance(result, str):
            continue
        # Re-running migration must not duplicate an adjacent image path message.
        if (
            index + 1 < len(messages)
            and _generated_image_message_path(messages[index + 1]) is not None
        ):
            continue
        path = save_generated_image(result, workspace)
        migrated.append(generated_image_developer_message(path))
    return migrated, len(migrated) != len(messages)


def add_generated_image_developer_messages(
    config: Config,
    *,
    previous_version: str | None,
    current_version: str | None,
) -> bool:
    if not _upgrading_across(previous_version, current_version, "7.5.0"):
        # Scan histories only during the release introducing image path messages.
        return False
    changed_any = False
    for messages_path in config.sessions_dir.glob(f"*/*/{MESSAGES_FILE}"):
        raw = messages_path.read_bytes()
        if b"image_generation_call" not in raw:
            # Histories without generated images need no JSON parsing.
            continue

        payload = cast(dict[str, Any], orjson.loads(raw))
        migrated, changed = _migrated_generated_image_messages(
            cast(list[dict[str, Any]], payload["messages"]),
            Path(cast(str, payload["workspace"])),
        )
        if not changed:
            continue

        payload["messages"] = migrated
        write_atomic(messages_path, payload)
        changed_any = True

    return changed_any


def drop_usage_attribution(config: Config) -> bool:
    marker = config.root / "migrations" / "drop-usage-attribution"
    if marker.exists():
        # This cleanup only needs to run once.
        return False

    changed_any = False
    # Only histories and compaction archives have the expected message structure.
    for path in chain(
        config.sessions_dir.glob(f"*/*/{MESSAGES_FILE}"),
        config.sessions_dir.glob("*/*/messages.archive.*.json"),
    ):
        stat = path.stat()
        raw = path.read_bytes()
        if b'"attribution"' not in raw:
            # Avoid decoding histories with no attribution data.
            continue
        payload = orjson.loads(raw)
        changed = False
        for message in payload["messages"]:
            usage = message.get("usage")
            if isinstance(usage, dict) and "attribution" in usage:
                del usage["attribution"]
                changed = True
        if not changed:
            # The keyword can appear outside usage metadata.
            continue
        write_atomic(path, payload)
        # Keep session ordering and displayed dates unchanged by this cleanup.
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        changed_any = True

    # Mark completion only after every file succeeds, so failures can be retried.
    write_atomic(marker, "")
    return changed_any


def _offload_generated_image_results_in_messages(
    messages: list[dict[str, Any]], workspace: Path
) -> tuple[list[dict[str, Any]], bool]:
    migrated: list[dict[str, Any]] = []
    changed = False
    skip_next = False
    for index, item in enumerate(messages):
        if skip_next:
            skip_next = False
            continue
        result = item.get("result")
        if item.get("type") != "image_generation_call" or not isinstance(result, str):
            migrated.append(item)
            continue
        next_path = (
            _generated_image_message_path(messages[index + 1])
            if index + 1 < len(messages)
            else None
        )
        has_existing_file = bool(next_path and (workspace / next_path).is_file())
        saved_path = (
            next_path
            if has_existing_file and next_path
            else save_generated_image(result, workspace)
        )
        updated = {key: value for key, value in item.items() if key != "result"}
        updated[IMAGE_PATH_KEY] = saved_path
        migrated.append(updated)
        if not has_existing_file:
            migrated.append(generated_image_developer_message(saved_path))
            skip_next = next_path is not None
        changed = True
    return migrated, changed


def compact_session_histories(config: Config) -> bool:
    """Archive pre-compaction prefixes and offload inline generated image results in one pass."""
    marker = config.root / "migrations" / "compact-session-histories"
    if marker.exists():
        # This cleanup only needs to run once.
        return False

    changed_any = False
    for path in config.sessions_dir.glob(f"*/*/{MESSAGES_FILE}"):
        stat = path.stat()
        try:
            raw = path.read_bytes()
            if b'"compaction"' not in raw and b"image_generation_call" not in raw:
                continue
            payload = cast(dict[str, Any], orjson.loads(raw))
            messages = payload.get("messages")
            if not isinstance(messages, list):
                continue

            changed = False
            cut = get_compaction_start_index(messages)
            if cut > 0:
                archive_payload = {**payload, "messages": messages[:cut]}
                write_atomic(
                    path.parent / f"messages.archive.{uuid4().hex}.json",
                    archive_payload,
                )
                messages = messages[cut:]
                changed = True

            workspace_raw = payload.get("workspace")
            if isinstance(workspace_raw, str):
                messages, offloaded = _offload_generated_image_results_in_messages(
                    messages, Path(workspace_raw)
                )
                changed = changed or offloaded

            if not changed:
                continue
            payload["messages"] = messages
            write_atomic(path, payload)
            changed_any = True
        finally:
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    write_atomic(marker, "")
    return changed_any


def main(
    config: Config | None = None,
    *,
    previous_version: str | None = None,
    current_version: str | None = None,
) -> list[str]:
    config = config or build_config()
    changes: list[str] = []
    # comment: keep update summaries quiet when idempotent migrations have no work.
    if update_default_openai_model(config):
        changes.append("migration:update-default-openai-model")
    if disable_default_openai_websocket(
        config, previous_version=previous_version, current_version=current_version
    ):
        changes.append("migration:disable-default-openai-websocket")
    if add_generated_image_developer_messages(
        config, previous_version=previous_version, current_version=current_version
    ):
        changes.append("migration:add-generated-image-developer-messages")
    if drop_usage_attribution(config):
        changes.append("migration:drop-usage-attribution")
    if compact_session_histories(config):
        changes.append("migration:compact-session-histories")
    return changes
