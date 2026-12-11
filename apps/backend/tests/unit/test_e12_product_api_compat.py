"""兼容性 API 必须透传 backend_version（FR-19）。"""

from app.api.product import product_compatibility


async def test_compatibility_endpoint_forwards_backend_version() -> None:
    result = await product_compatibility(os_name=None, backend_version="1.0.0")

    statuses = {item["key"]: item["status"] for item in result["report"]["checks"]}
    assert statuses["backend"] == "PASS"


async def test_compatibility_endpoint_without_backend_version_is_unknown() -> None:
    result = await product_compatibility(os_name=None)

    statuses = {item["key"]: item["status"] for item in result["report"]["checks"]}
    assert statuses["backend"] == "UNKNOWN"
