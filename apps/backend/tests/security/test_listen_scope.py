"""本地监听范围（B-07）。

后端只允许绑定回环地址：默认值、显式配置、环境变量覆盖三条入口都必须受限，
且实际启动时传给 uvicorn 的就是校验后的地址。
"""

from __future__ import annotations

import ipaddress
from pathlib import Path

import pytest
from _support import security_settings

from app import server
from config.settings import load_settings
from core.errors import ConfigError


def test_default_listen_scope_is_loopback(tmp_path: Path) -> None:
    settings = security_settings(tmp_path)

    assert settings.host == "127.0.0.1"
    assert settings.port == 8765


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "  LOCALHOST  "])
def test_loopback_hosts_are_accepted(tmp_path: Path, host: str) -> None:
    assert security_settings(tmp_path, host=host).host == host.strip().lower()


@pytest.mark.parametrize(
    "host",
    ["0.0.0.0", "::", "192.168.1.20", "10.0.0.5", "8.8.8.8", "example.com", "127.0.0.1.nip.io"],
)
def test_non_loopback_hosts_are_rejected(tmp_path: Path, host: str) -> None:
    with pytest.raises(ConfigError):
        security_settings(tmp_path, host=host)


def test_environment_override_cannot_widen_listen_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GODOT_AI_HOST", "0.0.0.0")

    with pytest.raises(ConfigError):
        security_settings(tmp_path)


def test_load_settings_rejects_wildcard_override(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(
            _env_file=None,
            host="0.0.0.0",
            environment="test",
            data_dir=str(tmp_path),
            database_url=f"sqlite+aiosqlite:///{(tmp_path / 'security.db').as_posix()}",
        )


def test_run_binds_validated_loopback_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, object] = {}
    monkeypatch.setattr(
        server, "ensure_port_available", lambda host, port: calls.update(probe=(host, port))
    )
    monkeypatch.setattr(server.uvicorn, "run", lambda *args, **kwargs: calls.update(run=kwargs))

    server.run(security_settings(tmp_path), app=object())

    assert calls["probe"] == ("127.0.0.1", 8765)
    assert calls["run"]["host"] == "127.0.0.1"
    assert calls["run"]["port"] == 8765


def test_localhost_resolves_to_loopback_only() -> None:
    addresses = server._listen_addresses("localhost", 8765)

    assert addresses
    for entry in addresses:
        assert ipaddress.ip_address(entry[4][0]).is_loopback
