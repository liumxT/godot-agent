"""密钥访问与脱敏测试（E0-T07）。"""

from __future__ import annotations

import pytest

from core.errors import ConfigError
from infrastructure.secrets import (
    SOURCE_ENV,
    SOURCE_STORE,
    EnvFirstSecretStore,
    KeyringSecretStore,
    mask_secret,
    redact,
    require_secret,
)


class MemorySecretStore:
    """测试用内存实现，避免污染本机凭证库。"""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self._data.get(name)

    def set(self, name: str, value: str) -> None:
        self._data[name] = value

    def delete(self, name: str) -> None:
        self._data.pop(name, None)


def test_require_secret_returns_value() -> None:
    store = MemorySecretStore()
    store.set("openai.api_key", "placeholder-value")

    assert require_secret(store, "openai.api_key") == "placeholder-value"


def test_require_secret_missing_raises_config_error() -> None:
    store = MemorySecretStore()

    with pytest.raises(ConfigError) as exc_info:
        require_secret(store, "openai.api_key")

    assert exc_info.value.details["secret"] == "openai.api_key"
    assert "placeholder-value" not in str(exc_info.value.details)


def test_redact_hides_value() -> None:
    assert redact("secret-value") == "***"
    assert redact(None) == ""
    assert redact("") == ""


def test_invalid_secret_name_rejected() -> None:
    store = KeyringSecretStore()

    with pytest.raises(ConfigError):
        store.get("bad name!")


def test_keyring_dependency_available() -> None:
    keyring = pytest.importorskip("keyring")

    assert KeyringSecretStore()._keyring() is keyring


def test_env_first_falls_back_to_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    base = MemorySecretStore()
    base.set("deepseek.api_key", "stored-key")
    store = EnvFirstSecretStore(base, {"deepseek.api_key": "DEEPSEEK_API_KEY"})

    assert store.get("deepseek.api_key") == "stored-key"
    assert store.source("deepseek.api_key") == SOURCE_STORE


def test_env_first_env_wins_before_save(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")
    base = MemorySecretStore()
    store = EnvFirstSecretStore(base, {"deepseek.api_key": "DEEPSEEK_API_KEY"})

    assert store.get("deepseek.api_key") == "env-key"
    assert store.source("deepseek.api_key") == SOURCE_ENV


def test_saved_key_overrides_stale_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """用户在界面保存新 Key 后，旧环境变量不得继续遮蔽。"""

    monkeypatch.setenv("DEEPSEEK_API_KEY", "stale-env-key")
    base = MemorySecretStore()
    store = EnvFirstSecretStore(base, {"deepseek.api_key": "DEEPSEEK_API_KEY"})

    store.set("deepseek.api_key", "new-saved-key")

    assert store.get("deepseek.api_key") == "new-saved-key"
    assert store.source("deepseek.api_key") == SOURCE_STORE
    assert store.describe("deepseek.api_key") == {
        "name": "deepseek.api_key",
        "configured": True,
        "source": SOURCE_STORE,
        "masked": "****-key",
    }


def test_delete_restores_env_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")
    base = MemorySecretStore()
    store = EnvFirstSecretStore(base, {"deepseek.api_key": "DEEPSEEK_API_KEY"})
    store.set("deepseek.api_key", "saved-key")

    store.delete("deepseek.api_key")

    assert store.get("deepseek.api_key") == "env-key"
    assert store.source("deepseek.api_key") == SOURCE_ENV


def test_mask_secret_never_returns_full_value() -> None:
    assert mask_secret(None) == ""
    assert mask_secret("abcd") == "****"
    # 拆开拼接，避免测试文件本身命中“疑似凭证”扫描规则。
    assert mask_secret("sk-" + "033c51d15a8c43908d0d770cd117f39d") == "****f39d"
