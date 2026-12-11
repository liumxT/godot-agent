#!/usr/bin/env python3
"""Godot 探针门禁（E13-B10）。

Godot 侧探针会输出用例计数，本模块统一解析并断言：

- 汇总行存在（无法证明用例真的执行过即失败）；
- 通过数等于总数；
- 用例总数不低于下限（用例被删或未被发现时不得“假通过”）。

CI 用法（`godot` job，需先设置 ``GODOT_BIN``）：

    python3 scripts/testing/godot_probe.py --probe contract
    python3 scripts/testing/godot_probe.py --probe e3

每次运行都会写入 ``artifacts/godot-probe-<probe>.json`` 证据，包含提交 SHA、
命令、退出码与用例计数。``check_all.py`` 复用同一套判定，保证本地与 CI 同源。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GODOT_PROJECT = ROOT / "apps" / "godot-plugin"

_CONTRACT_SUMMARY = re.compile(r"^contract samples: (\d+)/(\d+) passed$", re.MULTILINE)
_E3_SUMMARY = re.compile(r"^godot tests: (\d+)/(\d+) passed$", re.MULTILINE)


@dataclass(frozen=True)
class ProbeSpec:
    flag: str
    label: str
    pattern: re.Pattern[str]
    min_cases: int
    quit_after: int


# 用例数下限取当前实际数量：删除/漏发现用例会让门禁失败，而不是安静地“全通过”。
PROBES: dict[str, ProbeSpec] = {
    "contract": ProbeSpec("--contract-test", "契约样例", _CONTRACT_SUMMARY, 50, 600),
    "e3": ProbeSpec("--e3-test", "E3 用例", _E3_SUMMARY, 102, 6000),
}


@dataclass
class ProbeOutcome:
    probe: str
    status: str
    exit_code: int
    minimum: int
    passed: int | None = None
    total: int | None = None
    command: list[str] = field(default_factory=list)
    detail: str = ""
    output_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "PASS"

    def log_text(self) -> str:
        """失败时附带输出末尾，便于在 CI 日志里定位原因。"""

        if self.ok or not self.output_tail:
            return self.detail
        return f"{self.detail}\n{self.output_tail}"


def parse_summary(probe: str, output: str) -> tuple[int, int] | None:
    """提取探针汇总行，返回 (passed, total)；无汇总行返回 None。"""

    matches = PROBES[probe].pattern.findall(output)
    if not matches:
        return None
    passed, total = matches[-1]
    return int(passed), int(total)


def evaluate(
    probe: str, exit_code: int, output: str, minimum: int | None = None
) -> ProbeOutcome:
    """按汇总行判定探针结果，不启动进程，便于单元测试。"""

    spec = PROBES[probe]
    minimum = spec.min_cases if minimum is None else minimum
    tail = output[-2000:]
    summary = parse_summary(probe, output)
    if summary is None:
        return ProbeOutcome(
            probe,
            "FAIL",
            exit_code,
            minimum,
            detail=f"{spec.label}缺少汇总行（未执行到测试或运行器异常退出）",
            output_tail=tail,
        )
    passed, total = summary
    if total < minimum:
        return ProbeOutcome(
            probe,
            "FAIL",
            exit_code,
            minimum,
            passed,
            total,
            detail=f"{spec.label}用例数不足：{total} < 下限 {minimum}",
            output_tail=tail,
        )
    if passed != total:
        failures = [line.strip() for line in output.splitlines() if "[FAIL]" in line][-10:]
        detail = f"{spec.label}未全部通过：{passed}/{total} passed"
        if failures:
            detail += "\n" + "\n".join(failures)
        return ProbeOutcome(
            probe, "FAIL", exit_code, minimum, passed, total, detail=detail, output_tail=tail
        )
    # Windows 上编辑器设置文件偶发写盘失败会让 Godot 退出码非 0，
    # 只要摘要显示全部通过就按摘要判定，避免误报。
    note = "" if exit_code == 0 else f"（Godot 退出码 {exit_code}，按测试摘要判定）"
    return ProbeOutcome(
        probe,
        "PASS",
        exit_code,
        minimum,
        passed,
        total,
        detail=f"{spec.label}: {passed}/{total} passed{note}",
    )


def godot_env(name: str) -> dict[str, str]:
    """为 Godot 编辑器提供隔离的配置与用户数据目录。

    多个 Godot 实例共用全局编辑器设置（Windows 的 APPDATA、Linux 的 XDG）
    时会争用 editor_settings 与 user:// 文件，导致设置写盘失败、凭证读写失败。
    每个探针使用独立目录，既避免争用，也不会污染开发者本机的真实设置。
    """

    config_root = ROOT / "artifacts" / "godot-config" / name
    config_root.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["APPDATA"] = str(config_root)
    env["XDG_CONFIG_HOME"] = str(config_root / "config")
    env["XDG_DATA_HOME"] = str(config_root / "data")
    return env


def commit_sha() -> str:
    """返回当前提交 SHA：优先 CI 注入，其次 git，最后 unknown。"""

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


def run_probe(
    probe: str,
    binary: str,
    *,
    project: Path = GODOT_PROJECT,
    env: dict[str, str] | None = None,
    minimum: int | None = None,
    timeout: int = 900,
) -> ProbeOutcome:
    """执行探针并判定结果；进程启动失败也返回 FAIL 结果而不是抛异常。"""

    spec = PROBES[probe]
    command = [
        binary,
        "--headless",
        "--path",
        str(project),
        "--editor",
        "--quit-after",
        str(spec.quit_after),
        "--",
        spec.flag,
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ProbeOutcome(
            probe,
            "FAIL",
            -1,
            spec.min_cases if minimum is None else minimum,
            command=command,
            detail=f"{spec.label}执行失败：{exc}",
        )
    output = (completed.stdout + completed.stderr).strip()
    outcome = evaluate(probe, completed.returncode, output, minimum)
    outcome.command = command
    return outcome


def _write_evidence(path: Path, probe: str, outcome: ProbeOutcome) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(outcome)
    payload.update(
        {
            "commit": commit_sha(),
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Godot 探针门禁（用例计数断言 + SHA 绑定证据）")
    parser.add_argument("--probe", choices=sorted(PROBES), required=True)
    parser.add_argument("--godot", help="Godot 可执行文件，默认取 GODOT_BIN 或 PATH 中的 godot")
    parser.add_argument("--min-cases", type=int, default=None, help="用例总数下限，默认按探针设定")
    parser.add_argument("--project", type=Path, default=GODOT_PROJECT)
    parser.add_argument("--report", type=Path, default=None, help="证据 JSON 路径")
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args(argv)

    report = args.report or ROOT / "artifacts" / f"godot-probe-{args.probe}.json"
    binary = (
        args.godot
        or os.environ.get("GODOT_BIN")
        or shutil.which("godot")
        or shutil.which("godot4")
    )
    if binary and Path(binary).exists():
        outcome = run_probe(
            args.probe,
            binary,
            project=args.project,
            env=godot_env(args.probe),
            minimum=args.min_cases,
            timeout=args.timeout,
        )
    else:
        spec = PROBES[args.probe]
        outcome = ProbeOutcome(
            args.probe,
            "FAIL",
            -1,
            spec.min_cases if args.min_cases is None else args.min_cases,
            detail=(
                "未找到 Godot 可执行文件："
                f"GODOT_BIN={os.environ.get('GODOT_BIN') or '未设置'}，PATH 中也没有 godot/godot4"
            ),
        )
    _write_evidence(report, args.probe, outcome)
    print(f"[{outcome.status}] {outcome.detail}", flush=True)
    if not outcome.ok and outcome.output_tail:
        print(outcome.output_tail, flush=True)
    print(f"证据: {report}", flush=True)
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
