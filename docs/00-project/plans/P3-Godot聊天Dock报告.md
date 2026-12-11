# P3 Godot 聊天 Dock · 实施报告

> 阶段：E5/E6 分阶段实施方案 · P3
> 完成日期：2026-12-01
> 范围：Godot 编辑器内聊天面板、SSE 流式渲染、历史恢复、停止与状态联动

---

## 1. 目标与结论

P3 目标：在 Godot 编辑器右侧提供可用的“AI 助手”聊天 Dock，支持流式输出、历史恢复与基础操作，并复用现有认证与凭证链路。

结论：已实现并通过插件测试。插件启用后新增第三个 Dock（“AI 助手”），连接成功即自动登记项目、拉取最近会话与历史；发送消息后按 `chat.started → chat.delta* → chat.usage → chat.completed` 流式渲染，停止按钮调用取消接口，断线重连后重新拉取历史继续对话。

---

## 2. 交付物

| 类型 | 路径 |
| --- | --- |
| 聊天面板 | `apps/godot-plugin/addons/godot_ai_agent/ui/chat_panel.gd` |
| 聊天服务 | `apps/godot-plugin/addons/godot_ai_agent/services/chat_service.gd` |
| SSE 解析器 | `apps/godot-plugin/addons/godot_ai_agent/services/chat_sse_parser.gd` |
| 消息模型 | `apps/godot-plugin/addons/godot_ai_agent/models/chat_message.gd` |
| 流式事件模型 | `apps/godot-plugin/addons/godot_ai_agent/models/chat_stream_event.gd` |
| 生命周期接入 | `apps/godot-plugin/addons/godot_ai_agent/core/plugin_lifecycle.gd` |
| 测试 | `apps/godot-plugin/tests/e3/test_chat_sse_parser.gd`、`test_chat_panel.gd`、`test_chat_service.gd` |

配套修改：`tests/e3/fakes/fake_http_server.gd` 支持按 HTTP 方法与查询串匹配响应；`tests/e3/test_connection_panel.gd` 的 Dock 数量断言更新为 3 个。

---

## 3. 关键实现决策

1. **复用 Session Token**：聊天 HTTP 请求使用 `EditorSessionService.session_data()["session_token"]` 作为 `Authorization: Bearer`，不新增凭证、不做密钥分发。
2. **项目访问自举**：连接成功后先调用既有 `POST /api/v1/projects`（幂等注册项目，并为当前 Session 授予 owner 访问），再访问 `/chat/*`。避免非管理员客户端因缺少项目访问记录被 403 拦截。
3. **非阻塞流式读取**：使用 `HTTPClient` 逐帧 `poll()`，连接、请求、读响应体全部非阻塞；未引入工作线程，规避 GDScript 跨线程刷新 UI 的风险，同时满足“流式过程中编辑器不卡顿”。
4. **按字节缓冲解析 SSE**：网络分块可能截断多字节字符，解析器只在遇到换行时解码整行，避免中文被错误拆分。
5. **Dock 标题在 `_init()` 设置**：面板名 `AI 助手` 在构造期赋值，规避此前“标签无文字”问题。
6. **单服务单请求**：普通 REST 请求串行执行；取消请求使用独立 `HTTPClient`，避免生成期间无法取消。
7. **未实现 WebSocket 备选通道**：P2 冻结尾约只提供 SSE 对话接口，后端没有聊天类 WS 事件；本阶段不新增后端 WS 通道，SSE 已通过真实 TCP 探针验证。若后续需要，可在 P5/P6 复用 `app/ws/` 增设。
8. **用量展示**：面板显示累计 token、费用，并在每轮 `chat.usage` 后补充“本轮 token”；额度类错误码（`BUDGET_NOT_SET` / `QUOTA_EXCEEDED`）映射为“尚未确认额度”提示。

---

## 4. 交互与状态

| 场景 | 行为 |
| --- | --- |
| 未连接 | 输入框与发送禁用，提示“请先在连接面板完成连接” |
| 首次连接 / 重连 | 自动 `ensure_project → 列会话 → 拉历史`，无会话时自动新建 |
| 发送 | 追加用户气泡，创建助手流式气泡，逐字追加 `delta` |
| 用量 | 接收 `chat.usage` 后累计 token 与估算费用并展示 |
| 完成 | 显示“已完成”，恢复输入 |
| 失败 | 显示“生成失败”与可操作提示（认证失效、无项目访问、后端不可达等） |
| 停止 | 调用 `POST /chat/sessions/{id}/cancel`，主流程收到 `chat.cancelled` 后显示“已停止” |
| 切换会话 | 下拉框列出最近会话，选中后加载对应历史 |
| 清空 | 仅清空面板与服务内消息缓存，不删除后端历史、不新建会话 |
| 新会话 | 创建新会话并清空当前消息 |

---

## 5. 后端接口使用

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/v1/projects` | 幂等登记项目并授予当前 Session 访问 |
| POST | `/api/v1/chat/sessions` | 新建会话 |
| GET | `/api/v1/chat/sessions?project_id=` | 列出会话（取最近一条继续） |
| GET | `/api/v1/chat/sessions/{id}/messages?limit=200` | 历史恢复 |
| POST | `/api/v1/chat/sessions/{id}/messages` | SSE 发送消息 |
| POST | `/api/v1/chat/sessions/{id}/cancel` | 停止生成 |

错误码映射：`401 → AUTH_REQUIRED`、`403 → PROJECT_ACCESS_DENIED`，其余优先使用后端返回的 `error.code/message`。

---

## 6. 测试与门禁

新增 12 个探针（`tests/e3`）：

- SSE 解析：跨分块事件、单块多事件与注释行、CRLF、多字节字符截断、末尾无空行、非法 JSON。
- 面板：初始禁用状态、发送/停止信号、流式增量拼接、历史渲染与用量文案、会话切换信号。
- 服务：未连接发送报 `NOT_CONNECTED`；真实 `HTTPClient` 完成 `项目登记 → 列会话 → 拉历史 → SSE 发送` 全流程，校验增量拼接、消息数量、token/费用累计与会话列表事件。

结果：Godot 插件测试 **86/86 passed**（含既有 E3 用例），无脚本解析错误。

> 说明：本轮使用本地 HTTP 桩验证真实 TCP/SSE 路径；真实后端 + 真实模型密钥 + 试点项目的界面验收放在 P6 试点验收执行。

---

## 7. 风险与遗留

1. **事件级续传未实现**：断线按“重新拉取已落库消息”恢复，与 P2 契约一致；不做 `sequence` 续传。
2. **历史窗口**：面板一次拉取最近 200 条；更长历史需要分页加载，P4/P5 视需要补充。
3. **用量为客户端累计**：费用按会话内 `chat.usage` 累加，切换会话时由历史消息重新汇总；多端同时写同一会话可能出现展示差异。
4. **取消依赖后端**：停止请求失败时主流程仍可能完成，面板会提示“停止生成失败，请重试”。
5. **项目登记副作用**：首次连接会把当前项目登记到后端；与既有 HELLO 项目解析共用同一注册表，属预期行为。
6. **WebSocket 备选未做**：后端当前无聊天 WS 事件，SSE 为唯一通道；网络环境不稳定时依赖重连后拉历史恢复。

---

## 8. 下一步（P4）

按方案开放工具层能力：路径沙箱、敏感文件默认拒绝、命令白名单/黑名单、写入与执行的审批矩阵，并补齐工具单测。
