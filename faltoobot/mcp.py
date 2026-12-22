"""Stateless remote HTTP MCP v2 client, lazy meta-tools, and OAuth 2.1 login."""

import asyncio
import hashlib
import json
import os
import re
import webbrowser
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from threading import Event, Thread
from typing import Any, cast
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from mcp import Client, types
from mcp.client.auth import (
    AuthorizationCodeResult,
    OAuthClientProvider,
    OAuthFlowError,
    TokenStorage,
)
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from openai.types.responses import ResponseInputImage, ResponseInputText
from pydantic import AnyUrl
from rich.console import Console

from faltoobot.config import Config, MCPServerConfig
from faltoobot.gpt_utils import Tool, ToolOutput

MCP_AUTH_DIR = "mcp-auth"
MCP_LIST_TIMEOUT_SECONDS = 30.0
MCP_CALL_TIMEOUT_SECONDS = 60.0
MCP_LOGIN_TIMEOUT_SECONDS = 300.0
MAX_MCP_OUTPUT = 12_000
CALLBACK_PATH = "/callback"


def _flatten_exceptions(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        leaves: list[BaseException] = []
        for sub in exc.exceptions:
            leaves.extend(_flatten_exceptions(sub))
        return leaves
    return [exc]


def format_mcp_error(exc: BaseException) -> str:
    """Format an MCP error cleanly, unwrapping any TaskGroup `ExceptionGroup` wrapper."""
    parts: list[str] = []
    for leaf in _flatten_exceptions(exc):
        msg = str(leaf).strip()
        label = f"{type(leaf).__name__}: {msg}" if msg else type(leaf).__name__
        if label not in parts:
            parts.append(label)
    return "; ".join(parts) or f"{type(exc).__name__}: {exc}"


def _format_server_error(server_name: str, exc: BaseException) -> str:
    if any(isinstance(leaf, OAuthFlowError) for leaf in _flatten_exceptions(exc)):
        return f"MCP server '{server_name}' requires login. Run: faltoobot mcp-login {server_name}"
    return format_mcp_error(exc)


def _client_info() -> types.Implementation:
    try:
        pkg_version = package_version("faltoobot")
    except PackageNotFoundError:
        pkg_version = "0.0.0"
    return types.Implementation(name="faltoobot", version=pkg_version)


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", value).strip("_")
    return cleaned or "mcp"


def mcp_auth_file(root: Path, server_name: str) -> Path:
    digest = hashlib.sha256(server_name.encode("utf-8")).hexdigest()[:12]
    return root / MCP_AUTH_DIR / f"{_safe_name(server_name)}-{digest}.json"


def _write_secret_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    temp.replace(path)


class _FileTokenStorage(TokenStorage):
    """Persist MCP OAuth tokens and client registration info per server (`0o600`)."""

    def __init__(self, path: Path, *, fresh_login: bool = False) -> None:
        self._path = path
        # Kept separate because OAuth registration calls `set_client_info` before `get_tokens`.
        self._ignore_tokens = fresh_login
        self._ignore_client_info = fresh_login

    def _read(self) -> dict[str, Any]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _update(self, key: str, value: dict[str, Any]) -> None:
        data = self._read()
        data[key] = value
        _write_secret_json(self._path, data)

    async def get_tokens(self) -> OAuthToken | None:
        if self._ignore_tokens:
            return None
        raw = self._read().get("tokens")
        return OAuthToken.model_validate(raw) if isinstance(raw, dict) else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._ignore_tokens = False
        self._update("tokens", tokens.model_dump(mode="json", exclude_none=True))

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        if self._ignore_client_info:
            return None
        raw = self._read().get("client_info")
        if not isinstance(raw, dict):
            return None
        return OAuthClientInformationFull.model_validate(raw)

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._ignore_client_info = False
        self._update(
            "client_info", client_info.model_dump(mode="json", exclude_none=True)
        )


def _oauth_provider(
    server: MCPServerConfig,
    root: Path,
    *,
    redirect_uri: str = "http://127.0.0.1/callback",
    redirect_handler: Callable[[str], Awaitable[None]] | None = None,
    callback_handler: Callable[[], Awaitable[AuthorizationCodeResult]] | None = None,
) -> OAuthClientProvider:
    metadata = OAuthClientMetadata(
        client_name="Faltoobot",
        redirect_uris=[AnyUrl(redirect_uri)],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )
    return OAuthClientProvider(
        server_url=server.url,
        client_metadata=metadata,
        storage=_FileTokenStorage(
            mcp_auth_file(root, server.name),
            fresh_login=redirect_handler is not None,
        ),
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )


def _clipped_text(value: str) -> str:
    if len(value) <= MAX_MCP_OUTPUT:
        return value
    half = MAX_MCP_OUTPUT // 2
    cut = len(value) - 2 * half
    return f"{value[:half]}\n[... {cut:,} characters cut ...]\n{value[-half:]}"


def _short_description(text: str, limit: int = 120) -> str:
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if len(first_line) <= limit:
        return first_line
    return first_line[: limit - 1].rstrip() + "…"


def _convert_call_result(result: types.CallToolResult) -> ToolOutput:
    parts: list[ResponseInputText | ResponseInputImage] = []
    for block in result.content:
        if isinstance(block, types.TextContent):
            parts.append(ResponseInputText(type="input_text", text=block.text))
        elif isinstance(block, types.ImageContent):
            parts.append(
                ResponseInputImage(
                    type="input_image",
                    detail="auto",
                    image_url=f"data:{block.mime_type};base64,{block.data}",
                )
            )
        elif isinstance(block, types.EmbeddedResource):
            res = block.resource
            text = (
                res.text
                if isinstance(res, types.TextResourceContents)
                else f"[Binary resource {res.uri}]"
            )
            parts.append(ResponseInputText(type="input_text", text=text))
        elif isinstance(block, types.ResourceLink):
            parts.append(
                ResponseInputText(type="input_text", text=f"{block.name} ({block.uri})")
            )
        else:
            parts.append(ResponseInputText(type="input_text", text=str(block)))

    if not parts and result.structured_content is not None:
        text = _clipped_text(json.dumps(result.structured_content, ensure_ascii=False))
        return f"Error: {text}" if result.is_error else text
    if any(isinstance(part, ResponseInputImage) for part in parts):
        if result.is_error:
            parts.insert(0, ResponseInputText(type="input_text", text="Error:"))
        return cast(ToolOutput, parts)
    text = _clipped_text(
        "\n".join(part.text for part in parts if isinstance(part, ResponseInputText))
    )
    if result.is_error:
        return f"Error: {text or 'tool returned an error'}"
    return text or "(no output)"


@asynccontextmanager
async def _open_client(
    server: MCPServerConfig,
    root: Path,
    *,
    oauth_provider: OAuthClientProvider | None = None,
    read_timeout_seconds: float = MCP_CALL_TIMEOUT_SECONDS,
) -> AsyncIterator[Client]:
    if not server.url:
        raise ValueError(f"MCP server '{server.name}' has no URL configured.")
    auth = oauth_provider or (_oauth_provider(server, root) if server.oauth else None)
    async with create_mcp_http_client(
        headers=server.headers or None, auth=auth
    ) as http_client:
        target = streamable_http_client(server.url, http_client=http_client)
        async with Client(
            target,
            mode="auto",
            client_info=_client_info(),
            read_timeout_seconds=read_timeout_seconds,
        ) as client:
            yield client


async def list_mcp_tools(server: MCPServerConfig, root: Path) -> list[types.Tool]:
    """Fetch the tool definitions currently exposed by a remote MCP server."""
    async with _open_client(
        server, root, read_timeout_seconds=MCP_LIST_TIMEOUT_SECONDS
    ) as client:
        listed = await asyncio.wait_for(
            client.list_tools(), timeout=MCP_LIST_TIMEOUT_SECONDS
        )
        return list(listed.tools)


async def call_mcp_tool(
    server: MCPServerConfig,
    root: Path,
    tool_name: str,
    arguments: dict[str, Any],
) -> ToolOutput:
    """Invoke a single tool on a remote MCP server and return its result."""
    async with _open_client(server, root) as client:
        result = await asyncio.wait_for(
            client.call_tool(tool_name, arguments or None),
            timeout=MCP_CALL_TIMEOUT_SECONDS,
        )
        return _convert_call_result(result)


def _format_tool_list(listed: list[types.Tool], requested: set[str]) -> Any:
    if not requested:
        return [
            {
                "name": tool.name,
                "description": _short_description(tool.description or tool.title or ""),
            }
            for tool in listed
        ]
    matched = [tool for tool in listed if tool.name in requested]
    if matched:
        return [
            {
                "name": tool.name,
                "description": tool.description or tool.title or "",
                "input_schema": tool.input_schema,
            }
            for tool in matched
        ]
    names = ", ".join(tool.name for tool in listed) or "none"
    return f"No matching tools for {', '.join(sorted(requested))}. Available: {names}"


def _parse_json_object(raw: str) -> dict[str, Any] | str:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return f"Error: invalid JSON in arguments_json: {exc}"
    if not isinstance(parsed, dict):
        return "Error: arguments_json must decode to a JSON object."
    return parsed


def get_mcp_tools(config: Config) -> list[Tool]:
    """Build lazy `mcp_list_tools` and `mcp_call_tool` meta-tools for enabled MCP servers."""
    servers = {
        name: srv
        for name, srv in getattr(config, "mcp_servers", {}).items()
        if srv.enabled and srv.url
    }
    if not servers:
        return []

    available = ", ".join(sorted(servers))

    async def mcp_list_tools(server_name: str, tool_names: str) -> ToolOutput:
        target_names = (
            list(servers)
            if server_name == "all" or not server_name.strip()
            else [server_name]
        )
        requested = {name.strip() for name in tool_names.split(",") if name.strip()}
        result: dict[str, Any] = {}
        for name in target_names:
            srv = servers.get(name)
            if srv is None:
                return f"Unknown MCP server '{name}'. Configured: {available}"
            try:
                listed = await list_mcp_tools(srv, config.root)
                result[name] = _format_tool_list(listed, requested)
            except Exception as exc:
                result[name] = f"Error: {_format_server_error(name, exc)}"
        return _clipped_text(json.dumps(result, ensure_ascii=False, indent=2))

    mcp_list_tools.__doc__ = f"""List tools on a configured MCP server (configured: {available}).
Pass empty `tool_names` for a compact name + summary list, or comma-separated tool names to fetch full JSON input schemas before calling `mcp_call_tool`.

Args:
    - server_name: MCP server name, or 'all' to list all configured servers.
    - tool_names: Comma-separated tool names to inspect full input schemas for, or empty string for a compact summary list.
"""

    async def mcp_call_tool(
        server_name: str, tool_name: str, arguments_json: str
    ) -> ToolOutput:
        srv = servers.get(server_name)
        if srv is None:
            return f"Unknown MCP server '{server_name}'. Configured: {available}"
        args = _parse_json_object(arguments_json)
        if isinstance(args, str):
            return args
        try:
            return await call_mcp_tool(srv, config.root, tool_name, args)
        except Exception as exc:
            return (
                f"Error calling MCP tool {server_name}.{tool_name}: "
                f"{_format_server_error(server_name, exc)}"
            )

    mcp_call_tool.__doc__ = f"""Invoke a tool on a configured MCP server (configured: {available}).

Args:
    - server_name: Configured MCP server name.
    - tool_name: Exact tool name on that MCP server.
    - arguments_json: JSON object string of arguments matching the tool's input_schema (use '{{}}' if none).
"""

    return [mcp_list_tools, mcp_call_tool]


@dataclass(slots=True)
class _CallbackState:
    code: str = ""
    state: str | None = None
    iss: str | None = None
    error: str = ""
    done: Event = field(default_factory=Event)


def _apply_callback_query(state: _CallbackState, text: str) -> None:
    if state.done.is_set():
        return
    parsed = urlparse(text)
    query = parsed.query if parsed.scheme or parsed.netloc else text.lstrip("?")
    params = parse_qs(query)
    error = next(iter(params.get("error", [])), "")
    if error:
        state.error = next(iter(params.get("error_description", [])), "") or error
    else:
        code = next(iter(params.get("code", [])), "")
        if not code:
            state.error = "Missing authorization code."
        else:
            state.code = code
            state.state = next(iter(params.get("state", [])), None)
            state.iss = next(iter(params.get("iss", [])), None)
    state.done.set()


def _start_callback_server(
    callback_state: _CallbackState,
) -> tuple[HTTPServer, Thread, str]:
    def _page(title: str, body: str) -> bytes:
        return (
            f"<html><body style='font-family:-apple-system,sans-serif;padding:40px;text-align:center'>"
            f"<h2>{title}</h2><p>{body}</p></body></html>"
        ).encode()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != CALLBACK_PATH:
                self._reply(404, _page("MCP Login Failed", "Invalid callback path."))
                return
            _apply_callback_query(callback_state, parsed.query)
            status, title = (
                (400, "MCP Login Failed")
                if callback_state.error
                else (200, "MCP Login Complete")
            )
            self._reply(
                status,
                _page(title, "You can close this window and return to Faltoobot."),
            )

        def _reply(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), CallbackHandler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}{CALLBACK_PATH}"


async def login_mcp_server(
    server: MCPServerConfig,
    *,
    root: Path,
    console: Console | None = None,
) -> list[str]:
    """Run OAuth 2.1 browser login for a remote MCP server and return its tool names."""
    if not server.url:
        raise ValueError(f"MCP server '{server.name}' has no URL configured.")
    console = console or Console()
    callback_state = _CallbackState()
    http_server, thread, redirect_uri = _start_callback_server(callback_state)

    async def redirect_handler(authorization_url: str) -> None:
        console.print()
        console.rule(f"[bold cyan]MCP OAuth login ({server.name})[/]", style="dim")
        console.print(
            "Open this URL in your browser. If Faltoobot is running on a remote server, open it on your local machine:"
        )
        console.print(f"[cyan]{authorization_url}[/]")
        try:
            webbrowser.open(authorization_url)
        except webbrowser.Error:
            pass

    async def callback_handler() -> AuthorizationCodeResult:
        console.print()
        console.print(
            "After approving access, press Enter (local browser) or paste the final browser URL (remote server)."
        )
        pasted = await asyncio.to_thread(
            console.input,
            "Paste final browser URL for remote login, or press Enter after approving in browser: ",
        )
        if pasted.strip():
            _apply_callback_query(callback_state, pasted.strip())
        completed = await asyncio.to_thread(
            callback_state.done.wait, MCP_LOGIN_TIMEOUT_SECONDS
        )
        if not completed:
            raise OAuthFlowError("MCP login timed out.")
        if callback_state.error:
            raise OAuthFlowError(callback_state.error)
        return AuthorizationCodeResult(
            code=callback_state.code,
            state=callback_state.state,
            iss=callback_state.iss,
        )

    provider = _oauth_provider(
        server,
        root,
        redirect_uri=redirect_uri,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )
    try:
        async with _open_client(
            server,
            root,
            oauth_provider=provider,
            read_timeout_seconds=MCP_LOGIN_TIMEOUT_SECONDS,
        ) as client:
            listed = await asyncio.wait_for(
                client.list_tools(), timeout=MCP_LIST_TIMEOUT_SECONDS
            )
            tool_names = [tool.name for tool in listed.tools]
            console.print()
            console.print(
                f"[green]✓ Connected to[/] [cyan]{server.name}[/] "
                f"(protocol {client.protocol_version}, {len(tool_names)} tool(s))"
            )
            for name in tool_names:
                console.print(f"  • {name}")
            return tool_names
    finally:
        http_server.shutdown()
        http_server.server_close()
        thread.join(timeout=1)
