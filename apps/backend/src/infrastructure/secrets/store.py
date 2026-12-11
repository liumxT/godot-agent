"""密钥存储实现与访问约定。"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Protocol

from core.errors import ConfigError

KEYRING_SERVICE = "godot-ai-agent"
_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class SecretStore(Protocol):
    """密钥存取抽象；测试实现可替换为内存版本。"""

    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


def validate_name(name: str) -> str:
    if not _NAME_PATTERN.match(name):
        raise ConfigError(
            "密钥名称非法",
            details={"secret": name, "pattern": _NAME_PATTERN.pattern},
        )
    return name


class MemorySecretStore:
    """进程内实现，仅用于测试环境，避免污染本机凭证库。"""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self._data.get(name)

    def set(self, name: str, value: str) -> None:
        validate_name(name)
        if not value:
            raise ConfigError("密钥值不能为空", details={"secret": name})
        self._data[name] = value

    def delete(self, name: str) -> None:
        self._data.pop(name, None)


class KeyringSecretStore:
    """基于操作系统凭证库的实现（通过 keyring）。

    命名建议：``<provider>.<用途>``，例如 ``openai.api_key``。
    """

    def __init__(self, service: str = KEYRING_SERVICE) -> None:
        self._service = service

    def _keyring(self):
        try:
            import keyring
        except ImportError as exc:  # 依赖缺失属于配置问题，必须显式报错
            raise ConfigError(
                "缺少 keyring 依赖，无法访问操作系统凭证库",
                details={"hint": 'pip install "keyring"'},
            ) from exc
        return keyring

    def get(self, name: str) -> str | None:
        validate_name(name)
        keyring = self._keyring()
        try:
            return keyring.get_password(self._service, name)
        except Exception as exc:
            raise ConfigError("读取系统凭证库失败", details={"secret": name}) from exc

    def set(self, name: str, value: str) -> None:
        validate_name(name)
        if not value:
            raise ConfigError("密钥值不能为空", details={"secret": name})
        keyring = self._keyring()
        try:
            keyring.set_password(self._service, name, value)
        except Exception as exc:
            raise ConfigError("写入系统凭证库失败", details={"secret": name}) from exc

    def delete(self, name: str) -> None:
        validate_name(name)
        keyring = self._keyring()
        from keyring.errors import PasswordDeleteError

        try:
            keyring.delete_password(self._service, name)
        except PasswordDeleteError:
            return
        except Exception as exc:
            raise ConfigError("删除系统凭证失败", details={"secret": name}) from exc


SOURCE_ENV = "ENV"
SOURCE_STORE = "STORE"
SOURCE_MISSING = "MISSING"


class EnvFirstSecretStore:
    """环境变量优先、底层存储兜底的包装。

    只对 ``env_map`` 中显式登记的名称生效，其余名称原样转发，
    避免用环境变量覆盖客户端凭证等其他密钥。

    进程内通过 :meth:`set` 保存过的名称会立即以保存值生效，不再被旧的
    环境变量遮蔽；否则用户在前端保存新 Key 后，运行中的后端仍会继续使用
    启动时的环境变量，表现为“Key 怎么都换不掉”。
    """

    def __init__(self, store: SecretStore, env_map: Mapping[str, str]) -> None:
        self._store = store
        self._env_map = dict(env_map)
        self._overridden: set[str] = set()

    def get(self, name: str) -> str | None:
        env_name = self._env_map.get(name)
        if env_name and name not in self._overridden:
            value = os.environ.get(env_name)
            if value and value.strip():
                return value.strip()
        return self._store.get(name)

    def set(self, name: str, value: str) -> None:
        self._store.set(name, value)
        self._overridden.add(name)

    def delete(self, name: str) -> None:
        self._store.delete(name)
        self._overridden.discard(name)

    def source(self, name: str) -> str:
        """返回当前生效的来源：``ENV`` / ``STORE`` / ``MISSING``。"""

        env_name = self._env_map.get(name)
        if env_name and name not in self._overridden:
            value = os.environ.get(env_name)
            if value and value.strip():
                return SOURCE_ENV
        return SOURCE_STORE if self._store.get(name) else SOURCE_MISSING

    def describe(self, name: str) -> dict[str, object]:
        """返回可安全展示的凭据状态（从未包含明文）。"""

        value = self.get(name)
        return {
            "name": name,
            "configured": bool(value),
            "source": self.source(name),
            "masked": mask_secret(value),
        }


def mask_secret(value: str | None) -> str:
    """只保留尾 4 位用于人工核对，绝不返回完整密钥。"""

    if not value:
        return ""
    if len(value) <= 4:
        return "****"
    return "****" + value[-4:]


def require_secret(store: SecretStore, name: str) -> str:
    """读取必需密钥；缺失时以 ConfigError 终止启动，不静默降级。"""

    value = store.get(name)
    if value is None:
        raise ConfigError(
            "缺少必要密钥",
            details={
                "secret": name,
                "hint": "请在操作系统凭证库中配置，见 docs/03-development/secrets.md",
            },
        )
    return value


def redact(value: str | None) -> str:
    """日志/错误输出中的密钥占位，禁止输出原值。"""

    return "***" if value else ""
