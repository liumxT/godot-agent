#!/usr/bin/env python3
"""E13-B13：长稳与可靠性观测。

在真实应用生命周期（``create_app`` + ``lifespan``）下持续运行，周期性采样：

- 进程内存（Windows 工作集 / Linux VmRSS）；
- 进程句柄数（Windows ``GetProcessHandleCount`` / Linux ``/proc/self/fd``）；
- asyncio 任务数、线程数、受管后台任务与裸任务；
- 健康检查聚合（含数据库完整性与迁移头）；
- Outbox / Inbox 事件积压与已发布增长；
- 数据库、WAL、SHM 文件大小；
- Bridge 指标与工作负载累计。

同时按可配置频率写入探测事件（``stability.probe``），经真实
Outbox → Dispatcher → Inbox 路径消费，形成持续读写负载。运行结束优雅关闭，
读取 ``ShutdownReport``，最后输出 PASS / WARN / FAIL 判定。

用法（在 Backend 虚拟环境中运行）::

    cd apps/backend
    # 冒烟（缩短时长，仅用于取证，不能替代 24h 结论）
    .\\.venv\\Scripts\\python.exe ..\\..\\scripts\\testing\\long_run_stability.py ^
        --duration-seconds 120 --sample-interval 5

    # 24h 长稳（默认）
    .\\.venv\\Scripts\\python.exe ..\\..\\scripts\\testing\\long_run_stability.py

默认时长 24h（86400 s），每 60 s 采样一次，每 5 s 写入 2 条探测事件。
结果写入 ``artifacts/long-run-stability.json``；退出码 0 = PASS/WARN，
1 = FAIL。脚本不修改生产代码，也不会把缩短运行报告成 24h。
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import importlib.metadata
import json
import os
import platform
import shutil
import sqlite3
import statistics
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "apps" / "backend"
OUTPUT = ROOT / "artifacts" / "long-run-stability.json"
WORK = ROOT / "artifacts" / "long-run-work"
sys.path.insert(0, str(BACKEND / "src"))

from bootstrap.application import create_app
from config.settings import Settings, load_settings
from core.events.model import Event
from core.events.registry import EventRegistry
from core.tasks import BackgroundTaskManager, unmanaged_task_names
from infrastructure.database.engine import sqlite_database_path
from infrastructure.database.service import DatabaseService
from infrastructure.database.transaction import transaction
from infrastructure.events.dispatcher import EventDispatcher
from infrastructure.events.inbox import InboxRepository
from infrastructure.events.outbox import OutboxRepository
from modules.bridge_metrics import BridgeMetrics

PROBE_EVENT_TYPE = "stability.probe"
PROBE_CONSUMER_ID = "stability-probe"
MIB = 1024 * 1024
PACKAGES = ("fastapi", "sqlalchemy", "alembic", "aiosqlite", "pydantic", "pydantic-settings")

# 稳定窗口趋势判定阈值：内存允许 32 MiB 或 25% 的自然增长，
# 句柄与任务数必须收敛，事件积压不得持续堆积。
MEMORY_GROWTH_MIN_BYTES = 32 * MIB
MEMORY_GROWTH_RATIO = 0.25
HANDLE_GROWTH_LIMIT = 50
TASK_GROWTH_LIMIT = 10
BACKLOG_WARN_LIMIT = 100


@dataclass(frozen=True)
class ProcessSnapshot:
    rss_bytes: int | None
    handle_count: int | None
    thread_count: int


@dataclass
class WorkloadCounters:
    ticks: int = 0
    events_written: int = 0
    failures: int = 0
    last_error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "ticks": self.ticks,
            "events_written": self.events_written,
            "failures": self.failures,
            "last_error": self.last_error,
        }


class _ProcessMemoryCounters(ctypes.Structure):
    """Windows ``PROCESS_MEMORY_COUNTERS``（SIZE_T 用 ``c_size_t`` 保证 64 位正确）。"""

    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class ProcessProbe:
    """跨平台读取当前进程内存与句柄数，不引入 psutil 等额外依赖。"""

    def __init__(self) -> None:
        self._windows = sys.platform == "win32"
        self._process_handle: int | None = None
        if not self._windows:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_ProcessMemoryCounters),
            ctypes.c_uint32,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        kernel32.GetProcessHandleCount.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.GetProcessHandleCount.restype = ctypes.c_int
        self._kernel32 = kernel32
        self._psapi = psapi
        self._process_handle = kernel32.GetCurrentProcess()

    def read(self) -> ProcessSnapshot:
        return ProcessSnapshot(
            rss_bytes=self._memory_bytes(),
            handle_count=self._handle_count(),
            thread_count=threading.active_count(),
        )

    def _memory_bytes(self) -> int | None:
        if self._windows:
            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            ok = self._psapi.GetProcessMemoryInfo(
                self._process_handle, ctypes.byref(counters), counters.cb
            )
            return int(counters.WorkingSetSize) if ok else None
        status = Path("/proc/self/status")
        if status.exists():
            for line in status.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
            return None
        try:
            import resource
        except ImportError:
            return None
        usage = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return usage if sys.platform == "darwin" else usage * 1024

    def _handle_count(self) -> int | None:
        if self._windows:
            count = ctypes.c_uint32()
            ok = self._kernel32.GetProcessHandleCount(self._process_handle, ctypes.byref(count))
            return int(count.value) if ok else None
        fd_dir = Path("/proc/self/fd")
        if fd_dir.exists():
            return len(list(fd_dir.iterdir()))
        return None


async def _probe_handler(_event: Event) -> None:
    """探测事件消费者：只证明完整投递链路可达，不做副作用。"""


async def run_workload(
    database: DatabaseService,
    stop_event: asyncio.Event,
    counters: WorkloadCounters,
    *,
    interval: float,
    events_per_tick: int,
) -> None:
    """周期性写 Outbox 事件；异常只计数，不终止长稳进程。"""

    outbox = OutboxRepository()
    tick = 0
    while not stop_event.is_set():
        try:
            async with database.session() as session, transaction(session):
                for seq in range(events_per_tick):
                    await outbox.add(
                        session,
                        Event.create(PROBE_EVENT_TYPE, {"tick": tick, "seq": seq}),
                    )
        except Exception as exc:  # noqa: BLE001 - 长稳脚本必须继续采样
            counters.failures += 1
            counters.last_error = f"{type(exc).__name__}: {exc}"[:300]
        else:
            counters.ticks += 1
            counters.events_written += events_per_tick
        tick += 1
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            continue


def _file_size(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


async def _sample_health(lifecycle, services, errors: list[str]) -> dict[str, object]:
    try:
        from app.health import collect_health

        report = await collect_health(lifecycle, services)
    except Exception as exc:  # noqa: BLE001 - 单次采样失败只记录
        errors.append(f"health: {type(exc).__name__}: {exc}"[:200])
        return {"status": "UNKNOWN", "issues": []}
    issues = [
        {"name": check.name, "status": check.status.value, "detail": check.detail}
        for check in report.checks
        if check.status.value != "HEALTHY"
    ]
    return {"status": report.status.value, "issues": issues}


async def _sample_events(services, errors: list[str]) -> tuple[dict, dict]:
    database = services.try_get("database")
    if not isinstance(database, DatabaseService) or not database.is_initialized:
        return {}, {}
    try:
        async with database.session() as session:
            outbox = await OutboxRepository().counts(session)
            inbox = await InboxRepository().counts(session)
    except Exception as exc:  # noqa: BLE001 - 单次采样失败只记录
        errors.append(f"events: {type(exc).__name__}: {exc}"[:200])
        return {}, {}
    # 计数只返回出现过的状态；补齐为 0 才能对积压变化做稳定比较。
    return (
        {"pending": 0, "publishing": 0, "failed": 0, "published": 0, **outbox},
        {"processed": 0, "failed": 0, **inbox},
    )


async def collect_sample(
    *,
    app,
    probe: ProcessProbe,
    counters: WorkloadCounters,
    index: int,
    started: float,
) -> dict[str, object]:
    services = app.state.services
    lifecycle = app.state.lifecycle
    errors: list[str] = []
    snapshot = probe.read()
    sample: dict[str, object] = {
        "index": index,
        "timestamp": datetime.now(UTC).isoformat(),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "rss_bytes": snapshot.rss_bytes,
        "handle_count": snapshot.handle_count,
        "thread_count": snapshot.thread_count,
        "asyncio_tasks": len(asyncio.all_tasks()),
        "unmanaged_tasks": len(unmanaged_task_names()),
    }

    manager = services.try_get("background_tasks")
    if isinstance(manager, BackgroundTaskManager):
        sample["managed_tasks"] = {
            "active": manager.active_count,
            "names": list(manager.active_task_names),
            "failures": len(manager.failures),
        }
    else:
        sample["managed_tasks"] = {"active": None, "names": [], "failures": None}

    sample["health"] = await _sample_health(lifecycle, services, errors)

    outbox, inbox = await _sample_events(services, errors)
    sample["events"] = {
        "outbox": outbox,
        "inbox": inbox,
        "backlog": int(outbox.get("pending", 0)) + int(outbox.get("failed", 0)),
    }

    dispatcher = services.try_get("event_dispatcher")
    sample["dispatcher_running"] = isinstance(dispatcher, EventDispatcher) and dispatcher.running

    metrics = services.try_get("bridge_metrics")
    sample["bridge"] = metrics.snapshot() if isinstance(metrics, BridgeMetrics) else None

    database_path = sqlite_database_path(app.state.settings.database_url)
    wal_path = database_path.with_name(database_path.name + "-wal") if database_path else None
    shm_path = database_path.with_name(database_path.name + "-shm") if database_path else None
    sample["database"] = {
        "db_bytes": _file_size(database_path),
        "wal_bytes": _file_size(wal_path),
        "shm_bytes": _file_size(shm_path),
    }
    sample["workload"] = counters.to_dict()
    if errors:
        sample["errors"] = errors
    return sample


def environment() -> dict[str, object]:
    packages: dict[str, str] = {}
    for name in PACKAGES:
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = "unknown"
    return {
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "packages": packages,
    }


def _metric(sample: dict[str, object], *keys: str) -> int | None:
    value: object = sample
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value if isinstance(value, int) else None


def _stable_window(
    samples: list[dict[str, object]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """跳过启动预热（前 10%），把剩余样本对半分为起始/结束窗口。"""

    warmup = max(1, len(samples) // 10)
    remaining = samples[warmup:]
    if len(remaining) < 4:
        return [], []
    half = len(remaining) // 2
    return remaining[:half], remaining[-half:]


def _trend(samples: list[dict[str, object]], *keys: str) -> dict[str, object]:
    first_window, last_window = _stable_window(samples)
    first_values = [
        value for value in (_metric(s, *keys) for s in first_window) if value is not None
    ]
    last_values = [value for value in (_metric(s, *keys) for s in last_window) if value is not None]
    first = statistics.median(first_values) if first_values else None
    last = statistics.median(last_values) if last_values else None
    delta = last - first if first is not None and last is not None else None
    ratio = (delta / first) if delta is not None and first else None
    return {"first": first, "last": last, "delta": delta, "ratio": ratio}


def _fmt_mb(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{round(float(value) / MIB, 2)} MB"


def analyze(
    samples: list[dict[str, object]],
    *,
    counters: WorkloadCounters,
    shutdown_report: object | None,
    task_failures: tuple,
) -> tuple[dict[str, object], list[dict[str, object]], str]:
    findings: list[dict[str, object]] = []

    def add(level: str, name: str, detail: str) -> None:
        findings.append({"level": level, "name": name, "detail": detail})

    memory = _trend(samples, "rss_bytes")
    if memory["first"] is None or memory["last"] is None:
        add("WARN", "memory", "内存采样不可用")
    else:
        limit = max(MEMORY_GROWTH_MIN_BYTES, float(memory["first"]) * MEMORY_GROWTH_RATIO)
        level = "PASS" if float(memory["delta"]) <= limit else "WARN"
        add(
            level,
            "memory",
            f"稳定窗口工作集中位数 {_fmt_mb(memory['first'])} → {_fmt_mb(memory['last'])}，"
            f"增长 {_fmt_mb(memory['delta'])}（阈值 {_fmt_mb(limit)}）",
        )

    handles = _trend(samples, "handle_count")
    if handles["first"] is None or handles["last"] is None:
        add("WARN", "handles", "句柄采样不可用")
    else:
        level = "PASS" if float(handles["delta"]) <= HANDLE_GROWTH_LIMIT else "WARN"
        add(
            level,
            "handles",
            f"稳定窗口句柄中位数 {handles['first']} → {handles['last']}，"
            f"增长 {handles['delta']}（阈值 {HANDLE_GROWTH_LIMIT}）",
        )

    tasks = _trend(samples, "asyncio_tasks")
    if tasks["first"] is None or tasks["last"] is None:
        add("WARN", "asyncio_tasks", "任务数采样不可用")
    else:
        level = "PASS" if float(tasks["delta"]) <= TASK_GROWTH_LIMIT else "WARN"
        add(
            level,
            "asyncio_tasks",
            f"稳定窗口任务数中位数 {tasks['first']} → {tasks['last']}，"
            f"增长 {tasks['delta']}（阈值 {TASK_GROWTH_LIMIT}）",
        )

    backlog = [
        value for value in (_metric(s, "events", "backlog") for s in samples) if value is not None
    ]
    pending = [
        value
        for value in (_metric(s, "events", "outbox", "pending") for s in samples)
        if value is not None
    ]
    failed = [
        value
        for value in (_metric(s, "events", "outbox", "failed") for s in samples)
        if value is not None
    ]
    backlog_peak = max(backlog) if backlog else None
    pending_peak = max(pending) if pending else None
    failed_peak = max(failed) if failed else None
    if backlog_peak is None:
        add("WARN", "event_backlog", "Outbox 积压采样不可用")
    else:
        level = "PASS" if backlog_peak <= BACKLOG_WARN_LIMIT else "WARN"
        add(
            level,
            "event_backlog",
            f"Outbox 峰值积压 {backlog_peak}（pending {pending_peak} / failed {failed_peak}，"
            f"阈值 {BACKLOG_WARN_LIMIT}）",
        )

    published = [
        value
        for value in (_metric(s, "events", "outbox", "published") for s in samples)
        if value is not None
    ]
    dispatched_delta = published[-1] - published[0] if len(published) >= 2 else None
    if counters.events_written >= 2 and dispatched_delta is not None and dispatched_delta <= 0:
        add(
            "FAIL",
            "event_dispatch",
            f"写入 {counters.events_written} 条探测事件，但 published 增长为 {dispatched_delta}",
        )
    else:
        add(
            "PASS",
            "event_dispatch",
            f"写入 {counters.events_written} 条探测事件，published 增长 {dispatched_delta}",
        )

    statuses: dict[str, int] = {}
    unhealthy: list[str] = []
    degraded: list[str] = []
    for sample in samples:
        health = sample.get("health")
        if not isinstance(health, dict):
            continue
        status = str(health.get("status", "UNKNOWN"))
        statuses[status] = statuses.get(status, 0) + 1
        if status == "UNHEALTHY":
            unhealthy.append(str(sample.get("timestamp")))
        elif status == "DEGRADED":
            degraded.append(str(sample.get("timestamp")))
    if unhealthy:
        add("FAIL", "health", f"UNHEALTHY 采样 {len(unhealthy)} 次，首次 {unhealthy[0]}")
    elif degraded:
        add("WARN", "health", f"DEGRADED 采样 {len(degraded)} 次，首次 {degraded[0]}")
    elif not statuses:
        add("WARN", "health", "健康状态采样不可用")
    else:
        add("PASS", "health", f"全部采样健康（{statuses}）")

    if task_failures:
        names = ", ".join(f"{failure.name}({failure.error_type})" for failure in task_failures[:5])
        add("FAIL", "background_tasks", f"后台任务失败 {len(task_failures)} 条: {names}")
    else:
        add("PASS", "background_tasks", "无后台任务失败记录")

    if counters.failures:
        add(
            "FAIL",
            "workload",
            f"探测写入失败 {counters.failures} 次，最近错误: {counters.last_error}",
        )
    else:
        add("PASS", "workload", f"探测写入 {counters.events_written} 条，无失败")

    degraded_shutdown = getattr(shutdown_report, "degraded", None)
    if shutdown_report is None or degraded_shutdown is None:
        add("FAIL", "shutdown", "未取得关闭报告")
    elif degraded_shutdown:
        add("FAIL", "shutdown", "关闭降级（shutdown_degraded）")
    else:
        add("PASS", "shutdown", "关闭报告正常")

    if len(samples) < 4:
        add("WARN", "samples", f"样本数 {len(samples)} 过少，趋势判定不可靠")

    levels = {str(finding["level"]) for finding in findings}
    verdict = "FAIL" if "FAIL" in levels else ("WARN" if "WARN" in levels else "PASS")

    summary: dict[str, object] = {
        "verdict": verdict,
        "sample_count": len(samples),
        "memory": memory,
        "handles": handles,
        "asyncio_tasks": tasks,
        "event_backlog": {
            "peak": backlog_peak,
            "pending_peak": pending_peak,
            "failed_peak": failed_peak,
            "published_delta": dispatched_delta,
        },
        "health_statuses": statuses,
        "workload": counters.to_dict(),
        "shutdown": shutdown_report.to_dict() if shutdown_report is not None else None,
        "task_failures": [
            {
                "name": failure.name,
                "error_type": failure.error_type,
                "message": failure.message,
            }
            for failure in task_failures
        ],
    }
    return summary, findings, verdict


def _print_progress(sample: dict[str, object]) -> None:
    rss = _metric(sample, "rss_bytes")
    backlog = _metric(sample, "events", "backlog")
    health = sample.get("health")
    status = health.get("status") if isinstance(health, dict) else "UNKNOWN"
    print(
        f"[sample {sample['index']}] t={sample['elapsed_seconds']}s "
        f"rss={_fmt_mb(rss)} handles={sample['handle_count']} "
        f"tasks={sample['asyncio_tasks']} backlog={backlog} health={status}",
        flush=True,
    )


def _print_report(report: dict[str, object]) -> None:
    summary = report["summary"]
    config = report["config"]
    assert isinstance(summary, dict) and isinstance(config, dict)
    print()
    print(f"E13-B13 长稳观测 -> {report['output']}")
    print(
        f"时长 {config['duration_seconds_requested']}s（实际 "
        f"{summary['duration_seconds_actual']}s），采样 "
        f"{config['sample_interval_seconds']}s × {summary['sample_count']} 次"
    )
    print()
    print("| 判定 | 项目 | 说明 |")
    print("| --- | --- | --- |")
    for finding in report["findings"]:  # type: ignore[union-attr]
        print(f"| {finding['level']} | {finding['name']} | {finding['detail']} |")
    print()
    print(f"总体判定: {summary['verdict']}")


async def run(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir).resolve() if args.work_dir else WORK
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "long-run.db"
    settings: Settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        environment="test",
        log_level="WARNING",
        data_dir=str(work_dir / "data"),
        log_dir=str(work_dir / "logs"),
    )
    app = create_app(settings)
    probe = ProcessProbe()
    counters = WorkloadCounters()
    samples: list[dict[str, object]] = []
    final_tasks: dict[str, object] = {}
    shutdown_report = None
    task_failures: tuple = ()

    async with app.state.lifecycle.lifespan(app):
        services = app.state.services
        registry = services.get("event_registry", EventRegistry)
        registry.register(PROBE_EVENT_TYPE, _probe_handler, consumer_id=PROBE_CONSUMER_ID)
        manager = services.get("background_tasks", BackgroundTaskManager)
        database = services.get("database", DatabaseService)
        stop_event = asyncio.Event()
        workload = manager.create(
            run_workload(
                database,
                stop_event,
                counters,
                interval=args.workload_interval,
                events_per_tick=args.events_per_tick,
            ),
            name="stability-workload",
        )

        started = time.perf_counter()
        deadline = started + args.duration_seconds
        next_at = started
        index = 0
        while time.perf_counter() < deadline:
            sample = await collect_sample(
                app=app,
                probe=probe,
                counters=counters,
                index=index,
                started=started,
            )
            samples.append(sample)
            _print_progress(sample)
            index += 1
            next_at += args.sample_interval
            delay = next_at - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            elif next_at < time.perf_counter() - args.sample_interval:
                next_at = time.perf_counter()

        actual_duration = time.perf_counter() - started
        stop_event.set()
        with suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(workload, timeout=5.0)
        final_tasks = {
            "active": manager.active_count,
            "names": list(manager.active_task_names),
            "unmanaged": len(unmanaged_task_names()),
            "workload_done": workload.done(),
        }

    shutdown_report = app.state.lifecycle.manager.last_shutdown_report
    task_failures = app.state.services.get("background_tasks", BackgroundTaskManager).failures
    summary, findings, verdict = analyze(
        samples,
        counters=counters,
        shutdown_report=shutdown_report,
        task_failures=task_failures,
    )
    summary["duration_seconds_actual"] = round(actual_duration, 3)
    summary["final_tasks"] = final_tasks
    summary["shutdown_cancelled"] = bool(
        getattr(app.state.lifecycle.manager, "shutdown_cancelled", False)
    )
    report: dict[str, object] = {
        "task": "E13-B13",
        "generated_at": datetime.now(UTC).isoformat(),
        "output": "",
        "environment": environment(),
        "config": {
            "duration_seconds_requested": round(args.duration_seconds, 3),
            "sample_interval_seconds": args.sample_interval,
            "workload_interval_seconds": args.workload_interval,
            "events_per_tick": args.events_per_tick,
            "probe_event_type": PROBE_EVENT_TYPE,
            "database": f"sqlite+aiosqlite (临时工作库 {db_path.name})",
            "work_dir": str(work_dir),
        },
        "summary": summary,
        "findings": findings,
        "verdict": verdict,
        "samples": samples,
    }

    output = Path(args.output).resolve() if args.output else OUTPUT
    output.parent.mkdir(parents=True, exist_ok=True)
    report["output"] = str(output)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _print_report(report)
    return 0 if verdict in ("PASS", "WARN") else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="E13-B13 长稳与可靠性观测")
    parser.add_argument(
        "--duration-seconds",
        type=float,
        default=24 * 60 * 60,
        help="运行时长（秒），默认 86400（24h）",
    )
    parser.add_argument(
        "--sample-interval",
        type=float,
        default=60.0,
        help="采样间隔（秒），默认 60",
    )
    parser.add_argument(
        "--workload-interval",
        type=float,
        default=5.0,
        help="探测事件写入间隔（秒），默认 5",
    )
    parser.add_argument(
        "--events-per-tick",
        type=int,
        default=2,
        help="每次写入的探测事件数，默认 2",
    )
    parser.add_argument("--work-dir", help="工作目录，默认 artifacts/long-run-work")
    parser.add_argument(
        "--output",
        help="结果 JSON 路径，默认 artifacts/long-run-stability.json",
    )
    args = parser.parse_args()
    if args.duration_seconds < 1:
        parser.error("--duration-seconds 必须 >= 1")
    if args.sample_interval <= 0:
        parser.error("--sample-interval 必须 > 0")
    if args.workload_interval <= 0:
        parser.error("--workload-interval 必须 > 0")
    if args.events_per_tick < 1:
        parser.error("--events-per-tick 必须 >= 1")
    return args


def main() -> int:
    args = parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
