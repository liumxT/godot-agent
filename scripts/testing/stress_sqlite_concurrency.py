#!/usr/bin/env python3
"""E13-B12：SQLite 并发基线压测。

覆盖 Backlog B-12 要求的多 Editor / 多实例写入场景，采集 ``SQLITE_BUSY``
（``database is locked``）、锁等待时长与事务耗时，输出
``artifacts/sqlite-concurrency-baseline.json`` 并打印 Markdown 表格。

场景（默认参数，可用命令行调整）：

1. 单进程多写者：1/8/16/32/64 个并发写者，模拟多 Editor 同时经后端写入；
2. 多进程多实例：2 个独立进程各 8 个写者，模拟两个后端实例写同一 DB 文件；
3. BUSY 边界：另一连接显式持有写锁超过 ``busy_timeout``，分别在无重试与
   指数退避重试下各跑一次，验证 BUSY 的错误面与重试方案有效性。

写入路径与真实热路径一致：``session + transaction()`` 内同事务写业务行与
``event_outbox``，异常经 ``translate_db_error`` 分类。

用法（在 Backend 虚拟环境中运行）::

    cd apps/backend
    .\\.venv\\Scripts\\python.exe ..\\..\\scripts\\testing\\stress_sqlite_concurrency.py

结果用于建立基线；并发度与数据量记录在报告内。BUSY 边界场景会主动等待
``busy_timeout``（默认 5 s），整体耗时约 20 s。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import logging
import math
import os
import platform
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "apps" / "backend"
OUTPUT = ROOT / "artifacts" / "sqlite-concurrency-baseline.json"
WORK = ROOT / "artifacts" / "sqlite-stress-work"
sys.path.insert(0, str(BACKEND / "src"))

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from config.settings import Settings, load_settings
from core.errors import DatabaseError
from core.events.model import Event
from infrastructure.database.engine import PRAGMAS
from infrastructure.database.manager import MigrationService
from infrastructure.database.service import DatabaseService
from infrastructure.database.transaction import transaction
from infrastructure.events.outbox import OutboxRepository

STRESS_TABLE = (
    "CREATE TABLE IF NOT EXISTS stress_writes ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "instance_id TEXT NOT NULL, "
    "writer_id TEXT NOT NULL, "
    "seq INTEGER NOT NULL, "
    "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
)
INSERT_STRESS = (
    "INSERT INTO stress_writes (instance_id, writer_id, seq) "
    "VALUES (:instance_id, :writer_id, :seq)"
)

BUSY_MARKERS = ("database is locked", "database table is locked", "database schema is locked")
MAX_ERRORS = 10


class BusyError(Exception):
    """带耗时的 BUSY 失败，便于统计等待时长。"""

    def __init__(self, duration_ms: float, original: BaseException) -> None:
        super().__init__(str(original))
        self.duration_ms = duration_ms
        self.original = original


@dataclass
class WriteOutcome:
    """一次场景内所有写者的原始采集结果。"""

    durations: list[float] = field(default_factory=list)
    busy_durations: list[float] = field(default_factory=list)
    retry_waits: list[float] = field(default_factory=list)
    failed: int = 0
    busy_failed: int = 0
    errors: list[str] = field(default_factory=list)

    def to_payload(self) -> dict[str, object]:
        return {
            "durations": [round(value, 3) for value in self.durations],
            "busy_durations": [round(value, 3) for value in self.busy_durations],
            "retry_waits": [round(value, 3) for value in self.retry_waits],
            "failed": self.failed,
            "busy_failed": self.busy_failed,
            "errors": self.errors[:MAX_ERRORS],
        }


def build_settings(db_path: Path, work_dir: Path) -> Settings:
    return load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        environment="test",
        log_level="WARNING",
        data_dir=str(work_dir / "data"),
        log_dir=str(work_dir / "logs"),
    )


def is_busy_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in BUSY_MARKERS)


def summarize_error(exc: BaseException, *, limit: int = 200) -> str:
    message = " ".join(str(exc).split())
    return message if len(message) <= limit else message[: limit - 3] + "..."


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(fraction * len(ordered)) - 1)], 3)


def summarize_durations(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {"count": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "mean": round(statistics.fmean(ordered), 3),
        "p50": percentile(ordered, 0.50),
        "p95": percentile(ordered, 0.95),
        "max": round(ordered[-1], 3),
    }


def summarize_payload(payload: dict[str, object]) -> dict[str, object]:
    durations = [float(value) for value in payload["durations"]]  # type: ignore[index]
    busy_durations = [float(value) for value in payload["busy_durations"]]  # type: ignore[index]
    retry_waits = [float(value) for value in payload["retry_waits"]]  # type: ignore[index]
    return {
        "completed": len(durations),
        "failed": int(payload["failed"]),  # type: ignore[arg-type]
        "busy_events": len(busy_durations),
        "busy_failed": int(payload["busy_failed"]),  # type: ignore[arg-type]
        "retries": len(retry_waits),
        "transaction_ms": summarize_durations(durations),
        "busy_wait_ms": summarize_durations(busy_durations),
        "retry_wait_ms": summarize_durations(retry_waits),
        "errors": payload["errors"],
    }


def merge_payloads(payloads: list[dict[str, object]]) -> dict[str, object]:
    merged: dict[str, object] = {
        "durations": [],
        "busy_durations": [],
        "retry_waits": [],
        "failed": 0,
        "busy_failed": 0,
        "errors": [],
    }
    for payload in payloads:
        merged["durations"].extend(payload["durations"])  # type: ignore[union-attr]
        merged["busy_durations"].extend(payload["busy_durations"])  # type: ignore[union-attr]
        merged["retry_waits"].extend(payload["retry_waits"])  # type: ignore[union-attr]
        merged["failed"] += int(payload["failed"])  # type: ignore[arg-type]
        merged["busy_failed"] += int(payload["busy_failed"])  # type: ignore[arg-type]
        merged["errors"].extend(payload["errors"])  # type: ignore[union-attr]
    return merged


async def prepare_database(db_path: Path, work_dir: Path) -> DatabaseService:
    """建库、跑迁移并创建压测表；与真实启动顺序一致。"""

    settings = build_settings(db_path, work_dir)
    database = DatabaseService(settings)
    await database.initialize()
    await MigrationService(settings, database=database).run()
    async with database.engine.begin() as connection:
        await connection.exec_driver_sql(STRESS_TABLE)
    return database


async def write_once(
    database: DatabaseService,
    *,
    instance_id: str,
    writer_id: str,
    seq: int,
    hold_ms: float,
) -> float:
    """一次逻辑写入：业务行 + Outbox 事件同事务提交，返回耗时（ms）。"""

    event = Event.create("stress.write", {"writer": writer_id, "seq": seq})
    started = time.perf_counter()
    try:
        async with database.session() as session, transaction(session):
            await session.execute(
                text(INSERT_STRESS),
                {"instance_id": instance_id, "writer_id": writer_id, "seq": seq},
            )
            await OutboxRepository().add(session, event)
            if hold_ms > 0:
                # 持锁更久，用于逼近 busy_timeout 边界
                await asyncio.sleep(hold_ms / 1000)
        return (time.perf_counter() - started) * 1000
    except (DatabaseError, OperationalError) as exc:
        if is_busy_error(exc):
            raise BusyError((time.perf_counter() - started) * 1000, exc) from exc
        raise


async def run_writer(
    database: DatabaseService,
    outcome: WriteOutcome,
    *,
    instance_id: str,
    writer_id: str,
    writes: int,
    hold_ms: float,
    retry_attempts: int,
    retry_base_ms: float,
    retry_max_ms: float,
) -> None:
    for seq in range(writes):
        attempt = 1
        while True:
            try:
                outcome.durations.append(
                    await write_once(
                        database,
                        instance_id=instance_id,
                        writer_id=writer_id,
                        seq=seq,
                        hold_ms=hold_ms,
                    )
                )
                break
            except BusyError as exc:
                outcome.busy_durations.append(exc.duration_ms)
                if attempt >= retry_attempts:
                    outcome.busy_failed += 1
                    outcome.failed += 1
                    outcome.errors.append(
                        f"{instance_id}/{writer_id}#{seq} BUSY 放弃: {summarize_error(exc.original)}"
                    )
                    break
                delay_ms = min(retry_max_ms, retry_base_ms * (2 ** (attempt - 1)))
                delay_ms *= 0.5 + random.random()
                outcome.retry_waits.append(delay_ms)
                await asyncio.sleep(delay_ms / 1000)
                attempt += 1
            except (DatabaseError, OperationalError) as exc:
                outcome.failed += 1
                outcome.errors.append(
                    f"{instance_id}/{writer_id}#{seq} 写入失败: {summarize_error(exc)}"
                )
                break


async def run_writers(
    database: DatabaseService,
    outcome: WriteOutcome,
    *,
    instance_id: str,
    writers: int,
    writes: int,
    hold_ms: float,
    retry_attempts: int,
    retry_base_ms: float,
    retry_max_ms: float,
) -> None:
    await asyncio.gather(
        *(
            run_writer(
                database,
                outcome,
                instance_id=instance_id,
                writer_id=f"w{index}",
                writes=writes,
                hold_ms=hold_ms,
                retry_attempts=retry_attempts,
                retry_base_ms=retry_base_ms,
                retry_max_ms=retry_max_ms,
            )
            for index in range(writers)
        )
    )


async def verify_database(
    database: DatabaseService,
    *,
    expected_stress: int,
    expected_outbox: int,
) -> dict[str, object]:
    async with database.engine.connect() as connection:
        stress_rows = int(
            (await connection.exec_driver_sql("SELECT count(*) FROM stress_writes")).scalar() or 0
        )
        outbox_rows = int(
            (await connection.exec_driver_sql("SELECT count(*) FROM event_outbox")).scalar() or 0
        )
        distinct_events = int(
            (
                await connection.exec_driver_sql(
                    "SELECT count(DISTINCT event_id) FROM event_outbox"
                )
            ).scalar()
            or 0
        )
        journal_mode = str(
            (await connection.exec_driver_sql("PRAGMA journal_mode")).scalar() or ""
        ).lower()
        integrity = str((await connection.exec_driver_sql("PRAGMA integrity_check")).scalar() or "")
    ok = (
        stress_rows == expected_stress
        and outbox_rows == expected_outbox
        and distinct_events == expected_outbox
        and journal_mode == "wal"
        and integrity.lower() == "ok"
    )
    return {
        "expected_stress_rows": expected_stress,
        "expected_outbox_rows": expected_outbox,
        "stress_rows": stress_rows,
        "outbox_rows": outbox_rows,
        "distinct_events": distinct_events,
        "journal_mode": journal_mode,
        "integrity_check": integrity,
        "ok": ok,
    }


async def run_single_level(
    work_dir: Path,
    *,
    writers: int,
    writes: int,
    hold_ms: float,
    retry: tuple[int, float, float],
) -> dict[str, object]:
    db_path = work_dir / f"single-{writers}.db"
    database = await prepare_database(db_path, work_dir)
    outcome = WriteOutcome()
    started = time.perf_counter()
    try:
        await run_writers(
            database,
            outcome,
            instance_id="single",
            writers=writers,
            writes=writes,
            hold_ms=hold_ms,
            retry_attempts=retry[0],
            retry_base_ms=retry[1],
            retry_max_ms=retry[2],
        )
        elapsed = time.perf_counter() - started
        verification = await verify_database(
            database, expected_stress=writers * writes, expected_outbox=writers * writes
        )
    finally:
        await database.dispose()
    return {
        "writers": writers,
        "writes_per_writer": writes,
        "hold_ms": hold_ms,
        "elapsed_ms": round(elapsed * 1000, 3),
        "throughput_per_s": round(writers * writes / elapsed, 3) if elapsed > 0 else 0.0,
        "outcome": summarize_payload(outcome.to_payload()),
        "verification": verification,
    }


async def wait_for_path(path: Path, *, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        await asyncio.sleep(0.02)
    raise TimeoutError(f"等待 {path.name} 超时（{timeout}s）")


async def run_multi_process(
    work_dir: Path,
    *,
    processes: int,
    writers: int,
    writes: int,
    hold_ms: float,
    retry: tuple[int, float, float],
) -> dict[str, object]:
    db_path = work_dir / f"multi-{processes}x{writers}.db"
    database = await prepare_database(db_path, work_dir)
    await database.dispose()

    start_flag = work_dir / "multi.start"
    if start_flag.exists():
        start_flag.unlink()

    children: list[subprocess.Popen[bytes]] = []
    logs: list[object] = []
    result_paths: list[Path] = []
    ready_paths: list[Path] = []
    for index in range(processes):
        ready_path = work_dir / f"multi-{index}.ready"
        result_path = work_dir / f"multi-{index}.json"
        log_path = work_dir / f"multi-{index}.log"
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--child",
            "--db",
            str(db_path),
            "--work-dir",
            str(work_dir),
            "--instance",
            f"instance-{index}",
            "--writers",
            str(writers),
            "--writes",
            str(writes),
            "--hold-ms",
            str(hold_ms),
            "--retry-attempts",
            str(retry[0]),
            "--retry-base-ms",
            str(retry[1]),
            "--retry-max-ms",
            str(retry[2]),
            "--ready-flag",
            str(ready_path),
            "--start-flag",
            str(start_flag),
            "--result",
            str(result_path),
        ]
        # 子进程存活期间日志句柄需保持打开；Popen 创建本身为毫秒级阻塞
        log_handle = open(log_path, "wb")  # noqa: ASYNC230, SIM115
        logs.append(log_handle)
        children.append(
            subprocess.Popen(  # noqa: ASYNC220 - 只启动进程，不在此等待
                command, stdout=log_handle, stderr=subprocess.STDOUT, cwd=str(ROOT)
            )
        )
        result_paths.append(result_path)
        ready_paths.append(ready_path)

    elapsed = 0.0
    try:
        for ready_path in ready_paths:
            await wait_for_path(ready_path, timeout=120)
        started = time.perf_counter()
        start_flag.write_text("go", encoding="utf-8")
        for child in children:
            await asyncio.to_thread(child.wait, timeout=300)
        elapsed = time.perf_counter() - started
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                await asyncio.to_thread(child.wait)
        for log_handle in logs:
            log_handle.close()  # type: ignore[attr-defined]

    failures = [child.returncode for child in children if child.returncode != 0]
    if failures:
        tail = ""
        for index in range(processes):
            log_path = work_dir / f"multi-{index}.log"
            if log_path.exists():
                tail += f"\n--- {log_path.name} ---\n" + log_path.read_text(
                    encoding="utf-8", errors="replace"
                )[-2000:]
        raise RuntimeError(f"子进程退出码异常: {failures}{tail}")

    payloads = [
        json.loads(path.read_text(encoding="utf-8")) for path in result_paths if path.exists()
    ]
    merged = merge_payloads([payload["outcome"] for payload in payloads])  # type: ignore[index]
    expected = processes * writers * writes
    write_phase = max(float(payload["elapsed_ms"]) for payload in payloads)  # type: ignore[arg-type]

    verifier = DatabaseService(build_settings(db_path, work_dir))
    await verifier.initialize()
    try:
        verification = await verify_database(
            verifier, expected_stress=expected, expected_outbox=expected
        )
    finally:
        await verifier.dispose()

    return {
        "processes": processes,
        "writers_per_process": writers,
        "writes_per_writer": writes,
        "hold_ms": hold_ms,
        "elapsed_ms": round(write_phase, 3),
        "wall_ms": round(elapsed * 1000, 3),
        "throughput_per_s": round(expected / (write_phase / 1000), 3) if write_phase > 0 else 0.0,
        "outcome": summarize_payload(merged),
        "verification": verification,
    }


async def hold_write_lock(
    database: DatabaseService, started: asyncio.Event, hold_seconds: float
) -> None:
    """独立连接显式持有写锁，模拟长事务占住 SQLite 写锁。"""

    async with database.engine.connect() as connection:
        await connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            await connection.exec_driver_sql(
                "INSERT INTO stress_writes (instance_id, writer_id, seq) "
                "VALUES ('holder', 'holder', 0)"
            )
            started.set()
            await asyncio.sleep(hold_seconds)
            await connection.exec_driver_sql("COMMIT")
        except BaseException:
            await connection.exec_driver_sql("ROLLBACK")
            raise


async def run_busy_boundary(
    work_dir: Path,
    *,
    hold_seconds: float,
    retry: tuple[int, float, float],
) -> dict[str, object]:
    label = "retry" if retry[0] > 1 else "no-retry"
    db_path = work_dir / f"busy-{label}.db"
    database = await prepare_database(db_path, work_dir)
    holder_started = asyncio.Event()
    outcome = WriteOutcome()
    started = time.perf_counter()
    holder = asyncio.create_task(hold_write_lock(database, holder_started, hold_seconds))
    try:
        await asyncio.wait_for(holder_started.wait(), timeout=10)
        await asyncio.sleep(0.05)
        await run_writers(
            database,
            outcome,
            instance_id="boundary",
            writers=1,
            writes=1,
            hold_ms=0,
            retry_attempts=retry[0],
            retry_base_ms=retry[1],
            retry_max_ms=retry[2],
        )
        elapsed = time.perf_counter() - started
        await asyncio.wait_for(holder, timeout=hold_seconds + 10)
        # holder 只写业务行（1 条）；写者成功时再写 1 条业务行与 1 条 Outbox 事件
        verification = await verify_database(
            database,
            expected_stress=1 + len(outcome.durations),
            expected_outbox=len(outcome.durations),
        )
    finally:
        if not holder.done():
            holder.cancel()
            with suppress(asyncio.CancelledError):
                await holder
        await database.dispose()
    return {
        "mode": label,
        "lock_hold_seconds": hold_seconds,
        "elapsed_ms": round(elapsed * 1000, 3),
        "throughput_per_s": round(len(outcome.durations) / elapsed, 3) if elapsed > 0 else 0.0,
        "outcome": summarize_payload(outcome.to_payload()),
        "verification": verification,
    }


async def child_main(args: argparse.Namespace) -> int:
    settings = build_settings(Path(args.db), Path(args.work_dir))
    database = DatabaseService(settings)
    await database.initialize()
    outcome = WriteOutcome()
    try:
        Path(args.ready_flag).write_text("ready", encoding="utf-8")
        await wait_for_path(Path(args.start_flag), timeout=120)
        started = time.perf_counter()
        await run_writers(
            database,
            outcome,
            instance_id=args.instance,
            writers=args.writers,
            writes=args.writes,
            hold_ms=args.hold_ms,
            retry_attempts=args.retry_attempts,
            retry_base_ms=args.retry_base_ms,
            retry_max_ms=args.retry_max_ms,
        )
        elapsed = time.perf_counter() - started
    finally:
        await database.dispose()
    Path(args.result).write_text(
        json.dumps(
            {
                "instance": args.instance,
                "elapsed_ms": round(elapsed * 1000, 3),
                "outcome": outcome.to_payload(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return 0


def environment() -> dict[str, object]:
    packages: dict[str, str] = {}
    for name in ("sqlalchemy", "aiosqlite", "alembic"):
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


def print_table(title: str, rows: list[dict[str, object]]) -> None:
    print()
    print(title)
    print()
    print(
        "| 场景 | 写者 | 每次写入 | 完成 | BUSY | 重试 | 耗时(s) | 吞吐(w/s) "
        "| P50(ms) | P95(ms) | Max(ms) | 校验 |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        outcome = row["outcome"]
        assert isinstance(outcome, dict)
        transaction_ms = outcome["transaction_ms"]
        assert isinstance(transaction_ms, dict)
        verification = row["verification"]
        assert isinstance(verification, dict)
        print(
            f"| {row['scenario']} | {row['writers']} | {row['writes_per_writer']} "
            f"| {outcome['completed']} | {outcome['busy_events']} | {outcome['retries']} "
            f"| {round(float(row['elapsed_ms']) / 1000, 2)} "
            f"| {row['throughput_per_s']} | {transaction_ms['p50']} "
            f"| {transaction_ms['p95']} | {transaction_ms['max']} "
            f"| {'OK' if verification['ok'] else 'FAIL'} |"
        )


async def parent_main(args: argparse.Namespace) -> int:
    if WORK.exists():
        shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True, exist_ok=True)

    retry = (args.retry_attempts, args.retry_base_ms, args.retry_max_ms)
    single: list[dict[str, object]] = []
    for writers in args.levels:
        print(f"[single] writers={writers} writes={args.writes} ...", flush=True)
        result = await run_single_level(
            WORK, writers=writers, writes=args.writes, hold_ms=args.hold_ms, retry=retry
        )
        result["scenario"] = "single_process"
        single.append(result)

    print(
        f"[multi] processes={args.processes} writers={args.process_writers} "
        f"writes={args.writes} ...",
        flush=True,
    )
    multi = await run_multi_process(
        WORK,
        processes=args.processes,
        writers=args.process_writers,
        writes=args.writes,
        hold_ms=args.hold_ms,
        retry=retry,
    )
    multi["scenario"] = "multi_process"
    multi["writers"] = args.processes * args.process_writers
    multi["writes_per_writer"] = args.writes

    print(f"[boundary] hold={args.boundary_hold}s ...", flush=True)
    boundary = [
        await run_busy_boundary(
            WORK, hold_seconds=args.boundary_hold, retry=(1, retry[1], retry[2])
        ),
        await run_busy_boundary(WORK, hold_seconds=args.boundary_hold, retry=retry),
    ]
    for item in boundary:
        item["scenario"] = f"busy_boundary_{item['mode']}"
        item["writers"] = 1
        item["writes_per_writer"] = 1

    baseline_rows = [*single, multi]
    baseline_busy = sum(int(row["outcome"]["busy_events"]) for row in baseline_rows)  # type: ignore[index]
    all_verified = all(bool(row["verification"]["ok"]) for row in [*baseline_rows, *boundary])  # type: ignore[index]
    report = {
        "task": "E13-B12",
        "generated_at": datetime.now(UTC).isoformat(),
        "environment": environment(),
        "config": {
            "database_url": "sqlite+aiosqlite (file)",
            "pragmas": list(PRAGMAS),
            "single_process_levels": args.levels,
            "writes_per_writer": args.writes,
            "hold_ms": args.hold_ms,
            "multi_process": {
                "processes": args.processes,
                "writers_per_process": args.process_writers,
            },
            "retry": {
                "attempts": args.retry_attempts,
                "base_ms": args.retry_base_ms,
                "max_ms": args.retry_max_ms,
            },
            "boundary_hold_seconds": args.boundary_hold,
        },
        "scenarios": {
            "single_process": single,
            "multi_process": multi,
            "busy_boundary": boundary,
        },
        "conclusion": {
            "baseline_busy_events": baseline_busy,
            "baseline_busy_free": baseline_busy == 0,
            "all_integrity_checks_ok": all_verified,
        },
    }

    output = Path(args.output).resolve() if args.output else OUTPUT
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print()
    print(f"E13-B12 SQLite 并发基线 -> {output}")
    print_table("单进程多写者（模拟多 Editor 并发）", single)
    print_table("多进程多实例（共享同一 DB 文件）", [multi])
    print_table("BUSY 边界（外部持有写锁超过 busy_timeout）", boundary)
    print()
    print(
        f"基线 BUSY 事件: {baseline_busy}；完整性校验: "
        f"{'全部通过' if all_verified else '存在失败'}"
    )
    return 0 if all_verified else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="E13-B12 SQLite 并发基线压测")
    parser.add_argument("--levels", type=int, nargs="+", default=[1, 8, 16, 32, 64])
    parser.add_argument("--writes", type=int, default=40, help="每个写者的逻辑写入次数")
    parser.add_argument("--hold-ms", type=float, default=0.0, help="事务内额外持锁时间")
    parser.add_argument("--processes", type=int, default=2)
    parser.add_argument("--process-writers", type=int, default=8)
    parser.add_argument("--boundary-hold", type=float, default=6.0)
    parser.add_argument("--retry-attempts", type=int, default=4)
    parser.add_argument("--retry-base-ms", type=float, default=100.0)
    parser.add_argument("--retry-max-ms", type=float, default=800.0)
    parser.add_argument("--output", help="结果 JSON 路径，默认 artifacts/sqlite-concurrency-baseline.json")
    # 子进程参数
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--db", help=argparse.SUPPRESS)
    parser.add_argument("--work-dir", help=argparse.SUPPRESS)
    parser.add_argument("--instance", default="single", help=argparse.SUPPRESS)
    parser.add_argument("--writers", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--ready-flag", help=argparse.SUPPRESS)
    parser.add_argument("--start-flag", help=argparse.SUPPRESS)
    parser.add_argument("--result", help=argparse.SUPPRESS)
    return parser.parse_args()


def main() -> int:
    logging.disable(logging.CRITICAL)
    args = parse_args()
    if args.child:
        return asyncio.run(child_main(args))
    return asyncio.run(parent_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
