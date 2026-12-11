# Godot AI Agent Platform 项目总览与阶段完成度

> 报告日期：2026-12-09  
> 当前版本：1.0.0（GA）+ 试点增强（P0–P7）  
> 总体状态：**E0–E12 全部完成（13 / 13），GA Ready；试点增强 8 / 8 完成**  
> 代码仓库：`github.com/liumxT/godot-agent`，分支 `main`

---

## 1. 项目定位

Godot AI Agent Platform 是面向 **Godot 游戏开发**的本地优先 AI 辅助开发平台。用户通过 Godot 编辑器插件提出需求，本地 Backend 理解项目结构与代码，经 Agent 规划、工具系统受控修改、用户审批后完成编辑器同步、运行验证，最终产出可交付的桌面构建。

核心设计原则：

- **本地优先**：后端与数据全部运行在本机，仅监听 `127.0.0.1`，不依赖云端服务。
- **人在回路**：写操作、资产交付、发布均需 ChangeSet / Approval，高风险动作强制人工审批。
- **证据驱动**：验证结论必须绑定真实证据（文件 Hash、运行日志、`uid://`、截图），`UNKNOWN ≠ FAILED`、`SKIPPED ≠ PASSED`。
- **可恢复**：所有长流程均有状态机、幂等键、Checkpoint 与恢复协调，中断后不自动重放副作用。

---

## 2. 技术架构

```
┌────────────────────────────────────────────────────────────┐
│ Godot Editor 4.5.1                                         │
│  ┌──────────────────────────────────────────────────────┐  │
│  │ Godot AI Agent 插件（GDScript，addons/godot_ai_agent）│  │
│  │ 聊天 Dock / 状态面板 / 编辑器事件桥 / 工具命令执行    │  │
│  └──────────────────────────────────────────────────────┘  │
└──────────────────────────┬─────────────────────────────────┘
                           │ HTTP + WebSocket（仅 127.0.0.1）
┌──────────────────────────┴─────────────────────────────────┐
│ Local Backend（Python 3.14 + FastAPI）                     │
│  API 层：认证 / 项目 / 任务 / 工作流 / Agent / 工具 / 资产  │
│  业务域：Agent Runtime、Multi-Agent、Asset、Verification、  │
│          Build & Release、Product（安装/更新/License/诊断） │
│  基础设施：SQLite(WAL) + Alembic、事件总线 Outbox/Inbox、   │
│            审计、Secrets、备份与恢复                        │
└────────────────────────────────────────────────────────────┘
```

| 层级 | 技术选型 |
| --- | --- |
| 插件 | Godot 4.5.1（GDScript-only） |
| 后端 | Python 3.14.2 + FastAPI + SQLAlchemy + Alembic |
| 数据库 | SQLite（WAL），迁移 head `000035` |
| 通信 | 本地 WebSocket + HTTP，仅 127.0.0.1 |
| AI Provider | DeepSeek / OpenAI / Anthropic / 本地模型（可扩展） |
| 测试 | pytest（后端）、Godot headless 测试与契约探针 |
| CI | GitHub Actions 双 job（`ubuntu-24.04`） |
| 打包 | PyInstaller（onefile）+ Inno Setup（Windows 安装器） |

代码规模（2026-12-09 统计）：后端 Python 文件 352 个、插件 GDScript 32 个、数据库迁移 35 个版本、契约 JSON 99 份。

---

## 3. 仓库结构

```
apps/backend/            Local Backend（FastAPI，src/ + migrations/ + tests/）
apps/godot-plugin/       Godot 编辑器插件（addons/godot_ai_agent）
packages/contracts/      跨进程契约（JSON Schema，事实源）
docs/                    工程文档与 ADR
demo/platformer/         Platformer Demo 工程与交付证据
scripts/                 构建、测试、发布脚本
config/                  分环境配置
release/                 发布目录（安装器、清单、SBOM、证据）
```

---

## 4. 阶段完成度总览

| 阶段 | 名称 | 规模 | 完成度 | 验收结论 |
| --- | --- | --- | --- | --- |
| E0 | Project Foundation | 10 任务 + C1–C4 条件 | 100% | ✅ 通过（2026-11-17） |
| E1 | Backend Core | 14 任务 / 5 里程碑 | 100% | ✅ 通过 |
| E2 | Backend Services | 12 任务 / 5 里程碑 | 100% | ✅ 通过（2026-11-18） |
| E3 | Godot Integration | 18 任务 / 6 批次 | 100% | ✅ 通过（2026-11-20） |
| E4 | Project & Workflow | 24 任务 / 6 批次 | 100% | ✅ 通过（2026-11-20） |
| E5 | AI & Tool Foundation | 31 任务 / 7 批次 | 100% | ✅ 通过（2026-11-23） |
| E6 | Agent Runtime | 20 任务 / 6 批次 | 100% | ✅ 通过（2026-11-23） |
| E7 | Multi-Agent & Game Dev | 22 任务 / 7 批次 | 100% | ✅ 通过（2026-11-23） |
| E8 | Asset Pipeline | 20 任务 / 8 批次 | 100% | ✅ 通过（2026-11-24） |
| E9 | Verification & QA | 20 任务 / 8 批次 | 100% | ✅ 通过（2026-11-24） |
| E10 | Build & Release | 20 任务 / 6 批次 | 100% | ✅ 通过（2026-11-26） |
| E11 | Platformer Demo | 20 任务 / 7 批次 | 100% | ✅ 通过（2026-11-26） |
| E12 | Productization | 20 任务 | 100% | ✅ PASS / GA Ready（2026-11-27） |
| P0–P7 | 试点增强（GA 后） | 8 份报告 | 100% | ✅ 完成（2026-12-02 收口） |
| E13 | GA Stability & Reliability | Phase 1–6 | 1/6 阶段 | 🔄 Phase 1 审计已交付（2026-12-09） |

**结论：E0–E12 计划范围内 234+ 个任务全部完成，无未开始或阻塞任务。**

---

## 5. 各阶段完成情况

### E0 Project Foundation（100%）

- 建立 Monorepo 目录、`.gitignore` / `.gitattributes` / `.editorconfig` 与 README / CONTRIBUTING / CHANGELOG。
- 产出 ADR-001…007（后端语言、框架、Godot 版本、数据库、本地通信、测试框架、打包方案）。
- Backend 骨架（FastAPI 入口、配置、健康检查、统一异常与日志）、插件骨架（`plugin.cfg` / `plugin.gd`、状态面板）。
- 协议 1.0 契约（request / response / event / error）、12 个错误码、11 个契约样例。
- Alembic 基线 `000001`、CI 7 阶段检查、10 类文档模板。
- 验收条件 C1–C4 全部关闭，详见 [E0 验收报告](e0-acceptance-report.md)。

### E1 Backend Core（100%）

- 生命周期状态机、分层配置、数据库与迁移服务、Repository / 事务、日志与统一异常。
- 事件总线与 Outbox / Inbox、在线备份与恢复、健康检查（`/health/live`、`/health/ready`、`/health`）、诊断接口。
- 全链路集成测试 + 性能基线脚本（`scripts/testing/perf_e1.py`）。
- 详见 [E1 验收报告](e1-acceptance-report.md)。

### E2 Backend Services（100%）

- `app/server.py` 端口探测与监听、`/api/v1` 路由与版本、统一 404/405/422。
- 客户端注册、挑战认证、AccessToken / Refresh、Session 状态机、Project Access 三重绑定。
- RBAC + ABAC + Capability 策略（未知 Action 默认 DENY）、请求链中间件（413 / 504 / 429）、审计与 fail-closed。
- 迁移 `000004`–`000006`，输出安全测试报告与验收报告，详见 [E2 验收报告](e2-acceptance-report.md)。

### E3 Godot Integration（100%）

- 插件生命周期与服务注册、Backend Discovery、Bridge 协议、WebSocket 客户端。
- 编辑器认证 / Session / Lease、心跳、事件同步、快照、断线重连、多 Editor 隔离、项目身份。
- 状态采集与 Runtime Bridge、连接面板 UI。
- 契约侧 `packages/contracts/bridge/`（7 个 schema），后端 `app/ws/{editor,runtime}.py`，迁移 `000007`–`000009`。
- Godot 68/68 通过，详见 [E3 验收报告](e3-acceptance-report.md)。

### E4 Project & Workflow（100%）

- 项目注册中心、生命周期、配置版本（乐观锁）、访问集成。
- Task System（状态机、Attempt、依赖、Checkpoint、事件日志）。
- Workflow Definition / Instance / Node Engine / Phase / Scheduler / Recovery。
- Requirement、ChangeSet、Approval（审批哈希绑定）、User Acceptance。
- 管理页 `/api/v1/manage`，迁移 `000010`，详见 [E4 验收报告](e4-acceptance-report.md)。

### E5 AI & Tool Foundation（100%）

- Model Gateway：Provider 适配（OpenAI / Anthropic / 本地）、模型注册、能力与价格、路由、统一请求/响应/流式、Token/Cost/审计、重试与超时。
- Prompt 版本化与 Context Assembly（来源追踪、缺源显式失败）。
- Tool System：工具注册与 Schema、R0–R4 风险分级、权限决策、审批绑定、执行状态机、幂等与资源锁、审计、验证、恢复。
- Godot / File Adapter（11 个 `file.*` 工具，路径逃逸与敏感文件拒绝），工具 API 与管理页。
- 迁移 `000011`–`000015`，详见 [E5 验收报告](e5-acceptance-report.md)。

### E6 Agent Runtime（100%）

- Agent Definition 版本化（发布后不可变，`content_hash`）、Instance / Execution 状态机。
- 执行循环：模型响应结构化解析、Plan/Step 调度、Context/Model/Tool 绑定、R3+ 进入审批等待。
- Budget（reserve/settle、超限按策略 FAIL/PAUSE/STOP）、Checkpoint、Pause/Resume/Cancel、启动恢复。
- 可观测性（指标、完整 Trace、脱敏）、Agent API 与管理页、内置 `generic_agent`。
- 迁移 `000016`–`000018`，详见 [E6 验收报告](e6-acceptance-report.md)。

### E7 Multi-Agent & Game Development（100%）

- Capability Registry（32 个内置能力）、Team / Assignment / Handoff / Collaboration / Conflict / Integration / Review / Team Budget 领域模型。
- Orchestrator 任务分解（Kahn 拓扑无环校验）、两阶段 Agent 匹配、Team Manager、并行执行与资源锁（Fencing Token）。
- Shared Context 版本化、Lead Agent、专用 Agent 目录（38 个角色，15 P0）、5 条游戏工作流模板、评审与结果集成。
- Team Budget 失败关闭、Team/Assignment Dashboard、`/api/v1/agent-teams` 等 API。
- 迁移 `000019`–`000021`，E2E 覆盖 12 步协作全流程，详见 [E7 验收报告](e7-acceptance-report.md)。

### E8 Asset Pipeline（100%）

- 资产领域与注册中心、19 张资产表（Asset / Version / Variant / Brief / Generation / Processing / Import / Evidence / Provenance / License / Quality / Dependency / Delivery / Storage）。
- 版本不可变与回滚、四类技术规格 Brief、图像/音频/3D 生成适配器、处理 DAG（Pillow / PCM / GLB 校验）与质量门控。
- Godot 导入（真实 `uid://`）、来源追踪、License 门禁、依赖图与交付 ChangeSet、恢复。
- 资产 API、仪表盘、10 个 `asset.*` 工具、专业 Agent 接入。
- 迁移 `000022`，E8 共 96 个测试函数，详见 [E8 验收报告](e8-acceptance-report.md)。

### E9 Verification & QA（100%）

- 验证领域（Campaign / Plan / Run / Result / TestCase / Criterion / Evidence）与六层验证体系。
- 静态分析、Scene / Resource 校验、Runtime 验证、功能测试 Runner、Debugger 集成。
- 视觉验证（像素差异、动态区域）、性能验证、证据管理（Hash / 过期校验）。
- 缺陷管理与影响分析、回归策略、质量门禁 GATE-1…10、Phase Review、Dashboard。
- Agent 验证策略与预算，迁移 `000023`–`000027`，E9 共 26 个测试文件 / 132 个业务测试函数，详见 [E9 验收报告](e9-acceptance-report.md)。

### E10 Build & Release（100%）

- 构建配置 / 版本 / Export Preset / 环境与平台能力、Build Job 状态机。
- Build Orchestrator（门禁、超时、`UNKNOWN` 收敛）、Godot Headless Adapter、平台导出适配器。
- Artifact Registry（内容不可变）、Packaging（清单与包哈希）、Provenance。
- Release Candidate、制品验证与冒烟（`SKIPPED ≠ PASSED`）、签名（只存引用，拒绝明文密钥）、发布审批、发布管理与本地分发。
- 迁移 `000028`–`000031`，详见 [E10 验收报告](e10-acceptance-report.md)。

### E11 Platformer Demo（100%）

- 需求 21 条、验收条件 36 条、8 机制 / 8 功能 / 1 关卡 / 18 测试场景编码为可追踪基线（迁移 `000032`，8 张表）。
- `demo/platformer/godot_project` 可被 Godot 4.5.1 打开，玩家 / 战斗 / 敌人 / 关卡 / 收集 / UI / 存档完整。
- 真实 headless 运行时验证 24 / 24；复用 E4 ChangeSet 与 E7 多 Agent 编排。
- 真实 Godot headless 导出 `PlatformerDemo.exe`，完成制品、交付包、候选、冒烟（13 项）、审批与本地发布。
- 详见 [E11 验收报告](e11-acceptance-report.md)。

### E12 Productization（100%）

- 产品域：11 个组件版本、10 项契约登记、20 张产品表（迁移 `000033`）。
- 安装器：安装状态机、目录隔离预检查、10 项验证、回滚与卸载、插件 SKIP/INSTALL/UPGRADE/CONFLICT 计划、12 步首次运行向导。
- 配置四层与受保护键、License（离线宽限 / 时钟异常）、更新（DEV/BETA/STABLE、HMAC、禁止降级）、迁移（降级阻断、强制备份）、恢复。
- 兼容性矩阵、安全加固、隐私（遥测默认关闭）、诊断（9 个错误码、支持包脱敏）、性能与长期运行。
- 文档体系（用户 / 开发者 / 运维）、发布流水线（7 类证据、SBOM、审批）、`build_product.py` 组装与校验。
- Windows 安装器已构建并通过冒烟，详见 [E12 验收报告](e12-acceptance-report.md)。

### P0–P7 试点增强（GA 后，100%）

- P0 基线与契约；P1 DeepSeek 接入；P2 对话域与流式接口；P3 Godot 聊天 Dock；P4 工具层沙箱与权限；P5 Agent 闭环与审批弹窗；P6 测试 CI 与试点验收；P7 遗留项收口。
- 新增迁移 `000034`（对话域）、`000035`（`chat_agent_runs` 会话→实例映射持久化）。
- `max_cost` 纳入执行预算并即时中断；断线恢复与冷启动可读取历史运行。
- 后端全量 pytest 1021 passed（P7 收口基线）。阶段报告见 [plans/](plans/)。

---

## 6. 当前质量与交付基线

| 项 | 现状 |
| --- | --- |
| 后端测试 | 最近全量 1021 passed（P7）；`--collect-only` 收集 1095 项（含契约与条件用例） |
| 契约测试 | Backend 与 Godot 双向校验，38 个 manifest 用例 / 42–57 项契约测试 |
| Godot 插件 | E3 headless 68 / 68；扩展探针套件 102 / 102 |
| Demo 运行时 | 真实 Godot 4.5.1 headless 24 / 24 |
| CI | `check_all.py` 8 阶段（结构 / 敏感文件 / 格式 / 静态检查 / 契约 / 后端 / 插件 / Bridge）全 PASS |
| 数据库 | 迁移 head `000035`，可升级与新建 |
| 静态检查 | `ruff check` / `ruff format --check` 全绿 |
| 安装包 | `release/installers/windows/GodotAIAgent-Setup-1.0.0.exe`，37,511,638 字节，SHA-256 `5B33232B2E00EBD8BB21B0BAA85DBB58864A966223A3FF25D0E9FDA258AD07AE` |
| 安装内容 | 后端 onefile、启动脚本、Godot 插件、按 `docs/` 层级安装的完整文档与 `dev-reports/` 阶段报告 |
| 默认安装 | `%LOCALAPPDATA%\Programs\GodotAIAgent`（无需管理员）；数据目录 `%LOCALAPPDATA%\GodotAIAgent` 与安装目录分离，卸载保留用户数据 |

---

## 7. 文档体系

| 目录 | 内容 |
| --- | --- |
| [docs/README.md](../README.md) | 文档索引与归档规则 |
| [docs/00-project/](.) | 流程规范、阶段验收报告、`plans/`（第一阶段 E0–E12、P0–P7）与 `plans/phase-2/`（第二阶段 E13 起） |
| [docs/02-architecture/](../02-architecture/) | 设计说明书、实施蓝图、E1–E3 设计 |
| [docs/03-development/](../03-development/) | 数据库、API、事件、日志、配置、Secrets、CI 等规范 |
| [docs/04-testing/](../04-testing/) | 全项目测试与质量保证计划 |
| [docs/05-product/](../05-product/) | 用户指南、使用手册、开发者指南、发布说明 |
| [docs/06-decisions/](../06-decisions/) | ADR-001…007 |
| [docs/07-operations/](../07-operations/) | 运维手册（安装/更新/迁移失败、恢复、安全事件） |
| [docs/templates/](../templates/) | 10 类文档模板 |

---

## 8. 已知限制

| 事项 | 影响 | 状态 / 说明 |
| --- | --- | --- |
| macOS / Linux 安装器未真机验证 | E12 | 兼容性矩阵标记 UNVERIFIED / PARTIAL，不宣称 GA 支持 |
| 未执行 24 小时长稳与多进程压测 | E12 | 已有状态机、幂等、健康检查与 E1 性能基线，压测待补 |
| 更新签名使用内置 HMAC | E12 | 适用于本地/离线分发，公共分发需非对称签名与轮换 |
| 产品管理复用浏览器管理页 | E12 | 无独立安装向导 UI，产品流程以 API 与状态机交付 |
| CI 未覆盖打包冒烟与 Markdown 链接检查 | E10 / E12 | 提供 `build_product.py --check` 可接入 |
| onefile 便携产物可能被杀软误报 | E10 | 分发前需目标环境实测 |
| Demo 视觉为静态占位 SVG、音频为占位素材 | E11 | P1 表现层，需人工确认 |
| 多 Agent 并发为单进程 asyncio | E7 | 单后端 SQLite，写入由资源锁与事务串行化 |
| 未配置价格的模型不产生费用统计 | P7 | 此时依赖 `max_tokens` 控制额度 |
| 历史遗留：Godot 安装路径含中文 | — | 非阻塞，未执行迁移 |

已关闭项：Windows 安装器已构建并验证；文档已归档至 `docs/` 并同步安装器打包路径；E11 已接入真实 headless 运行时；Godot 4.5.1 导出模板已安装；存量规划文档归档完成（2026-12-09）。

---

## 9. 结论

- **计划完成度**：E0–E12 共 13 个阶段、234+ 个任务全部完成，验收结论均为通过，E12 达到 GA Ready。
- **功能完整度**：覆盖项目创建 → 需求/任务 → Agent 规划与工具执行 → 资产生产 → 验证 QA → 构建发布 → 安装交付的完整闭环。
- **质量状态**：后端全量测试 1021 passed、插件测试与探针全绿、CI 8 阶段全 PASS、迁移链路可升级。
- **交付状态**：Windows 安装器已构建并可安装运行，文档按原目录层级随包分发，发布目录含清单、SBOM 与验收证据。
- **后续重点**：macOS / Linux 真机验证、长稳压测、非对称签名、独立安装向导 UI、CI 打包冒烟与文档链接检查。
- **第二阶段**：E13（GA Stability & Reliability）已立项，计划、[Phase 1 审计报告](plans/phase-2/E13-audit-report.md) 与 [实施 Backlog](plans/phase-2/E13-backlog.md) 位于 [plans/phase-2/](plans/phase-2/)，下一步进入 Phase 2。

---

**相关文档**：[E12 验收报告](e12-acceptance-report.md)、[发布说明 v1.0.0](../05-product/release-notes/v1.0.0.md)、[运维手册](../07-operations/runbooks.md)、[阶段计划 E0–E12](plans/)。
