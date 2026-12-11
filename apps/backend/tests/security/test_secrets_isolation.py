"""Secrets 隔离（B-07）。

两条出口都必须脱敏：日志（结构化日志与红色过滤器）和 Context（会被持久化并
送入模型的分层上下文）。任一出口出现原始凭证即视为回归。
"""

from __future__ import annotations

import logging
from pathlib import Path

from _support import running_app

from core.logging import (
    capture_logs,
    clear_registered_secrets,
    log_event,
    redact_text,
    register_secret,
)
from modules.agent_runtime.observability import sanitize
from modules.context.service import ContextAssemblyRequest, ContextAssemblyService, ContextLayer
from modules.project_registry.service import ProjectRegistryService

_FAKE_API_KEY = "sk-live-0123456789abcdef"
_FAKE_BEARER = "eyJhbGciOiJIUzI1NiJ9.payload.signature"
_FAKE_PASSWORD = "hunter2-very-secret"


def test_log_messages_redact_common_credentials() -> None:
    logger = logging.getLogger("security.logs")
    with capture_logs() as records:
        log_event(logger, logging.INFO, "security_probe", f"api_key={_FAKE_API_KEY}")
        log_event(logger, logging.INFO, "security_probe", f"Authorization: Bearer {_FAKE_BEARER}")
        log_event(logger, logging.WARNING, "security_probe", f"password={_FAKE_PASSWORD}")

    rendered = "\n".join(str(record) for record in records)
    assert _FAKE_API_KEY not in rendered
    assert _FAKE_BEARER not in rendered
    assert _FAKE_PASSWORD not in rendered
    assert "***" in rendered


def test_registered_secret_is_redacted_everywhere() -> None:
    secret = "client-secret-7c1f9a2b4d6e8f0a"
    register_secret(secret)
    try:
        assert secret not in redact_text(f"握手失败 secret={secret}")
        assert redact_text(f"握手失败 secret={secret}").endswith("***")
    finally:
        clear_registered_secrets()


def test_agent_observability_sanitize_redacts_nested_secrets() -> None:
    cleaned = sanitize(
        {
            "ok": "visible",
            "request": {
                "api_key": _FAKE_API_KEY,
                "headers": [{"authorization": f"Bearer {_FAKE_BEARER}"}],
                "nested": {"client_secret": "abc123"},
            },
            "reasoning_content": "hidden chain of thought",
        }
    )

    assert cleaned["ok"] == "visible"
    assert cleaned["request"]["api_key"] == "[REDACTED]"
    assert cleaned["request"]["headers"][0]["authorization"] == "[REDACTED]"
    assert cleaned["request"]["nested"]["client_secret"] == "[REDACTED]"
    assert cleaned["reasoning_content"] == "[REDACTED]"


async def _project_id(app, tmp_path: Path) -> str:
    root = tmp_path / "game"
    root.mkdir(exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    projects = app.state.services.get("project_registry_service", ProjectRegistryService)
    registered = await projects.register(project_root=str(root), name="Security Context")
    return registered.project_id


async def test_context_never_persists_secrets(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        contexts = app.state.services.get("context_assembly_service", ContextAssemblyService)
        project_id = await _project_id(app, tmp_path)
        result = await contexts.assemble(
            ContextAssemblyRequest(project_id=project_id),
            layers=(
                ContextLayer(
                    layer="TOOL",
                    content={
                        "note": "visible",
                        "api_key": _FAKE_API_KEY,
                        "headers": {"authorization": f"Bearer {_FAKE_BEARER}"},
                    },
                    source_refs=("tool-call:security-probe",),
                ),
            ),
        )
        persisted = await contexts.get(result.context_id)

    serialized = repr(persisted)
    assert _FAKE_API_KEY not in serialized
    assert _FAKE_BEARER not in serialized
    tool_layer = next(item for item in persisted.layers if item.layer == "TOOL")
    assert tool_layer.content["note"] == "visible"
    assert tool_layer.content["api_key"] == "[REDACTED]"
    assert tool_layer.content["headers"]["authorization"] == "[REDACTED]"
