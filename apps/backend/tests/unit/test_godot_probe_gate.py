"""E13-B10：Godot 探针门禁必须断言用例计数，并把结果与提交 SHA 绑定。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
PROBE_PATH = REPO_ROOT / "scripts" / "testing" / "godot_probe.py"


def _load_probe() -> ModuleType:
    spec = importlib.util.spec_from_file_location("godot_probe_b10", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def probe(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = _load_probe()
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    monkeypatch.delenv("CI_COMMIT_SHA", raising=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    return module


def test_contract_all_passed(probe: ModuleType) -> None:
    outcome = probe.evaluate("contract", 0, "contract samples: 50/50 passed")

    assert outcome.ok
    assert (outcome.passed, outcome.total) == (50, 50)


def test_contract_missing_summary_fails(probe: ModuleType) -> None:
    outcome = probe.evaluate("contract", 0, "Godot Engine v4.5.1")

    assert not outcome.ok
    assert "缺少汇总行" in outcome.detail


def test_contract_below_minimum_fails(probe: ModuleType) -> None:
    outcome = probe.evaluate("contract", 0, "contract samples: 11/11 passed")

    assert not outcome.ok
    assert "用例数不足" in outcome.detail


def test_contract_partial_failure_fails(probe: ModuleType) -> None:
    output = "contract samples: 49/50 passed\n[FAIL] chat.request expected valid=True"
    outcome = probe.evaluate("contract", 1, output)

    assert not outcome.ok
    assert "49/50" in outcome.detail
    assert "[FAIL]" in outcome.detail


def test_e3_all_passed(probe: ModuleType) -> None:
    outcome = probe.evaluate("e3", 0, "godot tests: 102/102 passed")

    assert outcome.ok
    assert (outcome.passed, outcome.total) == (102, 102)


def test_e3_below_minimum_fails(probe: ModuleType) -> None:
    outcome = probe.evaluate("e3", 0, "godot tests: 80/80 passed")

    assert not outcome.ok
    assert "用例数不足" in outcome.detail


def test_e3_zero_cases_fails(probe: ModuleType) -> None:
    outcome = probe.evaluate("e3", 0, "godot tests: 0/0 passed")

    assert not outcome.ok


def test_nonzero_exit_with_full_summary_is_pass(probe: ModuleType) -> None:
    # Windows 上编辑器设置写盘失败会让退出码非 0，但摘要完整时按摘要判定。
    outcome = probe.evaluate("e3", 1, "godot tests: 102/102 passed")

    assert outcome.ok
    assert "退出码 1" in outcome.detail


def test_evidence_is_bound_to_commit(
    probe: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GITHUB_SHA", "abc123def456")
    outcome = probe.evaluate("contract", 0, "contract samples: 50/50 passed")
    report = tmp_path / "godot-probe-contract.json"

    probe._write_evidence(report, "contract", outcome)

    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["commit"] == "abc123def456"
    assert payload["probe"] == "contract"
    assert payload["status"] == "PASS"
    assert (payload["passed"], payload["total"], payload["minimum"]) == (50, 50, 50)
    assert payload["generated_at"]
