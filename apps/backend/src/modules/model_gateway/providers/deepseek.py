"""DeepSeek 接入装配（P1）。

DeepSeek 与 OpenAI chat/completions 协议兼容，直接复用
``providers.openai.OpenAICompatibleAdapter``，不新增厂商 SDK 或 Provider 类型。

- 端点默认 ``https://api.deepseek.com/v1``，可通过配置覆盖；
- 密钥：``DEEPSEEK_API_KEY`` 环境变量优先，其次系统凭据库 ``deepseek.api_key``；
- 固定单模型：``deepseek-chat``；``deepseek-reasoner`` 能力未验证，暂不登记；
- 缺少密钥不阻断启动，但调用会在发起任何外部请求前失败（PROVIDER_NOT_CONFIGURED）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal

from core.logging import get_logger, log_event
from core.security.tokens import utcnow
from infrastructure.secrets.store import SecretStore
from modules.model_gateway.configuration import ProviderConfigurationService
from modules.model_gateway.models import (
    CAPABILITY_JSON_SCHEMA,
    CAPABILITY_STREAMING,
    CAPABILITY_STRUCTURED_OUTPUT,
    CAPABILITY_SUPPORTED,
    CAPABILITY_TEXT_INPUT,
    CAPABILITY_TEXT_OUTPUT,
    CAPABILITY_TOOL_CALLING,
    CAPABILITY_UNSUPPORTED,
    PROVIDER_TYPE_OPENAI_COMPATIBLE,
)
from modules.model_gateway.registry import CapabilitySetting, ModelRegistryService

__all__ = [
    "DEEPSEEK_API_KEY_ENV",
    "DEEPSEEK_CHAT_MODEL_KEY",
    "DEEPSEEK_CREDENTIAL_REF",
    "DEEPSEEK_DEFAULT_ENDPOINT",
    "DEEPSEEK_PROVIDER_NAME",
    "DEEPSEEK_SECRET_ENV_MAP",
    "DeepSeekSetup",
    "ensure_deepseek",
]

DEEPSEEK_PROVIDER_NAME = "deepseek"
DEEPSEEK_DEFAULT_ENDPOINT = "https://api.deepseek.com/v1"
DEEPSEEK_API_KEY_ENV = "DEEPSEEK_API_KEY"
DEEPSEEK_CREDENTIAL_REF = "deepseek.api_key"
DEEPSEEK_SECRET_ENV_MAP = {DEEPSEEK_CREDENTIAL_REF: DEEPSEEK_API_KEY_ENV}

DEEPSEEK_CHAT_MODEL_KEY = "deepseek-chat"
DEEPSEEK_CHAT_DISPLAY_NAME = "DeepSeek Chat"
DEEPSEEK_CHAT_CONTEXT_WINDOW = 131072
DEEPSEEK_CHAT_MAX_OUTPUT_TOKENS = 8192
# 单价单位：USD / 1M tokens（DeepSeek 官方价目，2025-11；仅估算，不等于账单）。
DEEPSEEK_CHAT_INPUT_PRICE = Decimal("0.27")
DEEPSEEK_CHAT_OUTPUT_PRICE = Decimal("1.10")
DEEPSEEK_PRICE_CURRENCY = "USD"
DEEPSEEK_METADATA_SOURCE = "deepseek-api-docs"
_CAPABILITY_EVIDENCE = "https://api-docs.deepseek.com/"


@dataclass(frozen=True, slots=True)
class DeepSeekSetup:
    provider_id: str
    model_id: str
    model_key: str
    configuration_ready: bool
    credential_available: bool


def _chat_capabilities() -> dict[str, CapabilitySetting]:
    verified_at = utcnow()
    supported = CapabilitySetting(
        support_status=CAPABILITY_SUPPORTED,
        evidence_source=_CAPABILITY_EVIDENCE,
        verified_at=verified_at,
    )
    unsupported = CapabilitySetting(
        support_status=CAPABILITY_UNSUPPORTED,
        evidence_source=_CAPABILITY_EVIDENCE,
        verified_at=verified_at,
    )
    return {
        CAPABILITY_TEXT_INPUT: supported,
        CAPABILITY_TEXT_OUTPUT: supported,
        CAPABILITY_STREAMING: supported,
        CAPABILITY_TOOL_CALLING: supported,
        CAPABILITY_STRUCTURED_OUTPUT: supported,
        CAPABILITY_JSON_SCHEMA: unsupported,
    }


async def ensure_deepseek(
    registry: ModelRegistryService,
    configuration: ProviderConfigurationService,
    secret_store: SecretStore,
    *,
    endpoint: str = DEEPSEEK_DEFAULT_ENDPOINT,
    input_price: Decimal | str = DEEPSEEK_CHAT_INPUT_PRICE,
    output_price: Decimal | str = DEEPSEEK_CHAT_OUTPUT_PRICE,
) -> DeepSeekSetup:
    """幂等登记 DeepSeek Provider、模型与连接配置。"""

    logger = get_logger("backend.model_gateway.deepseek")

    providers = await registry.list_providers()
    provider = next(
        (item for item in providers if item.name == DEEPSEEK_PROVIDER_NAME),
        None,
    )
    if provider is None:
        provider = await registry.register_provider(
            name=DEEPSEEK_PROVIDER_NAME,
            provider_type=PROVIDER_TYPE_OPENAI_COMPATIBLE,
        )

    models = await registry.list_models(provider_id=provider.provider_id)
    model = next(
        (item for item in models if item.model_key == DEEPSEEK_CHAT_MODEL_KEY),
        None,
    )
    if model is None:
        model = await registry.register_model(
            provider_id=provider.provider_id,
            model_key=DEEPSEEK_CHAT_MODEL_KEY,
            display_name=DEEPSEEK_CHAT_DISPLAY_NAME,
            context_window=DEEPSEEK_CHAT_CONTEXT_WINDOW,
            max_output_tokens=DEEPSEEK_CHAT_MAX_OUTPUT_TOKENS,
            capabilities=_chat_capabilities(),
            input_price=input_price,
            output_price=output_price,
            currency=DEEPSEEK_PRICE_CURRENCY,
            source=DEEPSEEK_METADATA_SOURCE,
        )

    credential_available = bool(secret_store.get(DEEPSEEK_CREDENTIAL_REF))
    if not credential_available:
        log_event(
            logger,
            logging.WARNING,
            "deepseek_credential_missing",
            "DeepSeek 缺少密钥：环境变量 DEEPSEEK_API_KEY 与系统凭据库均未配置",
            component="model_gateway",
        )

    current = await configuration.get(provider.provider_id)
    configuration_ready = current is not None and current.enabled
    if current is None:
        if credential_available:
            await configuration.save(
                provider.provider_id,
                endpoint=endpoint,
                credential_ref=DEEPSEEK_CREDENTIAL_REF,
                enabled=True,
            )
            configuration_ready = True
    elif current.credential_ref is None and credential_available:
        updated = await configuration.save(
            provider.provider_id,
            endpoint=current.endpoint or endpoint,
            api_version=current.api_version,
            credential_ref=DEEPSEEK_CREDENTIAL_REF,
            timeout_seconds=current.timeout_seconds,
            enabled=current.enabled,
        )
        configuration_ready = updated.enabled

    return DeepSeekSetup(
        provider_id=provider.provider_id,
        model_id=model.model_id,
        model_key=model.model_key,
        configuration_ready=configuration_ready,
        credential_available=credential_available,
    )
