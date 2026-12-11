"""模型响应到结构化 Agent Action 的解析（E6-T07 Step 6）。

容错策略（宽松提取 + 严格校验）：

- 允许 Markdown 代码块、JSON 前后的解释文字，只要其中存在一个完整的 JSON 对象；
- 提取出 JSON 对象后仍按严格 Schema 校验，不接受把任意模型文本当成可执行命令；
- 解析失败统一抛出 ``AgentActionInvalid``，并把截断后的原文摘要放进 details，
  由执行循环决定是否回灌纠错提示并重试。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from core.errors import AgentActionInvalid
from modules.agent_runtime.models import (
    ACTION_ANALYZE,
    ACTION_COMPLETE_EXECUTION,
    ACTION_CREATE_PLAN,
    ACTION_EXECUTE_TOOL,
    ACTION_FAIL_EXECUTION,
    ACTION_REPORT_PROGRESS,
    ACTION_REQUEST_APPROVAL,
    ACTION_REQUEST_USER_INPUT,
    ACTION_UPDATE_PLAN,
    AGENT_ACTION_TYPES,
    STEP_TYPES,
)
from modules.model_gateway.schemas import ModelResponse


@dataclass(frozen=True, slots=True)
class AgentAction:
    action_type: str
    payload: Mapping[str, Any] = field(default_factory=dict)


_PREVIEW_CHARS = 2000


def _invalid(message: str, **details: Any) -> AgentActionInvalid:
    return AgentActionInvalid(message, details=details)


def _strip_fence(text: str) -> str:
    """去掉包裹 JSON 的 Markdown 代码块围栏，保留其余内容。"""

    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if len(lines) < 2:
        return stripped
    body = lines[1:]
    if body and body[-1].strip().startswith("```"):
        body = body[:-1]
    return "\n".join(body).strip()


def _first_object(text: str) -> str | None:
    """扫描第一个括号配平的 JSON 对象，跳过字符串内的花括号与转义。"""

    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return text[start : index + 1]
        start = text.find("{", start + 1)
    return None


def _escape_string_controls(text: str) -> str:
    """把 JSON 字符串内部的裸控制字符转义。

    模型写多行 GDScript 时经常把真实换行/制表符直接塞进字符串，严格 JSON
    会判定为 ``Invalid control character``。这里只处理字符串内部的控制字符，
    字符串外的换行等合法空白保持不变。
    """

    out: list[str] = []
    in_string = False
    escaped = False
    changed = False
    for char in text:
        if not in_string:
            if char == '"':
                in_string = True
            out.append(char)
            continue
        if escaped:
            escaped = False
            out.append(char)
            continue
        if char == "\\":
            escaped = True
            out.append(char)
            continue
        if char == '"':
            in_string = False
            out.append(char)
            continue
        code = ord(char)
        if code < 0x20:
            changed = True
            if char == "\n":
                out.append("\\n")
            elif char == "\r":
                out.append("\\r")
            elif char == "\t":
                out.append("\\t")
            else:
                out.append(f"\\u{code:04x}")
            continue
        out.append(char)
    return "".join(out) if changed else text


def _loads(text: str) -> tuple[Any, json.JSONDecodeError | None]:
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        repaired = _escape_string_controls(text)
        if repaired is not text:
            try:
                return json.loads(repaired), None
            except json.JSONDecodeError:
                pass
        return None, exc


def _text(payload: Mapping[str, Any], key: str, action: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{action} 缺少必需字段 {key}", action=action, field=key)
    return value.strip()


def _normalize_steps(payload: Mapping[str, Any], action: str) -> list[dict[str, Any]]:
    raw = payload.get("steps")
    if not isinstance(raw, list) or not raw:
        raise _invalid("计划必须包含至少一个 Step", action=action, field="steps")
    steps: list[dict[str, Any]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, Mapping):
            raise _invalid("Step 必须是对象", action=action, index=index)
        step_type = str(item.get("type", "")).strip().upper()
        if step_type not in STEP_TYPES:
            raise _invalid(
                "未知的 Step 类型",
                action=action,
                index=index,
                step_type=step_type,
                allowed_types=sorted(STEP_TYPES),
            )
        description = str(item.get("description", "")).strip()
        if not description:
            raise _invalid("Step 描述不能为空", action=action, index=index)
        raw_dependencies = item.get("dependencies", [])
        if not isinstance(raw_dependencies, list):
            raise _invalid("Step 依赖必须是数组", action=action, index=index)
        dependencies: list[int] = []
        for dependency in raw_dependencies:
            try:
                number = int(dependency)
            except (TypeError, ValueError) as exc:
                raise _invalid("Step 依赖必须是 Step 序号", action=action, index=index) from exc
            if number < 1 or number >= index:
                raise _invalid(
                    "Step 依赖必须指向更早的 Step",
                    action=action,
                    index=index,
                    dependency=number,
                )
            dependencies.append(number)
        steps.append(
            {
                "type": step_type,
                "description": description,
                "dependencies": dependencies,
            }
        )
    return steps


class AgentResponseParser:
    """把模型响应转换成受控的 Agent Action。"""

    def parse(self, response: ModelResponse) -> AgentAction:
        payload = self._payload(response)
        raw_action = payload.get("action")
        if not isinstance(raw_action, str):
            raise _invalid("模型响应缺少 action 字段")
        action = raw_action.strip().upper()
        if action not in AGENT_ACTION_TYPES:
            raise _invalid("未知的 Agent Action", action=action)

        normalized: dict[str, Any] = {"action": action}
        if action == ACTION_EXECUTE_TOOL:
            normalized["tool"] = _text(payload, "tool", action)
            tool_input = payload.get("input", {})
            if not isinstance(tool_input, Mapping):
                raise _invalid("工具输入必须是对象", action=action, field="input")
            normalized["input"] = dict(tool_input)
            scope = payload.get("resource_scope", [])
            if not isinstance(scope, list) or any(not isinstance(item, str) for item in scope):
                raise _invalid("resource_scope 必须是字符串数组", action=action)
            normalized["resource_scope"] = list(scope)
            approval_id = payload.get("approval_id")
            if approval_id is not None and not isinstance(approval_id, str):
                raise _invalid("approval_id 必须是字符串", action=action)
            normalized["approval_id"] = approval_id
        elif action == ACTION_CREATE_PLAN:
            normalized["objective"] = _text(payload, "objective", action)
            normalized["steps"] = _normalize_steps(payload, action)
        elif action == ACTION_UPDATE_PLAN:
            # 更新计划允许省略 objective：执行循环会沿用当前活动计划的目标。
            objective = payload.get("objective")
            normalized["objective"] = (
                objective.strip() if isinstance(objective, str) and objective.strip() else None
            )
            normalized["steps"] = _normalize_steps(payload, action)
        elif action == ACTION_FAIL_EXECUTION:
            normalized["reason"] = _text(payload, "reason", action)
        elif action == ACTION_REQUEST_USER_INPUT:
            normalized["question"] = _text(payload, "question", action)
        elif action == ACTION_COMPLETE_EXECUTION:
            summary = payload.get("summary")
            normalized["summary"] = summary.strip() if isinstance(summary, str) else None
        elif action == ACTION_REQUEST_APPROVAL:
            reason = payload.get("reason")
            normalized["reason"] = reason.strip() if isinstance(reason, str) else None
        elif action in {ACTION_ANALYZE, ACTION_REPORT_PROGRESS}:
            summary = payload.get("summary")
            normalized["summary"] = summary.strip() if isinstance(summary, str) else None
        return AgentAction(action_type=action, payload=normalized)

    @staticmethod
    def _payload(response: ModelResponse) -> Mapping[str, Any]:
        content = (response.content or "").strip()
        if content:
            text = _strip_fence(content)
            data, error = _loads(text)
            if data is None:
                candidate = _first_object(text)
                if candidate is not None:
                    data, error = _loads(candidate)
            if data is None:
                raise _invalid(
                    "模型响应不是合法 JSON",
                    reason=str(error) if error is not None else "未找到 JSON 对象",
                    status=response.status,
                    content_chars=len(content),
                    content_preview=content[:_PREVIEW_CHARS],
                )
            if not isinstance(data, Mapping):
                raise _invalid(
                    "模型响应必须是 JSON 对象",
                    status=response.status,
                    content_preview=content[:_PREVIEW_CHARS],
                )
            return data
        if response.tool_calls:
            # Provider 可能在一轮内返回多个并行 Tool Call（例如同时读取两个文件）。
            # 执行循环每轮只推进一个动作：取第一个执行、其余忽略，后续轮次模型可再次请求，
            # 不能把这种合法响应当成解析失败而终止整轮。
            call = response.tool_calls[0]
            return {
                "action": ACTION_EXECUTE_TOOL,
                "tool": call.name,
                "input": dict(call.arguments),
            }
        raise _invalid("模型响应缺少内容", status=response.status)


__all__ = ["AgentAction", "AgentResponseParser"]
