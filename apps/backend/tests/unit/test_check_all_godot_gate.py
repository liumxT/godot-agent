"""E13-B09：check_all.py 的 Godot 阶段在 CI 中必须执行，不允许 SKIP。

CI 通过 ``CHECK_ALL_REQUIRE_GODOT=1`` 开启严格模式：找不到 Godot 时阶段必须
FAIL 而不是 SKIP；本地未设置该变量时保持原有 SKIP 行为。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
CHECK_ALL_PATH = REPO_ROOT / "scripts" / "testing" / "check_all.py"


def _load_check_all() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_all_b09", CHECK_ALL_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass 处理字符串注解时需要从 sys.modules 找到所属模块。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def check_all(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = _load_check_all()
    monkeypatch.delenv("GODOT_BIN", raising=False)
    monkeypatch.delenv("CHECK_ALL_REQUIRE_GODOT", raising=False)
    # 隔离开发机 PATH 中的 godot，模拟 CI 未注入二进制的情形。
    monkeypatch.setattr(module.shutil, "which", lambda _name: None)
    return module


def test_configured_godot_binary_is_used(
    check_all: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    binary = tmp_path / "Godot_v4.5.1-stable_linux.x86_64"
    binary.write_text("", encoding="utf-8")
    monkeypatch.setenv("GODOT_BIN", str(binary))

    assert check_all._godot_binary() == str(binary)


def test_local_without_godot_keeps_skip(check_all: ModuleType) -> None:
    assert check_all._godot_binary() is None
    assert check_all.stage_godot().startswith("SKIP")
    assert check_all.stage_godot_bridge().startswith("SKIP")


def test_ci_without_godot_fails_instead_of_skip(
    check_all: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHECK_ALL_REQUIRE_GODOT", "1")

    with pytest.raises(AssertionError) as plugin_error:
        check_all.stage_godot()
    assert "GODOT_BIN" in str(plugin_error.value)

    with pytest.raises(AssertionError) as bridge_error:
        check_all.stage_godot_bridge()
    assert "GODOT_BIN" in str(bridge_error.value)


def test_ci_with_invalid_configured_path_reports_path(
    check_all: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "missing-godot"
    monkeypatch.setenv("CHECK_ALL_REQUIRE_GODOT", "1")
    monkeypatch.setenv("GODOT_BIN", str(missing))

    with pytest.raises(AssertionError) as error:
        check_all._godot_binary()
    assert str(missing) in str(error.value)


def test_report_is_bound_to_commit(
    check_all: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GITHUB_SHA", "deadbeefcafe")
    results = [check_all.StageResult("Godot Plugin", "PASS", "契约样例: 50/50 passed", 12)]
    report = tmp_path / "ci-report.md"

    check_all._write_report(results, report)

    assert "deadbeefcafe" in report.read_text(encoding="utf-8")
    payload = json.loads(report.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["commit"] == "deadbeefcafe"
    assert payload["stages"][0]["name"] == "Godot Plugin"
