#!/usr/bin/env python3
"""Windows 安装器冒烟检查（E13-B11）。

按真实用户路径验证安装包：静默安装 → 文件布局 → 数据库迁移 → 启动脚本健康检查
→ 静默卸载并确认用户数据保留。所有数据目录被重定向到临时 ``LOCALAPPDATA``，
不会污染本机真实用户数据。

用法（Windows，仓库根目录）::

    python scripts/release/installer_smoke.py \
        --installer release/installers/windows/GodotAIAgent-Setup-1.0.0.exe

退出码：``0`` 全部通过；``1`` 任一步骤失败（证据仍会写入）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Start-Backend.cmd 固定端口；健康检查必须命中该端口上的本产品进程。
HEALTH_PORT = 8877
HEALTH_TIMEOUT = 90.0
UNINSTALL_TIMEOUT = 120.0
BACKEND_IMAGE = "godot-ai-backend.exe"

# 安装布局断言：文档必须按 docs/ 原层级安装，否则文档内相对链接会失效。
EXPECTED_LAYOUT = (
    "backend/godot-ai-backend.exe",
    "Start-Backend.cmd",
    "Import-Plugin.cmd",
    "tools/import-plugin.ps1",
    "godot_plugin/addons/godot_ai_agent/plugin.cfg",
    "documentation/05-product/user-guide.md",
    "documentation/07-operations/runbooks.md",
    "documentation/dev-reports/E12.md",
)


@dataclass
class SmokeResult:
    status: str = "FAIL"
    installer: str = ""
    installer_sha256: str = ""
    installer_size_bytes: int = 0
    install_dir: str = ""
    install_exit: int | None = None
    layout: dict[str, str] = field(default_factory=dict)
    migration_revision: str = ""
    database_created: bool = False
    health: dict[str, object] = field(default_factory=dict)
    data_preserved: bool = False
    install_dir_removed: bool = False
    uninstall_exit: int | None = None
    error: str = ""
    commit: str = ""
    generated_at: str = ""

    def as_dict(self) -> dict[str, object]:
        return self.__dict__ | {}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _commit_sha() -> str:
    for key in ("GITHUB_SHA", "CI_COMMIT_SHA", "GIT_COMMIT"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    git = shutil.which("git")
    if git:
        completed = subprocess.run(
            [git, "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    return "unknown"


def silent_install_command(installer: Path, install_dir: Path) -> list[str]:
    return [
        str(installer),
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        f"/DIR={install_dir}",
    ]


def silent_uninstall_command(uninstaller: Path) -> list[str]:
    return [str(uninstaller), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]


def find_uninstaller(install_dir: Path) -> Path | None:
    candidates = sorted(install_dir.glob("unins*.exe"))
    return candidates[0] if candidates else None


def verify_layout(install_dir: Path) -> dict[str, str]:
    layout = {
        item: "ok" if (install_dir / item).exists() else "missing" for item in EXPECTED_LAYOUT
    }
    missing = [name for name, state in layout.items() if state != "ok"]
    if missing:
        raise AssertionError("安装布局缺少: " + ", ".join(missing))
    return layout


def _sandbox_env(localappdata: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(localappdata)
    return env


def _run(
    command: list[str], env: dict[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def migrate_via_launcher(install_dir: Path, localappdata: Path) -> tuple[str, bool]:
    """通过安装目录的启动脚本执行 ``--migrate``，验证打包产物能找到迁移脚本。"""

    env = _sandbox_env(localappdata)
    completed = _run(
        ["cmd", "/c", str(install_dir / "Start-Backend.cmd"), "--migrate"],
        env,
        timeout=180,
    )
    output = (completed.stdout + completed.stderr).strip()
    if completed.returncode != 0:
        raise AssertionError(f"迁移失败（退出码 {completed.returncode}）:\n{output[-2000:]}")
    try:
        payload = json.loads(output.splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise AssertionError(f"迁移输出无法解析: {output[-1000:]}") from exc

    database = localappdata / "GodotAIAgent" / "data" / "godot_ai_agent.db"
    if not database.is_file():
        raise AssertionError(f"迁移未创建数据库: {database}")
    connection = sqlite3.connect(database)
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        connection.close()
    missing = {"alembic_version", "runtime_metadata"} - tables
    if missing:
        raise AssertionError(f"迁移后缺少表: {sorted(missing)}")
    return str(payload.get("to_revision", "")), True


def _stop_tree(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        capture_output=True,
        check=False,
    )
    time.sleep(1.0)


def health_via_launcher(install_dir: Path, localappdata: Path) -> dict[str, object]:
    """启动安装目录的 Start-Backend.cmd，轮询 /health 并校验是本产品进程。"""

    log_path = localappdata / "installer-smoke-backend.log"
    env = _sandbox_env(localappdata)
    with log_path.open("w", encoding="utf-8", errors="replace") as handle:
        process = subprocess.Popen(
            ["cmd", "/c", str(install_dir / "Start-Backend.cmd")],
            cwd=ROOT,
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
        url = f"http://127.0.0.1:{HEALTH_PORT}/health"
        started = time.perf_counter()
        try:
            deadline = started + HEALTH_TIMEOUT
            while time.perf_counter() < deadline:
                if process.poll() is not None:
                    handle.flush()
                    raise AssertionError(
                        "后端提前退出（退出码 "
                        f"{process.returncode}）:\n{log_path.read_text(encoding='utf-8')[-2000:]}"
                    )
                try:
                    with urllib.request.urlopen(url, timeout=3) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                except urllib.error.URLError, ConnectionError, TimeoutError, OSError:
                    time.sleep(0.3)
                    continue
                service = str(payload.get("service", "")).lower()
                if "godot" not in service:
                    raise AssertionError(f"/health 不是本产品进程: {payload}")
                if payload.get("status") not in {"ok", "HEALTHY"}:
                    raise AssertionError(f"/health 状态异常: {payload}")
                return {
                    "payload": payload,
                    "startup_ms": int((time.perf_counter() - started) * 1000),
                    "url": url,
                }
            raise AssertionError(f"健康检查超时（{HEALTH_TIMEOUT}s）: {log_path}")
        finally:
            _stop_tree(process.pid)
            handle.close()


def _wait_removed(path: Path, timeout: float = 30.0) -> bool:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if not path.exists():
            return True
        time.sleep(0.5)
    return not path.exists()


def run_smoke(installer: Path, keep_install_dir: bool = False) -> SmokeResult:
    result = SmokeResult(installer=str(installer))
    result.installer_sha256 = _sha256(installer)
    result.installer_size_bytes = installer.stat().st_size

    workdir = Path(tempfile.mkdtemp(prefix="godot-ai-installer-smoke-"))
    install_dir = workdir / "app"
    localappdata = workdir / "localappdata"
    localappdata.mkdir(parents=True, exist_ok=True)
    result.install_dir = str(install_dir)

    installed = False
    try:
        install = _run(
            silent_install_command(installer, install_dir), os.environ.copy(), timeout=300
        )
        result.install_exit = install.returncode
        if install.returncode != 0:
            raise AssertionError(f"静默安装失败（退出码 {install.returncode}）")
        if not install_dir.is_dir():
            raise AssertionError(f"安装目录未创建: {install_dir}")
        installed = True

        result.layout = verify_layout(install_dir)
        revision, created = migrate_via_launcher(install_dir, localappdata)
        result.migration_revision = revision
        result.database_created = created
        result.health = health_via_launcher(install_dir, localappdata)

        # 模拟用户数据：卸载必须保留，安装目录必须清理。
        marker = localappdata / "GodotAIAgent" / "data" / "installer-smoke.marker"
        marker.write_text("keep-on-uninstall\n", encoding="utf-8")

        uninstaller = find_uninstaller(install_dir)
        if uninstaller is None:
            raise AssertionError(f"未找到卸载程序: {install_dir}")
        # 安装器自身也会结束残留进程；这里再兜底一次，避免文件占用导致卸载不完整。
        subprocess.run(["taskkill", "/F", "/IM", BACKEND_IMAGE], capture_output=True, check=False)
        uninstall = _run(
            silent_uninstall_command(uninstaller), os.environ.copy(), timeout=UNINSTALL_TIMEOUT
        )
        result.uninstall_exit = uninstall.returncode
        if uninstall.returncode != 0:
            raise AssertionError(f"静默卸载失败（退出码 {uninstall.returncode}）")

        result.install_dir_removed = _wait_removed(install_dir)
        result.data_preserved = marker.is_file() and marker.read_text(encoding="utf-8") == (
            "keep-on-uninstall\n"
        )
        if not result.install_dir_removed:
            raise AssertionError(f"卸载后安装目录仍存在: {install_dir}")
        if not result.data_preserved:
            raise AssertionError(f"卸载删除了用户数据: {marker}")
        result.status = "PASS"
    except Exception as exc:  # noqa: BLE001 - 冒烟任意失败都要落盘证据
        result.status = "FAIL"
        result.error = str(exc)
        if installed and not keep_install_dir:
            uninstaller = find_uninstaller(install_dir)
            if uninstaller is not None:
                _run(
                    silent_uninstall_command(uninstaller),
                    os.environ.copy(),
                    timeout=UNINSTALL_TIMEOUT,
                )
        if not keep_install_dir:
            shutil.rmtree(workdir, ignore_errors=True)
    else:
        if not keep_install_dir:
            shutil.rmtree(workdir, ignore_errors=True)

    result.commit = _commit_sha()
    result.generated_at = time.strftime("%Y-%m-%d %H:%M:%S")
    return result


def write_report(result: SmokeResult, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(result.as_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    # Windows CI 控制台默认 cp1252，中文日志会触发 UnicodeEncodeError。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Windows 安装器静默安装/健康检查/卸载冒烟")
    parser.add_argument("--installer", type=Path, required=True, help="安装器 exe 路径")
    parser.add_argument(
        "--report",
        type=Path,
        default=ROOT / "artifacts" / "installer-smoke.json",
        help="证据 JSON 路径",
    )
    parser.add_argument(
        "--keep-install-dir",
        action="store_true",
        help="失败时保留安装目录与日志，便于本机排查（CI 不要使用）",
    )
    args = parser.parse_args(argv)

    installer = args.installer.resolve()
    if not installer.is_file():
        parser.error(f"安装器不存在: {installer}")
    if os.name != "nt":
        parser.error("安装器冒烟仅支持 Windows")

    result = run_smoke(installer, keep_install_dir=args.keep_install_dir)
    write_report(result, args.report)

    if result.status == "PASS":
        health = result.health.get("payload", {})
        print(
            f"[PASS] 安装器冒烟: 静默安装 {result.install_exit}，"
            f"迁移 {result.migration_revision}，健康检查 {health.get('status')}，"
            f"卸载 {result.uninstall_exit} 且保留用户数据",
            flush=True,
        )
    else:
        print(f"[FAIL] 安装器冒烟: {result.error}", flush=True)
    print(f"证据: {args.report}", flush=True)
    return 0 if result.status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
