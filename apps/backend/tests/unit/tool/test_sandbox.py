"""路径沙箱单元测试（P4）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from modules.tool.sandbox import PathSandbox, SandboxViolation, normalize_program


def test_resolve_accepts_project_relative_and_res_paths(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    target = tmp_path / "src" / "player.gd"
    target.write_text("extends Node\n", encoding="utf-8")
    sandbox = PathSandbox(tmp_path)

    assert sandbox.resolve("res://src/player.gd") == target.resolve()
    assert sandbox.resolve("src/player.gd") == target.resolve()
    assert sandbox.resolve(".") == tmp_path.resolve()
    assert sandbox.relative(target) == "src/player.gd"


@pytest.mark.parametrize(
    "raw",
    ["../outside.txt", "src/../../outside.txt", "user://save.dat", ".godot/cache.bin"],
)
def test_resolve_rejects_escape_user_and_hidden_paths(tmp_path: Path, raw: str) -> None:
    sandbox = PathSandbox(tmp_path)
    with pytest.raises(SandboxViolation):
        sandbox.resolve(raw)


def test_resolve_rejects_absolute_paths(tmp_path: Path) -> None:
    sandbox = PathSandbox(tmp_path)
    with pytest.raises(SandboxViolation):
        sandbox.resolve(str(tmp_path / "notes.txt"))
    with pytest.raises(SandboxViolation):
        sandbox.resolve("/etc/passwd")


def test_sensitive_file_is_rejected_but_can_be_inspected(tmp_path: Path) -> None:
    (tmp_path / "credentials.json").write_text("{}", encoding="utf-8")
    sandbox = PathSandbox(tmp_path)

    with pytest.raises(SandboxViolation) as exc:
        sandbox.resolve("credentials.json")
    assert "敏感" in str(exc.value)

    resolved = sandbox.resolve("credentials.json", check_sensitive=False)
    assert resolved.name == "credentials.json"
    assert sandbox.sensitive_reason("credentials.json")
    assert sandbox.is_sensitive("credentials.json")


def test_symlink_escape_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"outside_{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError, NotImplementedError:  # pragma: no cover - 权限不足时跳过
        pytest.skip("当前环境不允许创建符号链接")

    sandbox = PathSandbox(tmp_path)
    with pytest.raises(SandboxViolation):
        sandbox.resolve("link/secret.txt")


def test_normalize_program_uses_basename_without_exe_suffix() -> None:
    assert normalize_program(r"C:\tools\Git.EXE") == "git"
    assert normalize_program("godot") == "godot"
    assert normalize_program("/usr/bin/git") == "git"
