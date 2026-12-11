# P1 DeepSeek 接入与固定单模型：实施报告

- 阶段：P1（依赖 P0）
- 日期：2026-12-01
- 结论：已完成。DeepSeek 通过统一网关流式调用成功，用量与费用已落库。

## 1. 实施范围

| 工作项 | 落地方式 |
| --- | --- |
| Provider 登记 | `deepseek`，复用 `OPENAI_COMPATIBLE` 适配器，端点 `https://api.deepseek.com/v1`，不新增厂商 SDK |
| 模型元数据 | 仅登记 `deepseek-chat`：上下文 131072、最大输出 8192；能力带证据来源 |
| 密钥解析 | `DEEPSEEK_API_KEY` 优先；其次系统凭据库 `godot-ai-agent / deepseek.api_key` |
| 固定单模型 | `single_model` 模式的唯一模型 `deepseek-chat`，不做自动降级 |
| 超时/重试 | 复用网关既有连接超时、429/5xx 指数退避与 UNKNOWN 不重发规则 |
| 用量/费用 | 复用 `model_usage_records` / `model_cost_records`，预算不设默认值 |
| 调用审计 | 复用 `model_call_audits`，日志不输出密钥与 Prompt 原文 |

## 2. 代码变更

新增：

- `apps/backend/src/modules/model_gateway/providers/deepseek.py`：DeepSeek 装配常量与幂等登记入口 `ensure_deepseek()`。
- `apps/backend/tests/integration/test_e5_deepseek.py`：4 个用例。

修改：

- `apps/backend/src/infrastructure/secrets/store.py`：新增 `EnvFirstSecretStore`（仅对显式映射的密钥名读环境变量）。
- `apps/backend/src/config/settings.py`：新增单模型模式、默认模型键、DeepSeek 端点与单价配置。
- `apps/backend/src/modules/model_gateway/routing.py`：新增 `ROUTING_MODE_SINGLE_MODEL` 与 `select_default()`。
- `apps/backend/src/bootstrap/startup.py`：非 test 环境包装密钥存储并幂等登记 DeepSeek；装配单模型路由。

## 3. 配置项

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` | 无 | 环境变量密钥，优先级最高 |
| `GODOT_AI_MODEL_GATEWAY_MODE` | `single_model` | 固定单模型模式 |
| `GODOT_AI_MODEL_GATEWAY_DEFAULT_MODEL_KEY` | `deepseek-chat` | 唯一模型 |
| `GODOT_AI_MODEL_GATEWAY_DEEPSEEK_ENDPOINT` | `https://api.deepseek.com/v1` | 可替换为代理端点 |
| `GODOT_AI_MODEL_GATEWAY_DEEPSEEK_INPUT_PRICE` | `0.27` | USD / 1M tokens，仅估算 |
| `GODOT_AI_MODEL_GATEWAY_DEEPSEEK_OUTPUT_PRICE` | `1.10` | USD / 1M tokens，仅估算 |

## 4. 验证结果

### 4.1 自动化测试

- `pytest tests/integration/test_e5_deepseek.py`：4 passed。
- E5 相关回归（deepseek + model_gateway + model_invocation + model_io）：22 passed。
- `ruff check src tests migrations`：通过；变更文件 `ruff format --check`：通过。

覆盖点：

- Provider / 模型 / 连接配置幂等登记（重复调用不产生新版本）。
- 环境变量优先、凭据库兜底的密钥解析；未登记名称原样转发。
- 无密钥时 `ProviderNotConfigured` 在外部请求前抛出，MockTransport 零调用。
- 流式 STARTED → CONTENT_DELTA → COMPLETED，用量与费用落库。
- 流式取消后请求状态为 `CANCELLED`。

### 4.2 真实连通性

通过真实密钥走统一网关调用：

```text
setup: provider=deepseek model=deepseek-chat configuration_ready=True credential_available=True
completed: usage=input 9 / output 1 / total 10 finish=STOP
events=4 text='你好'
usage summary: input=9 output=1
cost summary: 0.000003 USD
```

说明：消耗约 10 tokens；费用为本地估算值，不是 Provider 账单。

## 5. 边界与遗留

- `deepseek-reasoner` 未登记：推理字段与能力证据尚未核实，启用前需补采样与能力声明。
- 缺少密钥时不阻断启动（仅告警 + 调用时显式失败），以保证本地开发与 CI 可启动；与设计文档“启动即报错”的差异已在 E5 实施记录中说明。
- 计划中的错误码 `MODEL_PROVIDER_NOT_CONFIGURED` 未新增，沿用既有 `PROVIDER_NOT_CONFIGURED`。
- 单模型路由的 `fallback_options` 仅作展示，网关不会自动切换模型。
- 下一阶段 P2 接入对话域与 SSE 时，默认模型直接读取 `select_default()`。

## 6. 下一步

P2：对话域模型 + SQLite 迁移 + `/chat/sessions` 与消息 SSE + 过期清理。
