# E13-B06 断线重连与恢复回归

> 日期：2026-12-11  
> 关联风险：R-11（断线/中断后插件与后端状态不一致、重复事件）  
> 依据：[E13-backlog.md](E13-backlog.md) Phase 3 · B-06  
> 范围：Agent 执行中断恢复、Workflow 中断恢复、WS 断线重连、Task 暂停/恢复/取消。

## 1. 结论

B-06 审计发现 4 处真实缺口，均已按「先复现（失败）→ 最小修复」处理：

| # | 缺口 | 影响 | 修复 |
| --- | --- | --- | --- |
| G1 | Agent 恢复时重建的 RECOVERY Checkpoint 丢弃 `pending_action` | WAITING_APPROVAL / WAITING_INPUT 中断后待办动作丢失，Resume 不再要求审批，Checkpoint 与真实状态不一致 | 恢复时从上一份 Checkpoint 原样继承 `pending_action` |
| G2 | Execution 已终结、Instance 未收尾（崩溃窗口）时恢复为 PAUSED | 已完成/已停止的 Instance 被错误暂停，Resume 会重复执行 | 以 Execution 终态收敛 Instance（COMPLETED / FAILED / STOPPED），新增决策 `TERMINAL` |
| G3 | Workflow 恢复对 PAUSING / RESUMING 不做任何收敛；中断的 RUNNING 节点保持 RUNNING | Workflow 永久滞留中间态；恢复后节点无法再推进 | 按状态映射收敛（RUNNING→BLOCKED、PAUSING→PAUSED、RESUMING→FAILED），中断节点 RUNNING→FAILED（`error_ref=RECOVERED_INTERRUPTED`） |
| G4 | Task / Attempt 重复提交同一状态迁移仍写事件 | 插件断线重发「取消/验收」会产生重复 `TASK_CANCELLED` / `TASK_COMPLETED` 事件与 outbox 投递 | 同状态迁移直接返回当前视图，不写事件、不改版本/时间戳 |

WS 断线重连路径审计未发现新的状态缺口：会话复用、旧租约撤销、新租约颁发、项目切换与重复 event_id 去重均已有覆盖（见 §4 复用证据）。

## 2. 修改文件

| 文件 | 变更 |
| --- | --- |
| `apps/backend/src/modules/agent_runtime/recovery.py` | 恢复顺序改为先判定 Execution 终态；新增 `RECOVERY_TERMINAL` 与 `_finish_from_execution`；RECOVERY Checkpoint 继承 `pending_action` |
| `apps/backend/src/modules/workflow/service.py` | `WorkflowRecoveryService.recover` 新增 `WORKFLOW_RECOVERY_TARGETS` 与中断节点收敛，报告新增 `recovered_nodes` |
| `apps/backend/src/modules/task/service.py` | `TaskService.transition` / `AttemptService._transition` 同状态迁移短路，避免重复事件 |
| `apps/backend/tests/integration/test_e6_runtime_control.py` | 新增 `test_recovery_keeps_pending_approval_action`、`test_recovery_converges_terminal_execution` |
| `apps/backend/tests/integration/test_e13_reconnect_recovery.py` | 新增 3 个恢复/幂等集成测试 |

未做数据库结构变更，无 Migration。

## 3. 修复前后行为

- **G1**：修复前恢复出的 Checkpoint `state.pending_action == None`，`validate_resume` 返回 ok；修复后 `pending_action.input` 保留，`validate_resume` 返回 `APPROVAL_REQUIRED`。
- **G2**：修复前 Instance 为 PAUSED、决策 `PAUSED`；修复后 Instance 与 Execution 一致收敛为 COMPLETED，决策 `TERMINAL`，二次恢复 `SKIPPED` 且不新增事件。
- **G3**：修复前 `recovered_workflows=0`、节点保持 RUNNING、PAUSING/RESUMING 永久滞留；修复后 Workflow/Task/Attempt/节点全部收敛，二次恢复五项计数均为 0 且 Task 事件总数不变。
- **G4**：修复前重复 cancel 产生 2 条 `TASK_CANCELLED`；修复后仅 1 条，第二次调用返回同版本视图。

## 4. 测试证据

修复前（临时还原三处源码，仅跑新增用例）：

```
.venv\Scripts\python.exe -m pytest tests/integration/test_e13_reconnect_recovery.py ^
  "tests/integration/test_e6_runtime_control.py::test_recovery_keeps_pending_approval_action" ^
  "tests/integration/test_e6_runtime_control.py::test_recovery_converges_terminal_execution" -q
→ 5 failed
  - 恢复后 pending_action 为 None（TypeError: 'NoneType' object is not subscriptable）
  - 终态 Execution 恢复为 'PAUSED'，期望 'TERMINAL'
  - recovered_nodes 0，期望 1
  - recovered_workflows 0，期望 2
  - TASK_CANCELLED 事件 2 条，期望 1
```

修复后：

```
pytest tests/integration/test_e13_reconnect_recovery.py tests/integration/test_e6_runtime_control.py -q
→ 14 passed

pytest tests/integration/test_e4_services.py tests/integration/test_e4_api_e2e.py \
  tests/integration/test_e6_runtime_control.py tests/integration/test_e13_reconnect_recovery.py \
  tests/integration/test_e13_instance_mutex.py tests/integration/test_e13_tool_unknown_review.py -q
→ 40 passed

pytest tests/unit -q
→ 676 passed（与 B-05 基线一致）

ruff check src tests            → All checks passed
ruff format --check src tests   → 526 files already formatted
```

复用的既有覆盖（本次未修改、作为回归证据执行）：

- `tests/integration/test_e3_editor_bridge.py::test_reconnect_with_resume_reuses_session_and_rotates_lease`（T12-IT-001）：断线重连复用 Session、旧租约撤销、新租约颁发。
- `tests/unit/test_e3_bridge_event.py::test_duplicate_event_is_idempotent`（T10-UT-002）：插件重发相同 `event_id` 只确认、不重复分配 sequence。
- `tests/integration/test_e5_acceptance.py::test_unknown_execution_recovers_after_editor_reconnect`：Editor 重连后 UNKNOWN 执行可恢复。

## 5. 验收对照

| 验收标准 | 结果 | 证据 |
| --- | --- | --- |
| 恢复测试通过 | ✅ | 新增 5 个用例 + 40 项集成回归全绿 |
| 插件与后端状态一致 | ✅ | Agent Instance/Execution、Workflow/Node、Task/Attempt 在恢复后状态一致；重复恢复幂等 |
| 无重复事件 | ✅ | 重复 cancel/accept 仅 1 条事件；重复恢复事件数不变；事件 sequence 严格递增且唯一 |

## 6. 剩余风险

| ID | 风险 | 处理建议 |
| --- | --- | --- |
| R1 | WS resume 握手在 `mark_recovering` 之后、`bind` 之前失败时，Binding 可能停留在 RECOVERING | 概率低（需要 bind 校验失败）；后续在握手失败分支补 `mark_disconnected` 并加集成用例 |
| R2 | Task 取消不会级联 Workflow / Agent Instance（Workflow 仍可能被 tick 推进） | 产品语义待确认；确认后单独立项（不属 R-11 恢复回归） |
| R3 | 恢复的 RECOVERY_STARTED 与后续 Checkpoint/状态写入不在同一事务，极端崩溃窗口可能重复出现恢复事件 | 事件可视为「恢复尝试」记录；如需严格一次可引入恢复幂等键 |
| R4 | 中断节点标记 FAILED 后需人工从 BLOCKED/PAUSED/FAILED 恢复 Workflow 再重试 | 属预期语义，需在运维文档说明重试路径 |
| R5 | 事件 outbox/inbox 仍无保留清理策略（B-05 已记录） | 建议在 B-15 证据归档前单独立项评估 |
