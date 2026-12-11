"""工具沙箱：路径约束与命令策略（P4）。

路径规则：所有路径参数先去掉 ``res://``，再做规范化与 ``resolve()``，必须
落在项目根内；绝对路径、``..`` 路径段、隐藏路径、``user://``、符号链接逃逸
与敏感文件一律拒绝。文件 Adapter、命令 Adapter 与策略试运行接口共用本模块，
不允许各自实现一套。

命令规则：黑名单优先硬拦截；未命中黑名单时只允许白名单前缀；命令必须能被
解析为参数列表（使用 ``exec`` 语义，不经过 shell），并带超时与输出截断。
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from modules.tool.policy_sensitive import SensitivePolicy

__all__ = [
    "DEFAULT_COMMAND_TIMEOUT_SECONDS",
    "DEFAULT_WHITELIST",
    "MAX_COMMAND_TIMEOUT_SECONDS",
    "MAX_OUTPUT_BYTES",
    "CommandDecision",
    "CommandPolicy",
    "PathSandbox",
    "SandboxViolation",
    "normalize_program",
]

DEFAULT_COMMAND_TIMEOUT_SECONDS = 30.0
MAX_COMMAND_TIMEOUT_SECONDS = 120.0
MAX_OUTPUT_BYTES = 64 * 1024

DEFAULT_WHITELIST: tuple[tuple[str, ...], ...] = (
    ("git", "status"),
    ("git", "diff"),
    ("git", "log"),
    ("git", "show"),
    ("git", "branch"),
    ("git", "rev-parse"),
    ("git", "ls-files"),
    ("godot", "--headless", "--check-only"),
)

# Godot 只读校验：``--headless`` 与 ``--check-only`` 必须同时出现，但允许模型
# 把 ``--path`` / ``--script`` 放在任意位置（模型常见写法是 ``--path .`` 在前）。
_GODOT_CHECK_RULE: tuple[str, ...] = ("godot", "--headless", "--check-only")
_GODOT_CHECK_FLAGS = frozenset({"--headless", "--check-only"})
_GODOT_CHECK_OPTIONS = frozenset({"--path", "--script"})

BLACKLIST_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\brm\s+(-[a-z]+\s+)*(-[rf]{1,2}\s+)*(/|~|\*|[a-z]:\\|\\\\)",
        r"\b(mkfs|mkfs\.\w+|diskpart)\b",
        r"\bformat(\.com)?\b",
        r"\bshutdown\b|\breboot\b|\bhalt\b|\bpoweroff\b",
        r"\bdd\s+if=",
        r"\bdel\s+/[sfq]",
        r"\b(rd|rmdir)\s+/s",
        r"\b(reg\s+delete|bcdedit|vssadmin)\b",
        r"\b(curl|wget|invoke-webrequest|iwr|certutil)\b.*(\||>|http)",
        r"(\||&&|;)\s*(sh|bash|zsh|powershell|pwsh|cmd)\b",
        r":\(\)\s*\{",
    )
)
SHELL_METACHARACTERS = re.compile(r"[;&|<>`]|\$\(|\$\{|\r|\n")
# 跨平台一致地拦截 Windows 盘符 / UNC 前缀，避免在 POSIX 主机上被当作普通文件名。
_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|//)")


class SandboxViolation(Exception):
    """路径不在项目范围内或命中禁止规则。"""

    code = "PATH_DENIED"


class PathSandbox:
    """项目根路径沙箱；``check_sensitive=False`` 仅用于读取前的授权判定。"""

    def __init__(self, root: Path, *, sensitive: SensitivePolicy | None = None) -> None:
        self.root = Path(root).resolve()
        self._sensitive = sensitive or SensitivePolicy()

    def resolve(self, raw: str, *, check_sensitive: bool = True) -> Path:
        text = (raw or "").strip()
        text = text.removeprefix("res://")
        if text.startswith("user://"):
            raise SandboxViolation("不允许访问 user:// 路径")
        if not text or text == ".":
            resolved = self.root
        else:
            if _WINDOWS_ABSOLUTE.match(text):
                raise SandboxViolation("不允许使用绝对路径")
            candidate = Path(text)
            if candidate.is_absolute():
                raise SandboxViolation("不允许使用绝对路径")
            for part in candidate.parts:
                if part == "..":
                    raise SandboxViolation("不允许包含 .. 路径段")
                if part.startswith("."):
                    raise SandboxViolation("不允许访问隐藏路径")
            resolved = (self.root / candidate).resolve()
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:  # 符号链接指向项目根外时同样在此拒绝
            raise SandboxViolation("路径逃逸出项目根目录") from exc
        if check_sensitive:
            reason = self._sensitive.reason(self.relative(resolved))
            if reason is not None:
                raise SandboxViolation(reason)
        return resolved

    def relative(self, path: Path) -> str:
        return path.resolve().relative_to(self.root).as_posix()

    def sensitive_reason(self, relative_path: str) -> str | None:
        return self._sensitive.reason(relative_path)

    def is_sensitive(self, relative_path: str) -> bool:
        return self._sensitive.is_sensitive(relative_path)


def normalize_program(argv0: str) -> str:
    # 同时接受 POSIX 与 Windows 分隔符：Windows 路径在 Linux CI 上也要能正确取 basename。
    name = PureWindowsPath(argv0).name.lower()
    return name.removesuffix(".exe") or name


def _is_godot_check(normalized: tuple[str, ...]) -> bool:
    """判断是否为 Godot 只读校验命令（``--headless`` + ``--check-only``）。

    ``--path`` 只接受项目内的相对路径，``--script`` 只接受 ``res://`` 资源，
    其余参数一律拒绝，避免借校验命令执行任意文件。
    """

    if not normalized or normalized[0] != "godot":
        return False
    if not _GODOT_CHECK_FLAGS <= set(normalized[1:]):
        return False
    index = 1
    while index < len(normalized):
        token = normalized[index]
        if token in _GODOT_CHECK_FLAGS:
            index += 1
            continue
        if token not in _GODOT_CHECK_OPTIONS or index + 1 >= len(normalized):
            return False
        value = normalized[index + 1]
        if token == "--path":
            if value != "." and (value.startswith(("/", "\\")) or ":" in value or ".." in value):
                return False
        elif not value.startswith("res://"):
            return False
        index += 2
    return True


@dataclass(frozen=True, slots=True)
class CommandDecision:
    allowed: bool
    argv: tuple[str, ...]
    reason: str | None
    matched_rule: str | None


class CommandPolicy:
    """白名单优先、黑名单硬拦截的命令策略。"""

    def __init__(
        self,
        *,
        whitelist: tuple[tuple[str, ...], ...] | None = None,
        blacklist: tuple[re.Pattern[str], ...] | None = None,
    ) -> None:
        self._whitelist = tuple(
            tuple(part.lower() for part in rule)
            for rule in (whitelist if whitelist is not None else DEFAULT_WHITELIST)
        )
        self._blacklist = blacklist if blacklist is not None else BLACKLIST_PATTERNS

    def evaluate(self, command: str) -> CommandDecision:
        text = (command or "").strip()
        if not text:
            return CommandDecision(False, (), "命令不能为空", None)
        for pattern in self._blacklist:
            if pattern.search(text):
                return CommandDecision(False, (), "命令命中黑名单，已拦截", pattern.pattern)
        if SHELL_METACHARACTERS.search(text):
            return CommandDecision(False, (), "命令包含 shell 元字符，不允许执行", "shell")
        try:
            argv = tuple(shlex.split(text))
        except ValueError as exc:
            return CommandDecision(False, (), f"命令解析失败: {exc}", None)
        if not argv:
            return CommandDecision(False, (), "命令不能为空", None)
        normalized = (normalize_program(argv[0]), *(part.lower() for part in argv[1:]))
        for rule in self._whitelist:
            # Godot 校验规则不能按前缀放行，否则尾部可挂任意参数；交给严格校验。
            if rule == _GODOT_CHECK_RULE:
                continue
            if normalized[: len(rule)] == rule:
                return CommandDecision(True, argv, None, " ".join(rule))
        if _GODOT_CHECK_RULE in self._whitelist and _is_godot_check(normalized):
            return CommandDecision(True, argv, None, " ".join(_GODOT_CHECK_RULE))
        return CommandDecision(
            False,
            argv,
            "命令不在白名单内，默认拒绝",
            None,
        )

    def whitelist(self) -> tuple[tuple[str, ...], ...]:
        return self._whitelist
