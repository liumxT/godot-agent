"""路径逃逸防护（B-07）。

覆盖工具沙箱与资产存储两条路径入口：绝对路径、盘符、UNC、``..``、
隐藏目录、符号链接逃逸与敏感文件都必须拒绝，且越界写入不得落盘。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from core.errors import AssetPathInvalid, AssetStorageError
from modules.asset_pipeline.storage import AssetStorage, normalize_relative_path
from modules.tool.sandbox import PathSandbox, SandboxViolation

_ESCAPE_INPUTS = (
    "/etc/passwd",
    "C:\\Windows\\win.ini",
    "\\\\server\\share\\payload.txt",
    "..",
    "../outside.txt",
    "scenes/../../outside.txt",
    "..\\outside.txt",
    "res://../outside.txt",
)


def test_sandbox_accepts_project_relative_paths(tmp_path: Path) -> None:
    root = tmp_path / "game"
    root.mkdir()
    sandbox = PathSandbox(root)

    assert sandbox.resolve("scenes/boss.tscn") == (root / "scenes" / "boss.tscn").resolve()
    assert sandbox.resolve("res://scenes/boss.tscn") == (root / "scenes" / "boss.tscn").resolve()
    assert sandbox.resolve(".") == root.resolve()


@pytest.mark.parametrize("raw", _ESCAPE_INPUTS)
def test_sandbox_rejects_escaping_paths(tmp_path: Path, raw: str) -> None:
    root = tmp_path / "game"
    root.mkdir()

    with pytest.raises(SandboxViolation):
        PathSandbox(root).resolve(raw)


def test_sandbox_rejects_user_dir_hidden_and_sensitive_paths(tmp_path: Path) -> None:
    root = tmp_path / "game"
    root.mkdir()
    sandbox = PathSandbox(root)

    for raw in ("user://save.dat", ".git/config", "secrets/client_secret.txt"):
        with pytest.raises(SandboxViolation):
            sandbox.resolve(raw)

    with pytest.raises(SandboxViolation):
        sandbox.resolve("project.godot")
    # 仅用于读取前授权判定时才允许跳过敏感检查。
    assert sandbox.resolve("project.godot", check_sensitive=False) == (root / "project.godot")


def test_sandbox_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "game"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    link = root / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("当前平台不允许创建符号链接")

    with pytest.raises(SandboxViolation):
        PathSandbox(root).resolve("link/secret.txt")


@pytest.mark.parametrize(
    "raw",
    (
        "",
        "   ",
        "/abs/path.png",
        "C:/abs/path.png",
        "\\\\server\\share\\path.png",
        "..",
        "hero/../../escape.png",
        "hero//idle.png",
        " ../escape.png",
        "CON.txt",
        "lpt1.asset",
        "hero/inva|lid.png",
    ),
)
def test_asset_normalize_rejects_unsafe_paths(raw: str) -> None:
    with pytest.raises(AssetPathInvalid):
        normalize_relative_path(raw)


def test_asset_normalize_accepts_nested_paths() -> None:
    assert normalize_relative_path("hero/idle_01.png") == "hero/idle_01.png"
    assert normalize_relative_path(r"hero\idle_01.png") == "hero/idle_01.png"


def test_asset_storage_rejects_invalid_project_id(tmp_path: Path) -> None:
    storage = AssetStorage(tmp_path / "assets")

    for project_id in ("../escape", "bad/id", "", "a" * 65):
        with pytest.raises(AssetPathInvalid):
            storage.project_dir(project_id)


def test_asset_storage_never_writes_outside_root(tmp_path: Path) -> None:
    storage = AssetStorage(tmp_path / "assets")
    outside = tmp_path / "outside.txt"

    for relative in ("../outside.txt", "hero/../../outside.txt", "/absolute.txt"):
        with pytest.raises(AssetPathInvalid):
            storage.write_bytes("proj_ok", "source", relative, b"payload")

    assert not outside.exists()


def test_asset_storage_roundtrip_and_no_silent_overwrite(tmp_path: Path) -> None:
    storage = AssetStorage(tmp_path / "assets", max_file_bytes=8)

    written = storage.write_bytes("proj_ok", "source", "hero/idle.png", b"12345678")
    assert written["relative_path"] == "hero/idle.png"
    assert storage.read_bytes("proj_ok", "source", "hero/idle.png") == b"12345678"

    with pytest.raises(AssetPathInvalid):
        storage.write_bytes("proj_ok", "source", "hero/idle.png", b"new")
    with pytest.raises(AssetStorageError):
        storage.write_bytes("proj_ok", "source", "hero/big.png", b"123456789")
