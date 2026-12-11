"""E13-B02 Closure：命令类 Tool 取消时终止子进程且不阻塞。"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from modules.tool.command_adapter import CommandToolAdapter
from modules.tool.models import EXECUTION_SUCCEEDED
from modules.tool.sandbox import PathSandbox


async def test_cancel_kills_subprocess_and_allows_later_commands(tmp_path: Path) -> None:
    adapter = CommandToolAdapter(None)  # type: ignore[arg-type]
    sandbox = PathSandbox(tmp_path)

    task = asyncio.create_task(
        adapter._run(
            (sys.executable, "-c", "import time; time.sleep(30)"),
            tmp_path,
            sandbox,
            60.0,
        )
    )
    await asyncio.sleep(0.8)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 5.0

    result = await adapter._run((sys.executable, "-c", "print('ok')"), tmp_path, sandbox, 10.0)
    assert result.status == EXECUTION_SUCCEEDED
