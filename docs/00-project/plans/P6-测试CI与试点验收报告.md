# P6 测试、CI、文档与试点验收 · 实施报告

> 阶段：E5/E6 分阶段实施方案 · P6
> 完成日期：2026-12-01
> 范围：测试补齐与增量统计、CI 门禁、E5/E6 文档同步、试点验收、重新打包与使用说明

---

## 1. 目标与结论

P6 目标：把 P0–P5 新增的对话、工具沙箱与 Agent 闭环能力纳入质量体系，完成文档与试点验收，并交付新的插件安装包。

结论：新能力已纳入 CI 与全量检查；对话契约、工具沙箱、对话 / Agent 闭环新增显式门禁，Godot 插件探针全量进入 CI；试点项目 `D:\fishing_godot\fishing-game` 完成一次流式对话与一次经审批的文件改动；使用说明补充 DeepSeek 密钥、额度与审批章节；后端可执行文件与 Windows 安装包已重新构建。

---

## 2. 交付物

| 类型 | 路径 |
| --- | --- |
| CI 门禁 | `.github/workflows/ci.yml` |
| 试点验收脚本 | `scripts/testing/p6_pilot_acceptance.py` |
| 试点验收日志 / 结果 | `artifacts/p6-pilot-acceptance.log`、`artifacts/p6-pilot-acceptance.json` |
| 试点插件加载日志 | `artifacts/p6-pilot-godot-load.log` |
| 全量检查报告 | `artifacts/ci-report.md`、`artifacts/ci-report.json` |
| 使用说明 | `docs/05-product/usage-manual.md`（新增第 18 章、DeepSeek 配置） |
| E5 / E6 实施记录 | `docs/00-project/plans/E5.md` #35、`E6.md` #42 |
| 后端可执行文件 | `artifacts/dist-e12/godot-ai-backend.exe`、`release/backend/godot-ai-backend.exe` |
| Windows 安装包 | `release/installers/windows/GodotAIAgent-Setup-1.0.0.exe` |

---

## 3. 测试结果与增量

| 测试项 | 结果 | 说明 |
| --- | --- | --- |
| 后端全量 pytest | **1019 passed** | P5 基线保持，未新增业务用例 |
| 契约测试 | **69 passed** | 其中对话契约 `-k chat` **12 passed** |
| 工具沙箱单测 | **18 passed** | 路径逃逸、敏感名单、单次授权、命令黑 / 白名单 |
| 对话 API 集成 | **8 passed** | SSE 顺序、历史分页、重连、幂等、取消、清理 |
| Agent 闭环集成 | **6 passed** | 审批写入、拒绝、取消、恢复、预算、GDScript 校验 |
| Godot 插件探针 | **90/90 passed** | 含聊天面板、SSE 解析、审批与恢复 |
| check_all 8 阶段 | **全部 PASS** | 结构、敏感文件、格式、静态检查、契约、后端、插件、Bridge |

增量说明：

- P3 基线 Godot 86 项，P4/P5 增至 90 项，P6 全量保持 90/90；
- 后端 P4 基线 1013，P5 增至 1019，P6 保持 1019（业务 950 + 契约 69）；
- 对话契约 12 项与工具沙箱 18 项在 P0/P4 已落地，P6 首次写入 CI 显式门禁。

回归修复：

- 全量门禁首次运行暴露 `LocalProcessExecutor` 只接受 `godot.exe` 等固定名称，拒绝官方发行包 `Godot_v4.5.1-stable_win64_console.exe`；已新增 `is_allowed_executable()`，同时接受 `godot_v*` 版本化命名，使文档中的 `GODOT_BIN` 用法可用。E11 交付链路用例复跑通过。

---

## 4. CI 门禁变更

Backend 任务新增三个阻断步骤（任一失败即终止合并）：

1. `pytest tests/contract -q -k chat` —— 对话相关 Schema 样例；
2. `pytest tests/unit/tool -q` —— 工具沙箱与策略；
3. `pytest tests/integration/test_chat_api.py tests/integration/test_p5_chat_agent_flow.py -q` —— 对话与 Agent 闭环。

原有 `check_all.py`（结构 / 敏感文件 / ruff / 契约 / 后端全量 / Godot）保留，仍作为完整门禁。

Godot 任务新增：

- `--e3-test` 全量插件探针（90 项），此前 CI 只跑加载与契约探针。

---

## 5. 试点验收

验收环境：

- 项目：`D:\fishing_godot\fishing-game`（Godot 4.5.1）；
- 插件：仓库当前版本已覆盖安装到 `addons/godot_ai_agent`；
- 后端：仓库源码进程内启动，数据库位于 `artifacts/p6-acceptance/`（每次重建）。

验收步骤与结果：

1. 创建 Project，`project_root` 指向试点项目；
2. 普通对话：`chat.started → chat.delta ×3 → chat.usage → chat.completed`，回复内容正确；
3. Agent 对话：读取 `main.gd` → `chat.tool_call` → `chat.approval_required`（含 diff 预览与三个决策项）；
4. 提交 `APPROVE_ONCE` → Agent 写入 `p6_acceptance_demo.gd` → 内容与审批一致（54 字符）；
5. 历史消息 `status=COMPLETED`；`GET /runs` 返回 1 个 `COMPLETED` 实例、22 条事件；
6. 验收后删除临时文件，试点项目不留残留。

结果：**PASS**，日志见 `artifacts/p6-pilot-acceptance.log` 与 `artifacts/p6-pilot-acceptance.json`。

插件加载：Godot 4.5.1 headless 编辑器在试点项目中加载当前插件无脚本错误，日志见 `artifacts/p6-pilot-godot-load.log`。

验收边界：当前环境未配置 `DEEPSEEK_API_KEY`，模型调用使用确定性网关桩替代；对话域、Agent 执行循环、审批、沙箱写入均为真实后端代码路径。真实 DeepSeek 调用需配置密钥后按使用说明复验。

---

## 6. 发布与使用说明

- 使用 PyInstaller 按 `scripts/release/godot_ai_backend.spec` 重建 onefile 后端，输出 `artifacts/dist-e12/godot-ai-backend.exe`；
- 执行 `scripts/release/build_product.py --output release` 组装后端、插件、文档、清单与 SBOM；
- 使用 Inno Setup 重新编译 `release/installers/windows/GodotAIAgent-Setup-1.0.0.exe`；
- 使用说明新增：
  - 第 18 章：聊天面板、普通对话、额度设置、审批弹窗、执行时间线、断线恢复、已知限制；
  - 第 4 章：DeepSeek Provider 与 `DEEPSEEK_API_KEY` / 端点配置；
  - 第 17.3 节：DeepSeek 环境变量速查。

---

## 7. 已知限制与后续

1. 聊天会话到 Agent 实例的索引保存在后端进程内，后端重启后旧会话不能 resume；
2. `max_cost` 仅统计不强制中断，成本控制以 `max_tokens` 为主；
3. 真实 DeepSeek 链路需在具备密钥的环境复验；
4. 试点验收为后端闭环 + Godot headless 插件加载，编辑器内的人工点击验收可作为补充。

---

## 8. 验收结论

- CI 全绿且新增测试进入门禁；
- E5.md / E6.md 状态与实现一致，实施记录已同步；
- 试点项目完成一次完整对话与一次经审批的文件改动；
- 新安装包与使用说明已交付。
