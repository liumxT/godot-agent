"""敏感文件策略与单次授权（P4）。

敏感文件默认禁止访问。确需读取时必须走"特殊询问"：由调用方在用户确认后
登记一次授权，读取一次后立即失效，不允许批量或重复使用；写入/删除敏感
文件不提供授权通道，始终拒绝。

本模块只做判定与授权登记，不负责弹窗；弹窗在 P5 的 Godot 审批面板实现。
``user://`` 属于 Godot 用户数据目录，路径沙箱会直接拒绝，不进入本策略。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from core.security.tokens import ensure_utc, utcnow

__all__ = [
    "SENSITIVE_DIRECTORIES",
    "SENSITIVE_NAMES",
    "SENSITIVE_SUFFIXES",
    "SensitiveAccessRegistry",
    "SensitiveGrant",
    "SensitivePolicy",
]

SENSITIVE_NAMES = frozenset(
    {
        "credentials.cfg",
        "credentials.json",
        "client_secret.txt",
        "export_presets.cfg",
        "project.godot",
        "secrets.yaml",
        "secrets.yml",
        "secrets.json",
    }
)
SENSITIVE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".keystore", ".pfx"})
SENSITIVE_PREFIXES = ("secrets", ".env", "secret.")
SENSITIVE_DIRECTORIES = frozenset({".godot_ai_agent", "secrets"})
DEFAULT_GRANT_TTL_SECONDS = 300


class SensitivePolicy:
    """按文件名、后缀、前缀与目录判定敏感路径。"""

    def reason(self, relative_path: str) -> str | None:
        parts = [part for part in relative_path.replace("\\", "/").split("/") if part]
        if not parts:
            return None
        name = parts[-1].lower()
        if name in SENSITIVE_NAMES:
            return f"敏感文件名: {parts[-1]}"
        if any(name.endswith(suffix) for suffix in SENSITIVE_SUFFIXES):
            return f"敏感文件类型: {parts[-1]}"
        if any(name.startswith(prefix) for prefix in SENSITIVE_PREFIXES):
            return f"敏感文件前缀: {parts[-1]}"
        for directory in parts[:-1]:
            if directory.lower() in SENSITIVE_DIRECTORIES:
                return f"敏感目录: {directory}"
        return None

    def is_sensitive(self, relative_path: str) -> bool:
        return self.reason(relative_path) is not None


@dataclass(frozen=True, slots=True)
class SensitiveGrant:
    token: str
    project_id: str
    relative_path: str
    reason: str
    granted_by: str
    granted_at: datetime
    expires_at: datetime


class SensitiveAccessRegistry:
    """进程内单次授权登记表；每一条授权只能被消费一次。"""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = utcnow,
        ttl_seconds: int = DEFAULT_GRANT_TTL_SECONDS,
    ) -> None:
        self._clock = clock
        self._ttl = timedelta(seconds=ttl_seconds)
        self._grants: dict[str, SensitiveGrant] = {}

    def grant(
        self, *, project_id: str, relative_path: str, reason: str, granted_by: str
    ) -> SensitiveGrant:
        now = self._clock()
        grant = SensitiveGrant(
            token="sgr_" + uuid4().hex[:12],
            project_id=project_id,
            relative_path=relative_path.replace("\\", "/").strip("/"),
            reason=reason[:256],
            granted_by=granted_by,
            granted_at=now,
            expires_at=now + self._ttl,
        )
        self._grants[grant.token] = grant
        return grant

    def consume(self, *, project_id: str, relative_path: str) -> SensitiveGrant | None:
        """消费一次授权；过期或已用过的授权不可复用。"""

        target = relative_path.replace("\\", "/").strip("/")
        now = self._clock()
        for token, grant in list(self._grants.items()):
            if ensure_utc(grant.expires_at) <= now:
                self._grants.pop(token, None)
                continue
            if grant.project_id != project_id or grant.relative_path != target:
                continue
            self._grants.pop(token, None)
            return grant
        return None

    def peek(self, *, project_id: str) -> tuple[SensitiveGrant, ...]:
        now = self._clock()
        return tuple(
            grant
            for grant in self._grants.values()
            if grant.project_id == project_id and ensure_utc(grant.expires_at) > now
        )

    def revoke(self, token: str) -> bool:
        return self._grants.pop(token, None) is not None
