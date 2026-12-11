# E13-B05：Tool UNKNOWN / 超时复核专项

> 日期：2026-12-11  
> 关联风险：R-10  
> 范围：Tool System 执行/核验/重试路径、Agent Execution Loop 对工具结果的处理、幂等键复用  
> 依据：[E13-backlog.md](E13-backlog.md) B-05

## 1. 验收判据

| 判据 | 实现位置 | 结论 |
| --- | --- | --- |
| 只有核验结论为 FAILED 才允许同一幂等键重跑 | `ToolExecutionService._resolve_existing` | 满足（本次补充回归测试固定该语义） |
| UNKNOWN 不得被当作 FAILED 盲目重试 | `AgentExecutionLoop._execute_tool` | 满足（UNKNOWN 走 `_unknown` 收尾） |
| TIMEOUT 与 UNKNOWN 同等对待（副作用状态未知） | `AgentExecutionLoop._execute_tool` | 本次修复 |
| 同一幂等键并发重复提交不产生重复副作用 | `ToolExecutionService.execute` | 本次修复 |
| 写类工具副作用探测 | `FileToolAdapter.inspect` / `GodotToolAdapter.inspect` | 部分覆盖（见剩余风险 R1） |

## 2. 审计发现

### F-1（High）TIMEOUT 被当作普通失败终止，Agent 执行标记 FAILED

`ToolExecutionService._dispatch` 在 `asyncio.wait_for` 超时后返回 `TIMEOUT`，核验结论为 `UNKNOWN`。但 Execution Loop 只把 `EXECUTION_UNKNOWN` 送入 `_unknown`，`TIMEOUT` 落入通用非成功分支：

```
if result.status != EXECUTION_SUCCEEDED:
    ...
    reason = error_code if result.status == EXECUTION_FAILED else f"TOOL_{result.status}"
    return await self._fail(instance, execution, reason, iterations)
```

具体后果：已派发、可能已在编辑器侧生效的写操作，被 Agent 执行层记为 FAILED（reason `TOOL_TIMEOUT`）。上层任务重试会以新的 `execution_id` 生成新的幂等键，从而绕过幂等保护再次执行写工具，与“UNKNOWN 不得当 FAILED 重跑”直接冲突。

复现：`test_loop_treats_tool_timeout_as_unknown_without_retry`（修复前返回 `FAILED / TOOL_TIMEOUT`）。

### F-2（High）同一幂等键并发提交存在查重竞态

`execute()` 先 `latest_by_idempotency_key` 查历史，再在 `_run_new` 中插入新记录并派发。两个并发同键请求可以同时查到“无历史”并各自执行。数据库对 `(project_id, idempotency_key)` 只有普通索引，没有唯一约束；而“核验 FAILED 后允许同键重跑”本身就需要同一键对应多条记录，因此不能靠唯一约束解决。

复现：`test_concurrent_duplicate_key_executes_once`（修复前第二个请求在第一执行持有资源锁后抛 `ResourceLockConflict`；对无资源范围的工具则会直接重复执行）。

## 3. 修复内容

| 文件 | 变更 |
| --- | --- |
| `apps/backend/src/modules/agent_runtime/loop.py` | `EXECUTION_TIMEOUT` 与 `EXECUTION_UNKNOWN` 一并进入 `_unknown` 收尾（reason `TOOL_EXECUTION_TIMEOUT`），不再判定为 FAILED；导入 `EXECUTION_TIMEOUT` |
| `apps/backend/src/modules/tool/execution.py` | 新增 `_IdempotencyLock` 与 `_serialize_idempotency`：同一 `(project_id, idempotency_key)` 的“查历史 → 复用/重跑”全程串行，空闲后回收锁；`execute()` 的键控分支整体在锁内执行 |
| `apps/backend/tests/integration/test_e13_tool_unknown_review.py` | 新增 4 个测试：并发同键只执行一次、核验无结论保持 UNKNOWN 不重跑、超时且无法核验不重跑、核验 FAILED 才允许重跑 |
| `apps/backend/tests/integration/test_e6_agent_loop.py` | 新增 `test_loop_treats_tool_timeout_as_unknown_without_retry`：超时后 Loop 返回 `UNKNOWN`、只请求模型一次、Agent 执行状态为 `UNKNOWN` |

已确认未改变的既有语义：

- UNKNOWN / TIMEOUT 复用请求会走 `ToolRecoveryService.recover`，只有核验明确 FAILED 才返回 `None` 允许重跑；
- `inspect` 无法给出结论（返回 `None` 或异常）时恢复流程保持 UNKNOWN，不重跑；
- 核验 FAILED（Adapter 明确失败）时同键重跑会生成新的执行记录，旧记录保留。

## 4. 测试证据

| 命令 | 结果 |
| --- | --- |
| `python -m pytest tests/integration/test_e13_tool_unknown_review.py tests/integration/test_e6_agent_loop.py -q` | 修复前 2 failed / 22 passed（F-1、F-2 复现）；修复后 **24 passed** |
| `python -m pytest tests/unit/test_e5_tool_execution_rules.py tests/unit/test_e13_tool_cancel.py tests/integration/test_e5_tool_execution.py tests/integration/test_e5_tool_adapters.py tests/integration/test_e5_tools.py tests/integration/test_e6_agent_loop.py tests/integration/test_e6_agent_api.py tests/integration/test_e6_runtime_control.py tests/integration/test_e6_generic_agent.py tests/integration/test_e6_acceptance.py tests/integration/test_e13_instance_mutex.py tests/integration/test_e13_tool_unknown_review.py -q` | **86 passed**（171s） |
| `python -m pytest tests/unit -q` | **676 passed** |
| `python -m ruff check src tests` | All checks passed |
| `python -m ruff format --check src tests` | 525 files already formatted |

环境：`.venv\Scripts\python.exe`（Python 3.14.2），工作目录 `apps/backend`。

## 5. 剩余风险

| ID | 风险 | 说明 | 建议 |
| --- | --- | --- | --- |
| R1 | 部分写类工具缺少副作用探测 | `file.write` / `file.create` / `file.edit` 未实现 `inspect`，超时或取消后只能保持 UNKNOWN；`file.delete` / `file.move` / `file.rename` 与 Godot 工具已具备探测 | 保持“无法核验即不重跑”；后续可补内容哈希或版本探测 |
| R2 | 无“人工确认 UNKNOWN 结果”的产品入口 | 保持 UNKNOWN 后只能等待重启恢复扫描，或以同键请求重新触发 `recover` | 后续单独立项（不在 E13 Backlog 内） |
| R3 | 幂等去重为进程内锁 | 当前部署为单进程 + SQLite；若改为多进程/多实例，需要租约表或数据库唯一键 + 幂等状态机 | 多实例化前必须补 |
| R4 | `recover_pending` 仅在启动时执行 | 运行期产生的 UNKNOWN 不会被后台周期收敛 | 后续可纳入后台任务托管（B-01 机制）做周期复核 |
