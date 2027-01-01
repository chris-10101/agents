"""The tools Claude may call itself."""

import pytest
from pydantic import BaseModel, ValidationError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from core import agents
from core.llm import LLM
from tests.helpers import AGENT
from tools.for_claude import Notebook


class Answer(BaseModel):
    ok: bool


@pytest.mark.parametrize("listed, given", [
    ([], (set(), 0)), (["read_page"], ({"read_page"}, 0)), (["web_search"], (set(), 1)), (["read_page", "web_search"], ({"read_page"}, 1))])
def test_claude_only_gets_the_tools_on_the_agents_list(db, listed, given):
    seen = []

    def reply(messages, info):
        seen.append(({tool.name for tool in info.function_tools}, len(info.model_request_parameters.native_tools)))
        return ModelResponse(parts=[TextPart('{"ok": true}')])
    model = FunctionModel(reply, profile={"supports_json_schema_output": True})
    llm = LLM(db, model).for_agent(AGENT.model_copy(update={"tools": listed}))
    assert llm.investigate("x", Answer, "Look", "Go", Notebook().tools()).ok
    assert seen == [given]


def test_an_unknown_tool_is_refused():
    with pytest.raises(ValidationError):
        agents.Agent(**{**AGENT.model_dump(), "tools": ["send_email"]})
