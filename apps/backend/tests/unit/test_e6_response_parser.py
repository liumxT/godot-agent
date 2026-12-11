"""Agent 响应解析单测：宽松提取 JSON，严格校验 Action。"""

from __future__ import annotations

import json

import pytest

from core.errors import AgentActionInvalid
from modules.agent_runtime.response_parser import AgentResponseParser
from modules.model_gateway.schemas import ModelResponse, ToolCall


def _response(content: str | None = None, tool_calls: tuple[ToolCall, ...] = ()) -> ModelResponse:
    return ModelResponse(
        request_id="mreq_test",
        provider_id="mpr_test",
        model_id="mdl_test",
        status="SUCCEEDED",
        content=content,
        tool_calls=tool_calls,
        finish_reason="STOP",
    )


def test_parse_plain_json_object() -> None:
    action = AgentResponseParser().parse(
        _response(
            json.dumps({"action": "EXECUTE_TOOL", "tool": "file.read", "input": {"path": "a.gd"}})
        )
    )
    assert action.action_type == "EXECUTE_TOOL"
    assert action.payload["tool"] == "file.read"
    assert action.payload["input"] == {"path": "a.gd"}


def test_parse_fenced_json_block() -> None:
    content = '```json\n{"action": "COMPLETE_EXECUTION", "summary": "done"}\n```'
    action = AgentResponseParser().parse(_response(content))
    assert action.action_type == "COMPLETE_EXECUTION"
    assert action.payload["summary"] == "done"


def test_parse_json_with_surrounding_text() -> None:
    content = '好的，我将读取文件：{"action": "EXECUTE_TOOL", "tool": "file.read", "input": {"path": "a.gd"}} 请确认。'
    action = AgentResponseParser().parse(_response(content))
    assert action.action_type == "EXECUTE_TOOL"
    assert action.payload["tool"] == "file.read"


def test_parse_json_with_nested_braces_in_string() -> None:
    content = (
        '说明：{"action":"EXECUTE_TOOL","tool":"file.write","input":'
        '{"path":"a.gd","content":"func _ready() -> void:\\n\\tprint({})"}} 结束'
    )
    action = AgentResponseParser().parse(_response(content))
    assert action.action_type == "EXECUTE_TOOL"
    assert action.payload["input"]["content"] == "func _ready() -> void:\n\tprint({})"


def test_parse_json_with_raw_control_chars_in_string() -> None:
    """模型把真实换行/制表符直接写进字符串时，应转义后解析而不是判为非法 JSON。"""

    body = "extends Node2D\n\nfunc _ready() -> void:\n\tprint(1)"
    content = (
        '{"action":"EXECUTE_TOOL","tool":"file.write","input":'
        '{"path":"res://Bobber.gd","content":"' + body + '"}}'
    )
    action = AgentResponseParser().parse(_response(content))
    assert action.action_type == "EXECUTE_TOOL"
    assert action.payload["input"]["content"] == body


def test_parse_tool_call_fallback() -> None:
    call = ToolCall(call_id="call_1", name="file_list", arguments={"path": "res://"})
    action = AgentResponseParser().parse(_response(None, (call,)))
    assert action.action_type == "EXECUTE_TOOL"
    assert action.payload["tool"] == "file_list"
    assert action.payload["input"] == {"path": "res://"}


def test_parse_rejects_plain_text_with_preview() -> None:
    with pytest.raises(AgentActionInvalid) as excinfo:
        AgentResponseParser().parse(_response("请帮我修改项目"))
    assert excinfo.value.message == "模型响应不是合法 JSON"
    assert excinfo.value.details["content_preview"] == "请帮我修改项目"


def test_parse_rejects_invalid_json_with_preview() -> None:
    with pytest.raises(AgentActionInvalid) as excinfo:
        AgentResponseParser().parse(_response("{action: COMPLETE_EXECUTION}"))
    assert excinfo.value.message == "模型响应不是合法 JSON"
    assert "action" in excinfo.value.details["content_preview"]


def test_parse_rejects_missing_action() -> None:
    with pytest.raises(AgentActionInvalid) as excinfo:
        AgentResponseParser().parse(_response(json.dumps({"tool": "file.read"})))
    assert "缺少 action" in excinfo.value.message


def test_parse_rejects_unknown_action() -> None:
    with pytest.raises(AgentActionInvalid) as excinfo:
        AgentResponseParser().parse(_response(json.dumps({"action": "DELETE_EVERYTHING"})))
    assert "未知的 Agent Action" in excinfo.value.message


def test_parse_update_plan_allows_missing_objective() -> None:
    content = json.dumps(
        {
            "action": "UPDATE_PLAN",
            "steps": [{"type": "ANALYSIS", "description": "读取项目基本信息"}],
        }
    )
    action = AgentResponseParser().parse(_response(content))
    assert action.action_type == "UPDATE_PLAN"
    assert action.payload["objective"] is None
    assert action.payload["steps"][0]["type"] == "ANALYSIS"


def test_parse_rejects_step_without_type() -> None:
    content = json.dumps(
        {
            "action": "UPDATE_PLAN",
            "steps": [{"description": "读取项目基本信息", "status": "DONE"}],
        }
    )
    with pytest.raises(AgentActionInvalid) as excinfo:
        AgentResponseParser().parse(_response(content))
    assert excinfo.value.message == "未知的 Step 类型"
    assert excinfo.value.details["allowed_types"] == [
        "ANALYSIS",
        "APPROVAL",
        "COMPLETION",
        "PLANNING",
        "REPORT",
        "TOOL_EXECUTION",
        "USER_INPUT",
        "VERIFICATION",
    ]


def test_parse_create_plan_requires_objective() -> None:
    content = json.dumps(
        {"action": "CREATE_PLAN", "steps": [{"type": "ANALYSIS", "description": "分析"}]}
    )
    with pytest.raises(AgentActionInvalid) as excinfo:
        AgentResponseParser().parse(_response(content))
    assert excinfo.value.message == "CREATE_PLAN 缺少必需字段 objective"


def test_parse_uses_first_of_multiple_tool_calls() -> None:
    calls = (
        ToolCall(call_id="call_1", name="file_list", arguments={}),
        ToolCall(call_id="call_2", name="file_read", arguments={"path": "a.gd"}),
    )
    action = AgentResponseParser().parse(_response(None, calls))
    assert action.action_type == "EXECUTE_TOOL"
    assert action.payload["tool"] == "file_list"
