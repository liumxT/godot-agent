# P5 Agent 闭环与审批弹窗 · 实施报告

> 阶段：E5/E6 分阶段实施方案 · P5
> 完成日期：2026-12-01
> 范围：内置 Agent 定义、执行循环打通、聊天轮次触发、审批弹窗、写入校验回退、取消与断线恢复、执行轨迹

---

## 1. 目标与结论

P5 目标：打通「自然语言需求 → 读取项目 → 提出带 diff 的改动建议 → Godot 弹窗确认 → 执行 → 汇报」闭环，并保证写文件 / 执行命令必须人工确认、拒绝后停止、取消与断线恢复不重复执行。

结论：闭环已跑通。聊天请求携带预算后触发内置 `generic` Agent；执行循环在 R2 写入时创建并提交 ChangeSet，向前端推送 `chat.approval_required`（含 diff 预览），批准后按 Checkpoint 重放待执行动作；拒绝 / 超时 / 取消均不写文件；`.gd` 写入后做语法校验，失败按快照回退并报告。

---

## 2. 交付物

| 类型 | 路径 |
| --- | --- |
| 内置 Agent 定义与提示词 | `apps/backend/src/modules/agent_runtime/generic.py` |
| 执行循环（重放 / 审批 / 资源范围） | `apps/backend/src/modules/agent_runtime/loop.py` |
| ChangeSet 透传 | `apps/backend/src/modules/agent_runtime/tool_binding.py` |
| 聊天轮次与消息收尾 | `apps/backend/src/modules/chat/service.py` |
| Agent 运行器（核心） | `apps/backend/src/modules/chat/agent_runner.py` |
| 接口（agent 标记 / 审批 / 恢复 / 轨迹） | `apps/backend/src/app/api/chat.py` |
| 装配 | `apps/backend/src/bootstrap/startup.py` |
| 后端集成测试 | `apps/backend/tests/integration/test_p5_chat_agent_flow.py` |
| Godot 事件契约 | `apps/godot-plugin/addons/godot_ai_agent/models/chat_stream_event.gd` |
| Godot 聊天服务 | `apps/godot-plugin/addons/godot_ai_agent/services/chat_service.gd` |
| Godot 审批面板与时间线 | `apps/godot-plugin/addons/godot_ai_agent/ui/chat_panel.gd` |
| 插件生命周期接线 | `apps/godot-plugin/addons/godot_ai_agent/core/plugin_lifecycle.gd` |
| Godot 探针 | `apps/godot-plugin/tests/e3/test_chat_service.gd`、`test_chat_panel.gd` |

---

## 3. 闭环时序

1. Godot 面板填写 Token 上限并发送 → `send_message(text, budget)` 请求体带 `agent: true` 与 `budget`。
2. 后端 `ChatService.begin_turn` 落库用户消息 → `ChatAgentRunner.prepare` 校验预算，创建 Task / Attempt / AgentInstance，实例绑定认证会话与客户端。
3. `stream()` 启动执行循环；模型按 JSON Action 协议调用 `file.read` 等工具，工具事件翻译为 `chat.tool_call` 推给前端。
4. 命中 `file.write` / `file.patch`：生成 ChangeSet + diff 预览 → 推送 `chat.approval_required`，实例进入 `WAITING_APPROVAL`，Checkpoint 记录 `pending_action`。
5. Godot 审批面板展示工具、风险、目标路径与 diff；用户选择允许一次 / 允许本会话 / 拒绝（敏感文件默认拒绝，超时按拒绝）。
6. 批准 → 审批单与 ChangeSet 置为 `APPROVED` → `loop.run(resume_pending=True, changeset_id=...)` 直接重放待执行动作 → 工具执行写入。
7. 写入 `.gd` 后校验语法；失败按快照回退并推送 `rolled_back`。成功则继续循环直至 `COMPLETE_EXECUTION`。
8. 最终汇报写入助手消息，`chat.completed` 返回完整内容；`GET /runs` 可查询实例、执行与事件时间线。

---

## 4. 关键实现决策

1. **批准后重放而非重新规划**：`pending_action` 存在 Checkpoint 中，恢复时跳过模型调用直接执行，避免“批准 A 却执行 B”和重复执行。
2. **R2 写入也进审批**：P4 要求写入必须有已审批 ChangeSet；P5 在循环层把“需要 ChangeSet 但尚未提供”视为审批条件，保证弹窗先于任何写入。
3. **权限身份分离**：实例的 `session_id` 绑定认证会话（工具权限引擎按它查项目访问），聊天会话通过 runner 的会话级索引关联，解决 admin 会话无项目访问记录导致的 `PERMISSION_DENIED`。
4. **资源范围自动补齐**：写工具要求 `resource_scope`，模型动作通常只给路径；循环按 `file:res://<path>` 自动补齐并写入 Checkpoint，重放时保持一致。
5. **会话级放行**：`APPROVE_SESSION` 以 `tool_id` 为粒度登记，内存生效；自动放行仍创建审批单留痕，便于审计。
6. **校验与回退在 runner**：runner 掌握项目根与写入前快照，写后立即校验 `.gd`；失败恢复快照，避免留下半写入文件。
7. **预算前置**：未提供 `max_tokens` / `max_cost` 时拒绝执行（`INVALID_REQUEST` + `BUDGET_NOT_SET`），执行中按增量 tokens 累计，超限停止并标记 `BUDGET_EXCEEDED`。

---

## 5. 验收对照

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 一句需求让 Agent 读文件并给出带 diff 建议 | 通过 | 集成测试：`file.read` → `chat.approval_required.diff_preview` |
| 写文件 / 执行命令必须弹窗确认 | 通过 | 写入用例只有决策后才落盘；拒绝用例文件保持原样 |
| 拒绝后停止并说明 | 通过 | 拒绝后助手消息说明未写入，实例停止 |
| 取消可用且无重复执行 | 通过 | 等待审批时取消 → `chat.cancelled`，文件未变 |
| 断线恢复不重复执行 | 通过 | `resume` 仅在 `WAITING_APPROVAL` 且审批已批准时重放待执行动作；无待审批返回 `resumed=false` |
| 敏感文件默认拒绝 | 通过 | 弹窗载荷 `sensitive=true`、`default_decision=REJECT`，Godot 面板不展示内容 |
| 全链路集成测试通过 | 通过 | 后端 P5 集成 6 例全绿 |

---

## 6. 测试与回归

- 后端全量 `pytest -q` → `1019 passed`（P4 基线 1013，新增 6 例 P5 集成测试），耗时约 16 分钟。
- `ruff check src tests migrations` → `All checks passed!`；`ruff format --check` → `533 files already formatted`。
- Godot 插件测试 `--e3-test` → `90/90 passed`，新增 Agent 事件、审批决策、恢复请求、预算发送与审批面板用例。
- 说明：首次运行 Godot 测试时，`user://` 下既有文件带有沙箱用户只读 ACL，导致 4 个凭证持久化用例失败；为 `%APPDATA%\Godot` 补齐写权限后恢复全绿，与 P5 代码无关。

---

## 7. 限制与后续

- 聊天会话 → Agent 实例索引在进程内维护；后端进程重启后 `resume` 找不到旧实例。P6 若需要跨重启恢复，应把聊天会话 ID 持久化到实例或任务。
- diff 预览为文本级差异，最终一致性仍以文件系统与 GDScript 校验器为准。
- 费用上限按 `max_cost` 接收但目前估算为 0，真实计费在 P6 接入模型用量后补齐。
- 弹窗为 Dock 内嵌面板（不使用独立 `Window`），便于无头测试与编辑器焦点管理；真实模型 + 试点项目的人工验收在 P6 执行。
