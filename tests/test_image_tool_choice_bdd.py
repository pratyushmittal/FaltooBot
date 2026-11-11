from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from faltoobot import gpt_utils, sessions
from faltoobot.config import Config

scenarios("features/image_tool_choice.feature")


@pytest.fixture
def ctx() -> dict[str, Any]:
    return {}


@given(parsers.parse("the user signs in with {login}"))
def sign_in(ctx: dict[str, Any], login: str) -> None:
    oauth = "auth.json" if login == "ChatGPT" else ""
    ctx["config"] = SimpleNamespace(openai_model="gpt-5", openai_oauth=oauth)


@when("the assistant gets its tools")
def get_tools(ctx: dict[str, Any], tmp_path: Path) -> None:
    config = cast(Config, ctx["config"])
    messages = cast(Any, {"workspace": str(tmp_path), "chat_key": "code@test"})
    tools = sessions._session_tools(messages, config)
    names = {gpt_utils._callable_name(tool) for tool in tools}
    names |= {tool["type"] for tool in gpt_utils._cloud_tools(config)}
    ctx["image_tools"] = names & {"generate_image", "image_generation"}


@then(parsers.parse("its image tool is {tool}"))
def image_tool_is(ctx: dict[str, Any], tool: str) -> None:
    assert ctx["image_tools"] == {tool}
