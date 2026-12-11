# E13 Phase 1 审计报告与风险登记册

> 审计日期：2026-12-09  
> 审计对象：Godot AI Agent Platform 1.0.0（GA）+ P0–P7 试点增强，迁移 head `000035`  
> 审计范围：E13 规划定义的 14 个模块（见 [E13.md](E13.md)）  
> 审计方式：只读代码审计 + 定向模式扫描 + 既有测试/CI 证据核对  
> 审计结论：**未发现未关闭的 Critical 风险；4 项 High、5 项 Medium、3 项 Low，需在 Phase 2–5 逐项闭环**

---

## 1. 审计方法与边界

本次审计按 E13「先审计、再开发」原则执行，未修改任何业务代码。

1. **代码走查**：对 Backend Core、Database、Agent Runtime、Tool System、WS/Bridge、Installer/Updater、CI/CD 做定向阅读；其余模块做结构与关键路径抽查。
2. **模式扫描**：`except` 吞异常、`asyncio.create_task` 未托管、`continue-on-error`、`pytest.skip/xfail`、迁移失败处理、信号 connect/disconnect 配对等。
3. **证据核对**：核对全量测试入口、CI 工作流、迁移与备份测试、安装器打包/卸载规则。
4. **未执行**：故障注入、破坏性测试、24 小时长稳、多平台真机、压力测试。相关项标注“待确认”，不判定为通过。

风险等级沿用 E13 定义：Critical（安全/数据丢失/不可用）、High（核心流程失败或数据不一致）、Medium（部分功能/可靠性受影响）、Low（非关键优化）。

---

## 2. 总体结论

- GA 基线整体健壮：关闭有超时兜底、事务失败回滚、迁移失败显式报错、WS 会话有串行锁与 resume token 校验、工具幂等与审批约束有强制校验。
- 主要风险集中在**后台异步任务的生命周期管理**：启动恢复、Agent 实例执行循环均以 fire-and-forget 方式创建，未登记、未取消，关闭阶段可能继续写库。
- 其次是**执行入口幂等**：Agent 实例 START / RESUME 接口未做实例级互斥，重复调用可能并行驱动同一实例。
- CI 能跑全量后端测试（`check_all.py` 内调用 pytest），但 Godot 阶段在 CI 环境会 SKIP、证据上传缺失不失败、探针用固定 `--quit-after`，门禁可信度需加强。

---

## 3. 风险登记册

| ID | 等级 | 模块 | 问题 | 代码证据 | 影响 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| R-01 | High | Backend Core | 关闭阶段单个 step 异常被吞，仍标记 STOPPED | `core/lifecycle/manager.py:140-154` | 资源/连接未释放也会显示正常关闭，故障被隐藏 | Open |
| R-02 | High | Backend Core | 启动恢复扫描以未托管 task 运行 | `bootstrap/startup.py:1100-1113` | 关闭时无法取消，恢复写库可能与 shutdown 并发；异常无人观察 | Fixed（B-01） |
| R-03 | High | Agent Runtime | 每实例执行循环 `create_task` 后不保留引用，`stop()` 只取消主循环 | `modules/agent_runtime/worker.py:50-73` | 关闭时实例循环继续运行并写库；进程内实例并发无上限 | Fixed（B-01） |
| R-04 | High | Agent Runtime / API | START、RESUME 直接创建执行循环，无实例级互斥/去重 | `app/api/agents.py:510-518, 543-555` | 重复调用产生并行 loop，状态机与预算结算竞态，工具副作用重复 | Fixed（B-02） |
| R-05 | Medium | CI/CD | CI 后端 job 中 `check_all.py` 的 Godot 阶段因找不到二进制返回 SKIP | `scripts/testing/check_all.py:217-221`、`.github/workflows/ci.yml:47-48` | 报告中出现 SKIP，门禁无法证明确实执行（Godot job 另跑探针，但覆盖不同） | Open |
| R-06 | Medium | CI/CD | 证据上传 `if-no-files-found: warn` | `.github/workflows/ci.yml:50-56` | 产物缺失时 CI 仍成功，证据链可能断裂 | Open |
| R-07 | Medium | CI/CD | Godot 探针使用固定 `--quit-after`，未断言用例数 | `.github/workflows/ci.yml:72-80` | 用例未跑完也可能退出码 0，形成“假通过” | Open |
| R-08 | Medium | Installer/Updater | 更新签名使用内置对称 HMAC | `modules/product/updates.py:76-85` | 持有内置密钥者可伪造更新包；公共分发场景不满足完整性要求 | Open |
| R-09 | Medium | Database | SQLite 单写者 + `busy_timeout=5000` 下的高并发行为未压测 | `infrastructure/database/engine.py:16-56` | 多实例并发时可能出现 `SQLITE_BUSY` 或长等待 | 待确认 |
| R-10 | Low | Tool System | 幂等键命中 UNKNOWN/TIMEOUT 时先核验，核验为 FAILED 会重新执行 | `modules/tool/execution.py:502-511` | 若核验结论失真，可能重复产生副作用 | 待确认 |
| R-11 | Low | Testing | 2 处条件跳过未计入 PASS | `tests/integration/test_e11_delivery_chain.py:382`、`tests/unit/tool/test_sandbox.py:63` | 证据集不完整，需在验收报告中显式记录 | Open |
| R-12 | Low | Installer | 卸载仅删除 `backend\__pycache__`，用户数据目录保留 | `scripts/release/installer-windows.iss` `[UninstallDelete]` | 行为符合设计，无风险；仅需回归验证 | 已确认 |

---

## 4. 重点风险详述

### R-01 关闭步骤异常被吞（High）

`LifecycleManager.shutdown()` 对每个 shutdown step 使用 `try/except Exception` 记录日志后继续，最终无条件 `_force_state(STOPPED)`（`core/lifecycle/manager.py:140-154`）。设计意图是“单步失败不阻断其余清理”，但当前没有聚合失败信息，也没有对外的关闭结果，运维无法区分“干净关闭”和“带故障关闭”。Phase 2 应将失败步骤汇总到结构化日志与健康状态，并提供测试。

### R-02 / R-03 未托管的后台任务（High）

- `startup.py:1106`：`asyncio.create_task(_sweep_agent_recovery())` 无引用、无取消、无异常回调。
- `worker.py:69-72`：runner 为每个实例创建 `run_loop_safe(...)`，同样不保存引用；`stop()` 只 `cancel()` 主 runner task（`worker.py:56-59`）。

后果：进程关闭时这些 task 不会被 awaited/cancelled，可能在数据库 dispose 之后继续写入；事件循环关闭时抛出 “Task was destroyed but it is pending”。同时缺少实例并发上限，异常场景下可能瞬间拉起大量循环。

### R-04 Agent 启动入口可重复触发（High）

`start_agent_instance`（`app/api/agents.py:517`）与 `resume_agent_instance`（`:554`）在返回前直接 `create_task` 启动执行循环，没有检查该实例是否已有运行中的 loop，也没有进程内注册表。状态机只保证 `READY → RUNNING` 的一次转换，但重复请求可绕过状态判断重复创建协程，产生并行执行。

**处置（B-02，2026-12-09）**：新增 `AgentInstanceRunRegistry` 做进程内认领/释放，START 与 RESUME 在创建循环前同步认领，执行结束（正常/异常/取消/Shutdown）自动释放；Worker 认领路径同样接入注册表，避免 API 与调度器双启。Chat 内联执行也通过同一注册表认领。

**已知边界**：若状态已转为 RUNNING 但执行循环任务创建失败（返回 `AGENT_LOOP_SPAWN_FAILED`，500 可重试），Instance 会短暂停留在 RUNNING 且无循环；认领已释放，可通过再次 START 立即恢复，或等下次启动时的 recovery sweep 收敛为 PAUSED/UNKNOWN。未做进程内自动补偿，以避免新增状态转换语义。

### R-05 ~ R-07 CI 门禁可观测性（Medium）

CI 未设置 `GODOT_BIN`，`check_all.py` 的 Godot 阶段会返回 `SKIP: 未找到 Godot`（`:217-221`），这符合“SKIPPED ≠ PASSED”，但门禁本身不失败；Godot job 另行执行编辑器加载与探针。证据上传使用 `warn`，且探针仅靠固定时长退出。应补：注入 `GODOT_BIN`、产物缺失即失败、探针输出用例计数并在不足时失败。

### R-08 对称签名（Medium）

`updates.py:76-85` 使用 HMAC-SHA256，密钥内置。本地/离线分发可接受，但无法抵御拥有客户端密钥的攻击者伪造更新；公共分发需非对称签名或明确风险豁免。

---

## 5. 分模块审计结论

| # | 模块 | 审计深度 | 结论 | 关联风险 |
| --- | --- | --- | --- | --- |
| 1 | Backend Core | 深度 | 生命周期完整，但关闭失败不可观测、恢复任务未托管 | R-01、R-02 |
| 2 | Database / ORM / Migration | 深度 | 事务回滚与迁移失败处理正确；SQLite 高并发待压测 | R-09 |
| 3 | Task System | 抽查 | 状态机与非法转换校验存在；并发条件更新需补测试 | — |
| 4 | Agent Runtime | 深度 | 预算/UNKNOWN 处理完整；任务托管与入口互斥缺失 | R-02、R-03、R-04 |
| 5 | Workflow Engine | 抽查 | 状态转换表存在（`modules/workflow/models.py:33-58`）；节点重试边界待确认 | — |
| 6 | Tool System | 深度 | 幂等键强制、风险分级、ChangeSet、资源锁齐全；UNKNOWN 复核路径需测试 | R-10 |
| 7 | Model Provider Gateway | 抽查 | 超时与 `REQUEST_UNKNOWN` 在 Agent 循环中有处理；重复计费需专项测试 | — |
| 8 | Project Intelligence | 抽查 | 项目/上下文/提示词分层清晰，未发现越权访问 | — |
| 9 | Godot Editor Plugin | 深度 | 信号 connect/disconnect 成对，生命周期有 enable/disable；重连需故障注入验证 | — |
| 10 | WebSocket / Editor Bridge | 深度 | per-session 锁、resume token、旧 Lease 撤销均有实现 | — |
| 11 | Verification / QA | 抽查 | UNKNOWN/SKIPPED 语义与证据模型存在；证据过期校验需回归 | R-11 |
| 12 | Build / Release | 抽查 | UNKNOWN 收敛与制品哈希存在；安装冒烟未进 CI | R-05 |
| 13 | Installer / Updater | 深度 | 卸载保留用户数据；签名方案为对称 HMAC | R-08、R-12 |
| 14 | CI/CD | 深度 | 全量后端测试在 `check_all` 内执行；Godot/证据门禁需强化 | R-05、R-06、R-07 |

---

## 6. 测试与 CI 审计

- 全量后端测试：`scripts/testing/check_all.py:186-190` 调用 `pytest -q --ignore=tests/contract`，超时 1800s，失败即抛错；CI 通过 `Run E0 checks` 触发。
- 契约与工具门禁：CI 单独执行 chat 契约与 `tests/unit/tool`，以及 chat 闭环集成测试（`ci.yml:32-45`）。
- Godot：CI 下载 4.5.1 后执行编辑器加载、契约探针、E3 探针（`ci.yml:58-80`）。
- 无 `continue-on-error`；条件跳过仅 2 处，均与环境能力相关，符合“不得把失败转 SKIPPED”的原则。
- 缺口：安装器冒烟未进 CI；Markdown 链接检查未自动化；测试证据未与提交 SHA 绑定归档。

---

## 7. 已确认的良好实践

- 事务封装失败即回滚并重抛（`infrastructure/database/transaction.py:75-78`）。
- 迁移失败显式抛 `MigrationError`（`infrastructure/database/manager.py:123-150`）。
- WS 同一 Session 的绑定/断开有 per-session 锁（`app/ws/editor.py:67-77`），恢复时校验 resume token 并撤销旧 Lease（`:162-207`）。
- 工具执行强制幂等键与 ChangeSet（`modules/tool/execution.py:243-255, 513-527`），适配器超时/异常统一收敛为 `UNKNOWN`（`:484-500`）。
- 插件重连服务的信号连接与断开成对（`services/reconnection_service.gd:173-307`）。
- 迁移、备份恢复、Bridge 恢复均有测试（`tests/integration/test_migrations.py`、`test_migration_service.py`、`test_backup_restore.py`、`tests/unit/test_e3_bridge_recovery.py`）。

---

## 8. 未覆盖范围与限制

1. 未执行故障注入与并发压测，R-09 / R-10 仅为“待确认”，不在本报告中判定为缺陷。
2. macOS / Linux 未真机验证，沿用 E12 的 UNVERIFIED 状态。
3. 未做 24 小时长稳、内存/句柄增长观测。
4. 仅对 14 个模块做定向抽样，未逐文件通读；Phase 2 修复时应以本报告条目为入口做局部深挖。

---

## 9. Phase 1 交付与下一步

Phase 1 交付物：

- 本审计报告（含风险登记册）
- [E13 实施 Backlog](E13-backlog.md)

下一步：按 Backlog 的 P0 项进入 Phase 2，每次只处理一个风险范围，修复后立即执行对应测试与回归，并记录修改文件、命令与结果。
