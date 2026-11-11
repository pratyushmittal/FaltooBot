import json
import os
import subprocess
from collections.abc import Awaitable
from collections.abc import Callable
from functools import cache
from pathlib import Path

from openai.types import ImagesResponse
from openai.types.responses import (
    ResponseInputFile,
    ResponseInputImage,
    ResponseInputText,
)

from faltoobot import images
from faltoobot.config import build_config
from faltoobot.gpt_utils import IMAGE_MODEL, get_openai_client
from faltoobot.openai_auth import inlines_uploads

MAX_SHELL_OUTPUT = 12_000
ToolOutput = str | list[ResponseInputText | ResponseInputImage | ResponseInputFile]


def _clipped_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        value = value.decode(errors="replace")
    value = value or ""
    if len(value) <= MAX_SHELL_OUTPUT:
        return value
    # comment: keep the end too; test summaries and tracebacks are printed last.
    # Sessions showed models acting on silently cut output, so say what was cut.
    half = MAX_SHELL_OUTPUT // 2
    cut = len(value) - 2 * half
    return (
        f"{value[:half]}\n[... {cut:,} characters cut from the middle; "
        f"re-run with a narrower command ...]\n{value[-half:]}"
    )


def _append_path(path: str, value: str) -> str:
    parts = [part for part in value.split(os.pathsep) if part]
    if path not in parts:
        parts.append(path)
    return os.pathsep.join(parts)


def _uv_tool_bin_dir() -> str:
    try:
        result = subprocess.run(
            ["uv", "tool", "dir", "--bin"],
            capture_output=True,
            check=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return ""
    return result.stdout.strip()


def _tool_path_dirs() -> list[str]:
    paths = [str(Path.home() / ".local" / "bin")]
    uv_bin = _uv_tool_bin_dir()
    if uv_bin:
        # comment: uv may use a custom tool-bin directory outside ~/.local/bin.
        paths.append(uv_bin)
    return paths


def _tool_env_overrides() -> dict[str, str]:
    env: dict[str, str] = {}
    config = build_config()
    if config.openai_api_key:
        # comment: tool examples use SDKs that read API keys from the environment.
        env["OPENAI_API_KEY"] = config.openai_api_key
    if config.openrouter_api_key:
        # comment: OpenRouter snippets need the configured key in their environment too.
        env["OPENROUTER_API_KEY"] = config.openrouter_api_key
    if config.gemini_api_key:
        # comment: Gemini snippets expect the key in the process environment.
        env["GEMINI_API_KEY"] = config.gemini_api_key
    return env


def _tool_env() -> dict[str, str]:
    env = dict(os.environ)
    path = env.get("PATH", "")
    # comment: services may start with a minimal PATH, but agents need uv tools.
    for bin_dir in _tool_path_dirs():
        path = _append_path(bin_dir, path)
    env["PATH"] = path
    # comment: buffered Python output is lost when a timeout kills the script.
    env["PYTHONUNBUFFERED"] = "1"
    env.update(_tool_env_overrides())
    return env


def run_shell_call_in_workspace(
    workspace: str,
    command: str,
    timeout_ms: int,
) -> str:
    try:
        process = subprocess.run(
            ["/bin/bash", "-lc", command],
            capture_output=True,
            # comment: headless faltoochat has a piped stdin; `rg pattern` would search it
            # instead of the workspace and hang until the timeout.
            stdin=subprocess.DEVNULL,
            text=False,
            timeout=timeout_ms / 1000,
            cwd=workspace,
            env=_tool_env(),
        )
    except subprocess.TimeoutExpired as exc:
        result = {
            "stdout": _clipped_text(exc.stdout),
            "stderr": _clipped_text(exc.stderr),
            "exit_code": None,
            "timed_out": True,
        }
    except Exception as exc:  # comment: tool failures should be returned to the model, not crash the chat.
        result = {
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "exit_code": None,
            "timed_out": False,
        }
    else:
        result = {
            "stdout": _clipped_text(process.stdout),
            "stderr": _clipped_text(process.stderr),
            "exit_code": process.returncode,
            "timed_out": False,
        }
    return json.dumps(result)


@cache
def _python_hint() -> str:
    # comment: models habitually run `python`; on machines with only `python3`,
    # 73% of WhatsApp sub-agent sessions hit `python: command not found`.
    try:
        found = subprocess.run(
            ["/bin/bash", "-lc", "command -v python"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
            env=_tool_env(),
        )
    except subprocess.TimeoutExpired:
        # comment: a slow login profile should not block the tool; skip the hint.
        return ""
    if found.returncode == 0:
        return ""
    return (
        "There is no `python` command here. Use `uv run python`; add "
        "`--with <package>` for packages like `requests`.\n\n    "
    )


def get_run_shell_call_tool(workspace: Path) -> Callable[[str, str, int], str]:
    workspace = workspace.expanduser().resolve()

    def run_shell_call(command: str, command_summary: str, timeout_ms: int) -> str:
        return run_shell_call_in_workspace(str(workspace), command, timeout_ms)

    run_shell_call.__doc__ = f"""Returns the output of a shell command. Use it to inspect files and run CLI tasks.

    Commands are run from `{workspace}` directory.

    {_python_hint()}Output over {MAX_SHELL_OUTPUT:,} characters per stream is cut in the middle. Keep output small: filter or limit long output, and read large files in chunks.

    Args:
        - command: Bash command to run.
        - command_summary: A short one-line summary of what the command is doing. Keep it brief.
        - timeout_ms: Kill the command after this timeout in milliseconds.
    """
    return run_shell_call


async def load_image_in_workspace(workspace: str, image_path: str) -> ToolOutput:
    path = Path(image_path)
    workspace_path = Path(workspace).resolve()
    if not path.is_absolute():
        path = workspace_path / path
    resolved = path.resolve()
    config = build_config()

    if inlines_uploads(config):
        return [images.inline_image_item(workspace_path, resolved)]

    client = get_openai_client(config)
    try:
        return [await images.upload_attachment(client, workspace_path, resolved)]
    finally:
        await client.close()


def get_load_image_tool(workspace: Path) -> Callable[[str], Awaitable[ToolOutput]]:
    workspace = workspace.expanduser().resolve()

    async def load_image(image_path: str) -> ToolOutput:
        return await load_image_in_workspace(str(workspace), image_path)

    load_image.__doc__ = """Load image files in supported image formats: jpeg, png, gif, or webp. Useful for seeing screenshots and creatives.

    Args:
        - image_path: relative or absolute path of the image
    """
    return load_image


def get_generate_image_tool(workspace: Path) -> Callable[[str, str], Awaitable[str]]:
    workspace = workspace.expanduser().resolve()

    async def generate_image(prompt: str, referenced_image_paths: str) -> str:
        paths = [
            line.strip() for line in referenced_image_paths.splitlines() if line.strip()
        ]
        # comment: "auto" quality gave medium here, while the hosted tool picks high.
        body: dict[str, object] = {
            "model": IMAGE_MODEL,
            "prompt": prompt,
            "quality": "high",
        }
        if paths:
            body["images"] = [
                {"image_url": images.inline_image_item(workspace, path).image_url}
                for path in paths
            ]

        client = get_openai_client(build_config())
        try:
            # comment: the SDK's images.edit sends multipart; Codex's endpoint takes JSON.
            response = await client.post(
                "images/edits" if paths else "images/generations",
                body=body,
                cast_to=ImagesResponse,
            )
        finally:
            await client.close()

        if not response.data or not response.data[0].b64_json:
            # comment: an empty result should go back to the model instead of failing silently.
            return "error: the image service returned no image"
        path = images.save_generated_image(response.data[0].b64_json, workspace)
        return images.generated_image_markdown(path)

    # Adapted from Codex's `image_gen.imagegen` description (codex-rs/ext/image-generation).
    generate_image.__doc__ = """The `generate_image` tool enables image generation from descriptions and editing of existing images based on specific instructions. Use it when:

    - The user requests an image based on a scene description, such as a diagram, portrait, comic, meme, or any other visual.
    - The user wants to modify an attached or previously generated image with specific changes, including adding or removing elements, altering colors, improving quality/resolution, or transforming the style (e.g., cartoon, oil painting).

    Guidelines:
    - Leave `referenced_image_paths` empty when generating a brand new image.
    - For edits, put the local file path of every target image in `referenced_image_paths`.
    - If you have not seen a local image yet, use `load_image` to inspect it before editing.
    - If a target image has no local file path, ask the user to attach it again.
    - Directly generate the image without reconfirmation or clarification unless required images must be attached again.
    - Always use this tool for image editing unless the user explicitly requests otherwise. Do not use Python for image editing unless specifically instructed.
    - The image is shown to the user automatically; do not repeat its markdown in your reply.

    Args:
        - prompt: description of the image to create or the edit to make
        - referenced_image_paths: newline-separated local paths of images to edit; empty string for a new image
    """
    return generate_image
