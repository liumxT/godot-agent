"""更新包签名校验（B-08 / R-08）。

威胁模型：更新清单必须携带与受信任密钥匹配的 HMAC-SHA256 签名。
签名缺失、签名错误、内容被篡改、未配置受信任密钥或密钥轮换前旧密钥签名，
都不得被当作有效签名，也不得据此创建可安装的更新操作。
"""

from __future__ import annotations

import pytest
from _support import running_app

from core.errors import ValidationFailed
from modules.product.updates import (
    SIGNATURE_INVALID,
    SIGNATURE_SIGNED,
    SIGNATURE_UNSIGNED,
    UpdateService,
    sign_manifest,
    verify_signature,
)

_SIGNING_KEY_NAME = "product.update_signing_key"
_TRUSTED_KEY = b"trusted-update-key"
_ROTATED_KEY = b"rotated-update-key"


def _manifest(**overrides):
    payload = {
        "release_id": "rel-security",
        "product_version": "1.1.0",
        "channel": "STABLE",
        "component_versions": {"backend": "1.1.0"},
        "compatibility_matrix_version": "1.0.0",
        "minimum_supported_version": "1.0.0",
        "package_hash": "sha256:" + "a" * 64,
        "release_notes": "notes",
        "published_at": "2026-12-11T00:00:00Z",
    }
    payload.update(overrides)
    return payload


def _update_service(app) -> UpdateService:
    return app.state.services.get("update_service", UpdateService)


def _secret_store(app):
    return app.state.services.get("secret_store")


async def test_signature_missing_is_unsigned_and_blocks_operation(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        _secret_store(app).set(_SIGNING_KEY_NAME, _TRUSTED_KEY.decode())
        service = _update_service(app)

        manifest = await service.register_manifest(_manifest())

        assert manifest["signature_status"] == SIGNATURE_UNSIGNED
        with pytest.raises(ValidationFailed):
            await service.create_operation(manifest["manifest_id"])
        assert await service.latest() is None


async def test_signature_from_untrusted_key_is_invalid(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        _secret_store(app).set(_SIGNING_KEY_NAME, _TRUSTED_KEY.decode())
        service = _update_service(app)
        payload = _manifest()

        manifest = await service.register_manifest(
            payload, signature=sign_manifest(payload, b"attacker-key")
        )

        assert manifest["signature_status"] == SIGNATURE_INVALID
        with pytest.raises(ValidationFailed):
            await service.create_operation(manifest["manifest_id"])
        assert await service.latest() is None


async def test_tampered_manifest_content_invalidates_signature(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        _secret_store(app).set(_SIGNING_KEY_NAME, _TRUSTED_KEY.decode())
        service = _update_service(app)
        signature = sign_manifest(_manifest(), _TRUSTED_KEY)

        tampered = _manifest(package_hash="sha256:" + "b" * 64)
        manifest = await service.register_manifest(tampered, signature=signature)

        assert manifest["signature_status"] == SIGNATURE_INVALID
        with pytest.raises(ValidationFailed):
            await service.create_operation(manifest["manifest_id"])


async def test_unsigned_manifest_without_trusted_key_is_invalid(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        service = _update_service(app)
        payload = _manifest()

        # 未配置受信任密钥时，携带签名的清单同样不能视为已签名。
        manifest = await service.register_manifest(
            payload, signature=sign_manifest(payload, b"any-key")
        )

        assert manifest["signature_status"] == SIGNATURE_INVALID
        with pytest.raises(ValidationFailed):
            await service.create_operation(manifest["manifest_id"])


async def test_malformed_signature_is_rejected_without_exception(tmp_path) -> None:
    payload = _manifest()
    # 非 ASCII 签名无法与十六进制摘要比较，必须安全判定为无效而不是抛出异常。
    assert verify_signature(payload, "签名", _TRUSTED_KEY) == SIGNATURE_INVALID

    async with running_app(tmp_path) as (app, _client):
        _secret_store(app).set(_SIGNING_KEY_NAME, _TRUSTED_KEY.decode())
        service = _update_service(app)

        manifest = await service.register_manifest(payload, signature="签名")

        assert manifest["signature_status"] == SIGNATURE_INVALID
        with pytest.raises(ValidationFailed):
            await service.create_operation(manifest["manifest_id"])


async def test_rotated_key_fails_closed_for_old_signatures(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        store = _secret_store(app)
        service = _update_service(app)
        store.set(_SIGNING_KEY_NAME, _TRUSTED_KEY.decode())
        first = _manifest()
        initial = await service.register_manifest(
            first, signature=sign_manifest(first, _TRUSTED_KEY)
        )
        assert initial["signature_status"] == SIGNATURE_SIGNED

        # 轮换后旧密钥签名必须立即失效，不能因历史可信记录而继续放行。
        store.set(_SIGNING_KEY_NAME, _ROTATED_KEY.decode())
        stale_payload = _manifest(product_version="1.2.0")
        stale = await service.register_manifest(
            stale_payload, signature=sign_manifest(stale_payload, _TRUSTED_KEY)
        )
        assert stale["signature_status"] == SIGNATURE_INVALID
        with pytest.raises(ValidationFailed):
            await service.create_operation(stale["manifest_id"])

        rotated_payload = _manifest(product_version="1.3.0")
        rotated = await service.register_manifest(
            rotated_payload, signature=sign_manifest(rotated_payload, _ROTATED_KEY)
        )
        assert rotated["signature_status"] == SIGNATURE_SIGNED
        operation = await service.create_operation(rotated["manifest_id"])
        assert operation["to_version"] == "1.3.0"


async def test_valid_signature_does_not_bypass_downgrade_protection(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        _secret_store(app).set(_SIGNING_KEY_NAME, _TRUSTED_KEY.decode())
        service = _update_service(app)

        downgrade = _manifest(product_version="0.9.0")
        manifest = await service.register_manifest(
            downgrade, signature=sign_manifest(downgrade, _TRUSTED_KEY)
        )
        assert manifest["signature_status"] == SIGNATURE_SIGNED
        with pytest.raises(ValidationFailed):
            await service.create_operation(manifest["manifest_id"])
        assert await service.latest() is None
