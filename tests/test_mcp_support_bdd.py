import asyncio
import base64
import hashlib
import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

import pytest
import uvicorn
from mcp.server import MCPServer
from pytest_bdd import given, scenarios, then, when
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Match, Mount, Route

from faltoobot import config as config_mod
from faltoobot import gpt_utils, mcp as mcp_mod, sessions
from faltoobot.cli import app as cli_app
from faltoobot.config import Config, MCPServerConfig, config_status_text, default_config

scenarios("features/mcp_support.feature")

PRIVATE_FILE_MODE = 0o600


def _build_mcp_server() -> MCPServer:
    srv = MCPServer("screener")

    @srv.tool()
    def get_quote(symbol: str) -> str:
        """Fetch stock quote."""
        return f"{symbol}: 4200"

    return srv


@contextmanager
def _run_asgi_server(app: Any) -> Iterator[str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(16)
    uv_config = uvicorn.Config(app, log_level="error")
    server = uvicorn.Server(uv_config)
    thread = threading.Thread(
        target=asyncio.run,
        args=(server.serve(sockets=[sock]),),
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


def _bearer_protected_app(required_token: str) -> Any:
    mcp_app = _build_mcp_server().streamable_http_app()

    async def guarded(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            if headers.get(b"authorization") != f"Bearer {required_token}".encode():
                response = JSONResponse({"error": "unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
        await mcp_app(scope, receive, send)

    return guarded


def _oauth_routes(base_url_holder: dict[str, str], token_value: str) -> list[Route]:
    codes: dict[str, dict[str, str]] = {}

    async def prm(_request: Request) -> Response:
        base = base_url_holder["url"]
        return JSONResponse(
            {
                "resource": f"{base}/mcp",
                "authorization_servers": [base],
            }
        )

    async def as_meta(_request: Request) -> Response:
        base = base_url_holder["url"]
        return JSONResponse(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
            }
        )

    async def register(request: Request) -> Response:
        body = await request.json()
        return JSONResponse(
            {
                "client_id": "dyn-client-1",
                "redirect_uris": body.get("redirect_uris", []),
                "grant_types": body.get("grant_types", ["authorization_code"]),
                "response_types": body.get("response_types", ["code"]),
                "token_endpoint_auth_method": "none",
            },
            status_code=201,
        )

    async def authorize(request: Request) -> Response:
        params = request.query_params
        code = "auth-code-123"
        codes[code] = {
            "challenge": params.get("code_challenge", ""),
            "redirect_uri": params.get("redirect_uri", ""),
        }
        redirect_to = f"{params['redirect_uri']}?{urlencode({'code': code, 'state': params.get('state', '')})}"
        return RedirectResponse(redirect_to, status_code=302)

    async def token(request: Request) -> Response:
        form = await request.form()
        code = str(form.get("code", ""))
        verifier = str(form.get("code_verifier", ""))
        entry = codes.pop(code, None)
        if not entry:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        if challenge != entry["challenge"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse(
            {
                "access_token": token_value,
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": "refresh-xyz",
            }
        )

    return [
        Route("/.well-known/oauth-protected-resource", prm),
        Route("/.well-known/oauth-protected-resource/mcp", prm),
        Route("/.well-known/oauth-authorization-server", as_meta),
        Route("/oauth/register", register, methods=["POST"]),
        Route("/oauth/authorize", authorize, methods=["GET"]),
        Route("/oauth/token", token, methods=["POST"]),
    ]


def _oauth_mcp_app(base_url_holder: dict[str, str], token_value: str) -> Any:
    mcp_app = _build_mcp_server().streamable_http_app()
    orig_routes = list(mcp_app.router.routes)

    async def mcp_endpoint(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            if headers.get(b"authorization") != f"Bearer {token_value}".encode():
                base = base_url_holder["url"]
                response = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={
                        "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
                    },
                )
                await response(scope, receive, send)
                return
        for route in orig_routes:
            match, child_scope = route.matches(scope)
            if match is Match.FULL:
                await route.handle({**scope, **child_scope}, receive, send)
                return

    mcp_app.router.routes[:] = [
        *_oauth_routes(base_url_holder, token_value),
        Mount("/", app=mcp_endpoint),
    ]
    return mcp_app


@pytest.fixture
def mcp_ctx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, Any]]:
    root = tmp_path / ".faltoobot"
    monkeypatch.setattr(config_mod, "app_root", lambda: root)
    monkeypatch.setattr(sessions, "app_root", lambda: root)
    ctx: dict[str, Any] = {"root": root, "servers": []}
    yield ctx
    for closer in reversed(ctx["servers"]):
        closer.__exit__(None, None, None)


@given("a running MCP v2 HTTP server requiring a bearer header")
def running_bearer_server(mcp_ctx: dict[str, Any]) -> None:
    cm = _run_asgi_server(_bearer_protected_app("secret-token-42"))
    base_url = cm.__enter__()
    mcp_ctx["servers"].append(cm)
    mcp_ctx["mcp_url"] = f"{base_url}/mcp"


@given("faltoobot is configured with that MCP server in config.toml")
def configure_bearer_server(mcp_ctx: dict[str, Any]) -> None:
    data = default_config()
    data["mcp"] = {
        "screener": {
            "url": mcp_ctx["mcp_url"],
            "headers": {"Authorization": "Bearer secret-token-42"},
        }
    }
    config_file = mcp_ctx["root"] / "config.toml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(config_mod.render_config(data), encoding="utf-8")
    mcp_ctx["config"] = config_mod.build_config()


@when("a session turn lists and invokes the MCP tool")
def run_session_with_mcp(
    mcp_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg: Config = mcp_ctx["config"]
    monkeypatch.setattr(sessions, "build_config", lambda: cfg)
    monkeypatch.setattr(sessions, "get_system_instructions", lambda *_: "sys")
    session = sessions.get_session(chat_key="123@lid")

    async def fake_streaming_reply(**kwargs: Any):
        tools = kwargs["tools"]
        tools_by_name = {gpt_utils._callable_name(t): t for t in tools}
        defs = [gpt_utils.get_tools_definition(t) for t in tools]
        mcp_ctx["tool_names"] = [d["name"] for d in defs]
        summary = await tools_by_name["mcp_list_tools"](
            server_name="screener", tool_names=""
        )
        schema = await tools_by_name["mcp_list_tools"](
            server_name="screener", tool_names="get_quote"
        )
        quote_out = await tools_by_name["mcp_call_tool"](
            server_name="screener",
            tool_name="get_quote",
            arguments_json='{"symbol": "TCS"}',
        )
        mcp_ctx["summary"] = json.loads(summary)
        mcp_ctx["schema"] = json.loads(schema)
        mcp_ctx["quote_out"] = quote_out
        yield SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(output=[], output_text=str(quote_out)),
        )

    monkeypatch.setattr(sessions, "_get_streaming_reply", fake_streaming_reply)
    mcp_ctx["answer"] = asyncio.run(sessions.get_answer(session))


@then("both MCP meta-tool calls succeed and return the server data")
def verify_mcp_calls(mcp_ctx: dict[str, Any]) -> None:
    assert "mcp_list_tools" in mcp_ctx["tool_names"]
    assert "mcp_call_tool" in mcp_ctx["tool_names"]
    assert mcp_ctx["summary"]["screener"] == [
        {"name": "get_quote", "description": "Fetch stock quote."}
    ]
    assert "input_schema" in mcp_ctx["schema"]["screener"][0]
    assert mcp_ctx["quote_out"] == "TCS: 4200"
    assert mcp_ctx["answer"] == "TCS: 4200"


@then("config status redacts the MCP header secret")
def verify_status_redaction(mcp_ctx: dict[str, Any]) -> None:
    status = config_status_text(mcp_ctx["config"])
    assert "secret-token-42" not in status
    assert 'mcp_screener_headers_Authorization="<set>"' in status


@given("a running OAuth 2.1 protected MCP v2 HTTP server")
def running_oauth_server(mcp_ctx: dict[str, Any]) -> None:
    holder: dict[str, str] = {"url": ""}
    cm = _run_asgi_server(_oauth_mcp_app(holder, "oauth-access-99"))
    base_url = cm.__enter__()
    holder["url"] = base_url
    mcp_ctx["servers"].append(cm)
    data = default_config()
    data["mcp"] = {"screener": {"url": f"{base_url}/mcp"}}
    config_file = mcp_ctx["root"] / "config.toml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(config_mod.render_config(data), encoding="utf-8")
    mcp_ctx["config"] = config_mod.build_config()


@when("the user runs mcp-login for that server")
def run_mcp_login(mcp_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_browser_open(url: str) -> bool:
        def visit() -> None:
            with urlopen(url, timeout=5) as resp:
                resp.read()

        threading.Thread(target=visit, daemon=True).start()
        return True

    monkeypatch.setattr(mcp_mod.webbrowser, "open", fake_browser_open)
    monkeypatch.setattr(cli_app.console, "input", lambda *_args, **_kwargs: "")
    mcp_ctx["logged_tools"] = cli_app.run_mcp_login_command(
        "screener", mcp_ctx["config"]
    )


@then("OAuth tokens are saved privately and oauth is enabled in config.toml")
def verify_oauth_saved(mcp_ctx: dict[str, Any]) -> None:
    assert "get_quote" in mcp_ctx["logged_tools"]
    auth_path = mcp_mod.mcp_auth_file(mcp_ctx["root"], "screener")
    assert auth_path.exists()
    assert (auth_path.stat().st_mode & 0o777) == PRIVATE_FILE_MODE
    assert mcp_mod.mcp_auth_file(
        mcp_ctx["root"], "work.google"
    ) != mcp_mod.mcp_auth_file(mcp_ctx["root"], "work_google")
    assert (
        mcp_mod.mcp_auth_file(mcp_ctx["root"], "Work").name.lower()
        != mcp_mod.mcp_auth_file(mcp_ctx["root"], "work").name.lower()
    )
    reloaded = config_mod.build_config()
    assert reloaded.mcp_servers["screener"].oauth is True
    mcp_ctx["config"] = reloaded


@then("subsequent background MCP tool calls succeed using the stored token")
def verify_background_oauth_call(mcp_ctx: dict[str, Any]) -> None:
    tools = {
        gpt_utils._callable_name(t): t for t in mcp_mod.get_mcp_tools(mcp_ctx["config"])
    }
    output = asyncio.run(
        gpt_utils._run_tool(
            tools["mcp_call_tool"],
            {
                "server_name": "screener",
                "tool_name": "get_quote",
                "arguments_json": '{"symbol": "INFY"}',
            },
        )
    )
    assert output == "INFY: 4200"


@given("an OAuth MCP server configured with no stored tokens")
def unauthenticated_oauth_server(mcp_ctx: dict[str, Any]) -> None:
    holder: dict[str, str] = {"url": ""}
    cm = _run_asgi_server(_oauth_mcp_app(holder, "oauth-access-99"))
    base_url = cm.__enter__()
    holder["url"] = base_url
    mcp_ctx["servers"].append(cm)
    cfg = config_mod.build_config()
    cfg.mcp_servers = {
        "screener": MCPServerConfig(name="screener", url=f"{base_url}/mcp", oauth=True)
    }
    mcp_ctx["config"] = cfg


@when("the model lists tools on that MCP server")
def list_unauthenticated_tools(mcp_ctx: dict[str, Any]) -> None:
    tools = {
        gpt_utils._callable_name(t): t for t in mcp_mod.get_mcp_tools(mcp_ctx["config"])
    }
    output = asyncio.run(
        gpt_utils._run_tool(
            tools["mcp_list_tools"],
            {"server_name": "screener", "tool_names": ""},
        )
    )
    mcp_ctx["list_output"] = str(output)


@then("the tool returns a login hint instead of raising an error")
def verify_graceful_login_hint(mcp_ctx: dict[str, Any]) -> None:
    parsed = json.loads(mcp_ctx["list_output"])
    assert "faltoobot mcp-login screener" in parsed["screener"]
