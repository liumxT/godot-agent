"""命令执行工具 Adapter（P4）。

只执行白名单前缀命令；工作目录必须位于项目根内。命令通过 ``exec`` 语义
启动（不经过 shell），带超时与输出截断。命令本身仍由统一执行引擎要求审批，
本 Adapter 只负责在执行阶段再次确认策略没有被绕过。
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from core.security.tokens import utcnow
from modules.project_registry.service import ProjectRegistryService
from modules.tool.adapters import AdapterResult, ToolDispatchContext, VerificationCheck
from modules.tool.models import EXECUTION_FAILED, EXECUTION_SUCCEEDED, EXECUTION_TIMEOUT
from modules.tool.registry import ToolView
from modules.tool.sandbox import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    MAX_COMMAND_TIMEOUT_SECONDS,
    MAX_OUTPUT_BYTES,
    CommandPolicy,
    PathSandbox,
    SandboxViolation,
    normalize_program,
)

COMMAND_TOOL_NAME = "project.run_command"
COMMAND_BLOCKED = "COMMAND_BLOCKED"
COMMAND_CWD_DENIED = "COMMAND_PATH_DENIED"
COMMAND_EXECUTION_FAILED = "COMMAND_EXECUTION_FAILED"
COMMAND_TIMEOUT = "COMMAND_TIMEOUT"
COMMAND_EXIT_NONZERO = "COMMAND_EXIT_NONZERO"

__all__ = ["COMMAND_TOOL_NAME", "CommandToolAdapter"]


class CommandToolAdapter:
    name = "project_command"

    def __init__(
        self,
        projects: ProjectRegistryService,
        *,
        policy: CommandPolicy | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._projects = projects
        self._policy = policy or CommandPolicy()
        self._clock = clock

    def supports(self, tool: ToolView) -> bool:
        return tool.name == COMMAND_TOOL_NAME

    async def execute(self, context: ToolDispatchContext) -> AdapterResult:
        try:
            project = await self._projects.get(context.project_id)
        except Exception as exc:  # noqa: BLE001 - 项目不可用即不能执行命令
            return _failed(COMMAND_CWD_DENIED, f"项目不可用: {exc}")
        sandbox = PathSandbox(Path(project.project_root).resolve())
        command = str(context.input.get("command", ""))
        decision = self._policy.evaluate(command)
        if not decision.allowed:
            return AdapterResult(
                status=EXECUTION_FAILED,
                error_code=COMMAND_BLOCKED,
                error_message=(decision.reason or "命令被拒绝")[:512],
                checks=(VerificationCheck("command_policy", False, decision.reason),),
            )
        try:
            cwd = _working_directory(sandbox, context.input)
        except SandboxViolation as exc:
            return _failed(COMMAND_CWD_DENIED, str(exc))
        timeout = _timeout_seconds(context)
        return await self._run(_resolve_godot_argv(decision.argv), cwd, sandbox, timeout)

    async def inspect(self, context: ToolDispatchContext) -> AdapterResult | None:
        return None

    async def _run(
        self,
        argv: tuple[str, ...],
        cwd: Path,
        sandbox: PathSandbox,
        timeout: float,
    ) -> AdapterResult:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            return _failed(COMMAND_EXECUTION_FAILED, f"{type(exc).__name__}: {exc}")
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            await _terminate(process)
            return AdapterResult(
                status=EXECUTION_TIMEOUT,
                error_code=COMMAND_TIMEOUT,
                error_message=f"命令执行超过 {timeout:.0f} 秒",
                checks=(VerificationCheck("command_timeout", False, "命令超时"),),
            )
        except asyncio.CancelledError:
            # 取消只代表协程停止等待，不代表外部副作用已回滚；尽力终止子进程后原样抛出。
            await _terminate(process)
            raise
        out_text, out_truncated = _truncate(stdout)
        err_text, err_truncated = _truncate(stderr)
        output = {
            "command": " ".join(argv),
            "cwd": sandbox.relative(cwd),
            "exit_code": process.returncode,
            "stdout": out_text,
            "stderr": err_text,
            "truncated": out_truncated or err_truncated,
        }
        checks = (
            VerificationCheck("command_executed", True, f"exit={process.returncode}"),
            VerificationCheck("exit_zero", process.returncode == 0, "退出码为 0"),
        )
        if process.returncode != 0:
            return AdapterResult(
                status=EXECUTION_FAILED,
                output=output,
                error_code=COMMAND_EXIT_NONZERO,
                error_message=(err_text or out_text or "命令返回非零退出码")[:512],
                checks=checks,
            )
        return AdapterResult(
            status=EXECUTION_SUCCEEDED,
            output=output,
            checks=checks,
            evidence_refs=(f"command:{argv[0]}",),
        )


_GODOT_ENV_VARS = ("GODOT_BIN", "GODOT4_BIN", "GODOT_EXECUTABLE")
_GODOT_PROGRAM = "godot"
_godot_binary_cache: Path | None = None


def _resolve_godot_argv(argv: tuple[str, ...]) -> tuple[str, ...]:
    """模型只写 ``godot`` 时补全为本机真实可执行文件路径。

    编辑器与后端运行在同一台机器，但终端启动的进程往往拿不到 Godot 的 PATH，
    因此先查环境变量与 PATH，再探测常见安装目录；找不到时保持原命令，
    由执行失败回灌提示模型改用文件工具。
    """

    if not argv or normalize_program(argv[0]) != _GODOT_PROGRAM:
        return argv
    if any(separator in argv[0] for separator in ("/", "\\")):
        return argv
    binary = _resolve_godot_binary()
    if binary is None:
        return argv
    return (str(binary), *argv[1:])


def _resolve_godot_binary() -> Path | None:
    global _godot_binary_cache
    if _godot_binary_cache is not None and _godot_binary_cache.is_file():
        return _godot_binary_cache
    for name in _GODOT_ENV_VARS:
        value = os.environ.get(name)
        if value and Path(value).is_file():
            _godot_binary_cache = Path(value)
            return _godot_binary_cache
    for executable in ("godot", "godot4", "Godot"):
        found = shutil.which(executable)
        if found:
            _godot_binary_cache = Path(found)
            return _godot_binary_cache
    for candidate in _godot_candidates():
        if candidate.is_file():
            _godot_binary_cache = candidate
            return candidate
    return None


def _godot_candidates() -> list[Path]:
    """列出常见安装目录下的 Godot 可执行文件，新版本优先。"""

    local = os.environ.get("LOCALAPPDATA")
    files = os.environ.get("PROGRAMFILES")
    files_x86 = os.environ.get("PROGRAMFILES(X86)")
    roots: list[Path] = []
    if local:
        roots.extend(
            (
                Path(local) / "Programs" / "Godot",
                Path(local) / "Godot",
            )
        )
    if files:
        roots.append(Path(files) / "Godot")
    if files_x86:
        roots.extend(
            (
                Path(files_x86) / "Godot",
                Path(files_x86) / "Steam" / "steamapps" / "common" / "Godot Engine",
            )
        )
    candidates: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in ("Godot_v*_win64.exe", "Godot_v*_x86_64.exe"):
            try:
                candidates.extend(sorted(root.glob(pattern), reverse=True))
            except OSError:
                continue
    return candidates


def _working_directory(sandbox: PathSandbox, payload: Mapping[str, Any]) -> Path:
    raw = payload.get("cwd")
    if raw is None or not str(raw).strip():
        return sandbox.root
    target = sandbox.resolve(str(raw))
    if not target.is_dir():
        raise SandboxViolation(f"工作目录不存在: {raw}")
    return target


def _timeout_seconds(context: ToolDispatchContext) -> float:
    requested = context.input.get("timeout_seconds")
    value = DEFAULT_COMMAND_TIMEOUT_SECONDS
    if isinstance(requested, int | float) and not isinstance(requested, bool):
        value = max(1.0, min(float(requested), MAX_COMMAND_TIMEOUT_SECONDS))
    return min(value, max(1.0, float(context.timeout_seconds)))


def _truncate(raw: bytes) -> tuple[str, bool]:
    truncated = len(raw) > MAX_OUTPUT_BYTES
    return raw[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace"), truncated


def _failed(code: str, message: str) -> AdapterResult:
    return AdapterResult(status=EXECUTION_FAILED, error_code=code, error_message=message[:512])


async def _terminate(process: asyncio.subprocess.Process, *, wait_seconds: float = 5.0) -> None:
    """尽力终止子进程并限时等待；终止成功不代表外部副作用已回滚。"""

    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            return
    try:
        await asyncio.wait_for(process.wait(), timeout=wait_seconds)
    except TimeoutError, ProcessLookupError:
        return
