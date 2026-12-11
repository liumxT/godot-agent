# E13-B07 安全回归测试包

> 日期：2026-12-11  
> 关联风险：认证/授权默认拒绝、审批与参数绑定、路径逃逸、Secrets 泄漏、监听面过宽  
> 依据：[E13-backlog.md](E13-backlog.md) Phase 4 · B-07  
> 验收：形成可重复执行的安全测试集并纳入 CI。

## 1. 结论

既有安全能力总体到位：`/api/v1` 路由默认拒绝匿名访问、审批内容哈希覆盖输入/版本/资源范围、工具沙箱与资产存储均做路径规范化、日志具备红色过滤器、监听地址被限制为回环。

本轮新增 `tests/security/` 安全回归包（58 个用例，覆盖 5 个风险面），并审计出 4 处真实缺口，已最小修复：

| # | 缺口 | 影响 | 修复 |
| --- | --- | --- | --- |
| G1 | `ToolApprovalGate.ensure_approved` 先判状态后判过期 | `ttl` 已结束但尚未被清理的审批被报告为“尚未通过”，无法区分过期与待批，排障与审计口径错误 | 过期判断前移，`expires_at <= now` 或 `EXPIRED` 一律抛 `ApprovalExpired` |
| G2 | Context 装配直接持久化调用方提供的层内容 | 调用方把 `api_key` / `authorization` 等写进 `TOOL` / `AGENT` 层时，凭证进入数据库并随上下文送入模型 | `assemble` 在落库/返回前递归脱敏敏感键（含嵌套对象与列表） |
| G3 | 可观测性 `sanitize` 未覆盖 `reasoning_content` | 部分模型的隐藏推理字段可出现在追踪视图中 | 将 `reasoning_content` 加入敏感字段集合 |
| G4 | `PathSandbox` 仅依赖 `Path.is_absolute()` | Windows 盘符/UNC 路径在 POSIX 主机上被当作普通相对文件名，跨平台行为不一致 | 增加盘符 / `\\` / `//` 前缀的显式拒绝，两个平台一致 |

未做数据库结构变更，无 Migration。

## 2. 修改文件

| 文件 | 变更 |
| --- | --- |
| `apps/backend/src/modules/tool/approval.py` | 过期判断前移至状态判断之前 |
| `apps/backend/src/modules/context/service.py` | 新增 `_redact_secrets`，`assemble` 对全部层内容脱敏后再持久化/返回 |
| `apps/backend/src/modules/agent_runtime/observability.py` | 敏感字段增加 `reasoning_content` |
| `apps/backend/src/modules/tool/sandbox.py` | 跨平台拒绝盘符与 UNC 前缀 |
| `apps/backend/tests/security/_support.py` | 安全用例共享的临时库 / 真实 lifespan 工具 |
| `apps/backend/tests/security/test_default_deny.py` | 认证默认拒绝：全路由枚举 + 公开白名单固定 |
| `apps/backend/tests/security/test_approval_binding.py` | 审批与参数哈希绑定：5 个作用域维度 + 过期/拒绝/决策哈希 |
| `apps/backend/tests/security/test_path_escape.py` | 路径逃逸：沙箱、符号链接、资产存储越界写入 |
| `apps/backend/tests/security/test_secrets_isolation.py` | Secrets 隔离：日志、注册密钥、可观测性、Context |
| `apps/backend/tests/security/test_listen_scope.py` | 监听范围：默认值、显式配置、环境变量、启动传参 |
| `.github/workflows/ci.yml` | 新增 “Security regression suite (B-07)” 步骤 |

## 3. 测试矩阵

| B-07 要求 | 用例文件 | 关键断言 |
| --- | --- | --- |
| 认证/授权默认拒绝 | `test_default_deny.py` | 枚举 `route_specs()` 全部方法，非白名单路由一律 `401 AUTH_REQUIRED`；白名单缺失即失败；错误 scheme / 空 Bearer / 未知令牌分别拒绝；未知路径 `404 NOT_FOUND` |
| 审批与参数 hash 绑定 | `test_approval_binding.py` | 输入、`tool_version`、`tool_id`、`resource_scope` 任一变化 → `ApprovalHashMismatch`；跨项目 → `PermissionDenied`；待批/已拒绝不放行；`ttl=0` → `ApprovalExpired`；决策时携带过期哈希被拒绝；哈希对键顺序不敏感、对内容敏感 |
| 路径逃逸 | `test_path_escape.py` | 绝对路径、盘符、UNC、`..`、反斜杠、`res://../`、`user://`、隐藏目录、敏感文件、符号链接逃逸全部拒绝；资产路径规范化拒绝盘符/UNC/空段/保留名/非法字符；越界写入不落盘；禁止静默覆盖与超限写入 |
| Secrets 不入日志与 Context | `test_secrets_isolation.py` | `api_key=`、`Authorization: Bearer`、`password=` 在日志中被替换为 `***`；注册密钥可在任意文本中脱敏；`sanitize` 递归脱敏嵌套对象并隐藏推理内容；Context 层中的 `api_key` / `authorization` 持久化为 `[REDACTED]`，普通字段保留 |
| 本地监听范围 | `test_listen_scope.py` | 默认 `127.0.0.1:8765`；`127.0.0.1` / `::1` / `localhost` 可用；`0.0.0.0`、`::`、局域网/公网 IP、域名、`nip.io` 全部 `ConfigError`；环境变量覆盖同样受限；`server.run` 传给 uvicorn 的 `host` 为校验后的回环地址；`localhost` 仅解析出回环地址 |

## 4. 修复前证据

修复前运行新增用例，确认缺口可复现：

```
pytest tests/security/test_approval_binding.py -q
→ 1 failed: ApprovalExpired 未抛出（实际为“尚未通过”）

pytest tests/security/test_secrets_isolation.py -q
→ 2 failed:
  · reasoning_content 未被脱敏
  · Context 持久化内容包含 sk-live-... 与 Bearer 令牌
```

修复后：

```
pytest tests/security -q
→ 58 passed

pytest tests/security tests/integration/test_security.py \
  tests/integration/test_e5_prompt_context.py tests/integration/test_e5_tools.py -q
→ 81 passed

pytest tests/unit/tool -q
→ 47 passed

pytest tests/unit -q
→ 676 passed（与既有基线一致）

ruff check src tests
→ All checks passed
ruff format --check src tests
→ 533 files already formatted
```

## 5. CI 接入

两条路径同时生效：

1. `scripts/testing/check_all.py` 的 `stage_backend_tests` 执行 `pytest -q --ignore=tests/contract`，自动包含 `tests/security`；
2. [ci.yml](file:///D:/godot%20插件agent/.github/workflows/ci.yml) 增加独立步骤，安全套件失败即阻断后端 job：

```yaml
- name: Security regression suite (B-07)
  working-directory: apps/backend
  run: ../../.venv/bin/python -m pytest tests/security -q
```

## 6. 验收对照

| 验收标准 | 结果 | 证据 |
| --- | --- | --- |
| 认证/授权默认拒绝 | ✅ | 全路由枚举用例；新增公开路由必须显式登记 |
| 审批与参数 hash 绑定 | ✅ | 5 个作用域维度与过期/拒绝/决策哈希用例 |
| 路径逃逸 | ✅ | 沙箱 + 资产存储双层用例，含符号链接与越界写入 |
| Secrets 不入日志与 Context | ✅ | 日志脱敏、可观测性脱敏、Context 落库前脱敏 |
| 本地监听范围 | ✅ | 配置校验 + 启动传参 + DNS 解析三层断言 |
| 可重复执行并纳入 CI | ✅ | `tests/security/` + `check_all.py` + 独立 CI 步骤 |

## 7. 剩余风险

| ID | 风险 | 处理建议 |
| --- | --- | --- |
| S1 | WebSocket 路由不在 `route_specs()` 枚举内，默认拒绝用例未覆盖 WS 握手认证 | 后续在 WS 层增加“未认证连接不得订阅事件”的集成用例 |
| S2 | 根路径 `/diagnostics/*` 在 development/test 环境允许匿名访问（仅回环可达） | 生产环境已强制令牌；如需进一步收紧，可将 development 也要求令牌，需评估诊断体验 |
| S3 | `register_secret` 机制未被业务侧调用，仅作为兜底能力 | 后续可在客户端密钥签发、模型 Key 配置处登记，形成纵深防御；需评估内存增长 |
| S4 | 审批内容哈希基于 JSON 规范化，未覆盖文件内容本身（只覆盖参数中的路径字符串） | 写类工具仍依赖资源范围与执行前校验；如需内容级绑定，应在工具执行层补充内容摘要 |
