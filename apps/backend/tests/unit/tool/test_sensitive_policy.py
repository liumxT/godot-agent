"""敏感文件策略与单次授权单元测试（P4）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from modules.tool.policy_sensitive import SensitiveAccessRegistry, SensitivePolicy


def test_sensitive_policy_covers_names_suffixes_prefixes_and_directories() -> None:
    policy = SensitivePolicy()

    for path in (
        "credentials.json",
        "project.godot",
        "export_presets.cfg",
        "certs/server.pem",
        "keys/deploy.key",
        ".env",
        ".env.local",
        "secrets.yaml",
        "secrets/db.txt",
    ):
        assert policy.is_sensitive(path), path
        assert policy.reason(path)

    for path in ("src/player.gd", "scenes/main.tscn", "docs/readme.md", "keys/keystore.txt"):
        assert not policy.is_sensitive(path), path


def test_single_use_grant_is_consumed_once() -> None:
    registry = SensitiveAccessRegistry()
    grant = registry.grant(
        project_id="prj_1",
        relative_path="credentials.json",
        reason="用户确认读取一次",
        granted_by="user_1",
    )

    assert registry.peek(project_id="prj_1") == (grant,)
    consumed = registry.consume(project_id="prj_1", relative_path="credentials.json")
    assert consumed is not None and consumed.token == grant.token
    assert registry.consume(project_id="prj_1", relative_path="credentials.json") is None
    assert registry.peek(project_id="prj_1") == ()


def test_grant_is_scoped_to_project_and_path() -> None:
    registry = SensitiveAccessRegistry()
    registry.grant(
        project_id="prj_1",
        relative_path="keys/x.key",
        reason="r",
        granted_by="u",
    )

    assert registry.consume(project_id="prj_2", relative_path="keys/x.key") is None
    assert registry.consume(project_id="prj_1", relative_path="keys/other.key") is None
    assert registry.consume(project_id="prj_1", relative_path="keys/x.key") is not None


def test_expired_grant_cannot_be_consumed() -> None:
    current = [datetime(2026, 1, 1, tzinfo=UTC)]
    registry = SensitiveAccessRegistry(clock=lambda: current[0], ttl_seconds=60)
    registry.grant(project_id="prj_1", relative_path="credentials.json", reason="r", granted_by="u")

    current[0] = current[0] + timedelta(seconds=61)
    assert registry.consume(project_id="prj_1", relative_path="credentials.json") is None
