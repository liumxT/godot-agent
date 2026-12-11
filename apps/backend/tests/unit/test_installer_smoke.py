"""E13-B11：Windows 安装器冒烟脚本的纯逻辑校验。

只覆盖可在任意平台断言的命令行拼装、卸载器查找与布局断言；
真实静默安装/健康检查由 CI 的 Windows job 执行。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SMOKE_PATH = REPO_ROOT / "scripts" / "release" / "installer_smoke.py"


def _load_smoke() -> ModuleType:
    spec = importlib.util.spec_from_file_location("installer_smoke_b11", SMOKE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def smoke() -> ModuleType:
    return _load_smoke()


def test_silent_install_command_targets_temp_dir(smoke: ModuleType, tmp_path: Path) -> None:
    command = smoke.silent_install_command(tmp_path / "Setup.exe", tmp_path / "app")

    assert command[0].endswith("Setup.exe")
    assert "/VERYSILENT" in command
    assert "/SUPPRESSMSGBOXES" in command
    assert f"/DIR={tmp_path / 'app'}" in command


def test_silent_uninstall_command(smoke: ModuleType, tmp_path: Path) -> None:
    command = smoke.silent_uninstall_command(tmp_path / "unins000.exe")

    assert command[0].endswith("unins000.exe")
    assert "/VERYSILENT" in command
    assert "/NORESTART" in command


def test_find_uninstaller(smoke: ModuleType, tmp_path: Path) -> None:
    assert smoke.find_uninstaller(tmp_path) is None
    (tmp_path / "unins000.exe").write_text("", encoding="utf-8")
    (tmp_path / "unins001.exe").write_text("", encoding="utf-8")

    assert smoke.find_uninstaller(tmp_path) == tmp_path / "unins000.exe"


def test_layout_requires_nested_documentation(smoke: ModuleType, tmp_path: Path) -> None:
    for relative in smoke.EXPECTED_LAYOUT:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    layout = smoke.verify_layout(tmp_path)

    assert set(layout.values()) == {"ok"}
    # 文档必须按 docs/ 原层级安装，平铺会导致文档内相对链接失效
    assert "documentation/05-product/user-guide.md" in layout


def test_layout_missing_file_raises(smoke: ModuleType, tmp_path: Path) -> None:
    for relative in smoke.EXPECTED_LAYOUT:
        if relative == "documentation/05-product/user-guide.md":
            continue
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    with pytest.raises(AssertionError) as error:
        smoke.verify_layout(tmp_path)
    assert "documentation/05-product/user-guide.md" in str(error.value)
