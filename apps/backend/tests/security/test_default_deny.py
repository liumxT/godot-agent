"""认证与授权默认拒绝（B-07）。

枚举 ``/api/v1`` 的全部路由，逐个在无凭证情况下发起请求：
除显式白名单外，任何路由返回非 401 即视为“默认放行”回归。
新增公开路由必须同步修改 ``PUBLIC_PATHS``，否则本用例失败。
"""

from __future__ import annotations

import re

from _support import running_app

from app.api.router import route_specs

_PLACEHOLDER = "security-probe"
_PATH_PARAM = re.compile(r"\{[^}]+\}")
_TESTED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

# 显式允许匿名访问的入口；其余一律要求 Bearer 凭证。
PUBLIC_PATHS = frozenset(
    {
        "/api/v1/health",
        "/api/v1/health/live",
        "/api/v1/health/ready",
        "/api/v1/system/info",
        "/api/v1/auth/challenge",
        "/api/v1/auth/verify",
        "/api/v1/clients",  # 需要 X-Bootstrap-Token，不走 Bearer
        "/api/v1/manage",  # 静态单页，不含任何数据
    }
)


def _materialize(path: str) -> str:
    return _PATH_PARAM.sub(_PLACEHOLDER, path)


def _error_code(response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    return error.get("code") if isinstance(error, dict) else None


async def test_every_non_public_route_denies_unauthenticated_requests(tmp_path) -> None:
    specs = route_specs()
    known_paths = {spec.path for spec in specs}
    missing = sorted(PUBLIC_PATHS - known_paths)
    assert not missing, f"白名单包含不存在的路由: {missing}"

    failures: list[str] = []
    async with running_app(tmp_path) as (_app, client):
        for spec in specs:
            if spec.path in PUBLIC_PATHS:
                continue
            path = _materialize(spec.path)
            for method in sorted(spec.methods & _TESTED_METHODS):
                kwargs = {"json": {}} if method in {"POST", "PUT", "PATCH"} else {}
                response = await client.request(method, path, **kwargs)
                if response.status_code != 401 or _error_code(response) != "AUTH_REQUIRED":
                    failures.append(
                        f"{method} {path} → {response.status_code} {_error_code(response)}"
                    )

    assert not failures, "存在未默认拒绝的路由:\n" + "\n".join(failures)


async def test_public_paths_are_reachable_without_credentials(tmp_path) -> None:
    async with running_app(tmp_path) as (_app, client):
        health = await client.get("/api/v1/health")
        info = await client.get("/api/v1/system/info")
        page = await client.get("/api/v1/manage")

    assert health.status_code == 200
    assert info.status_code == 200
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]


async def test_invalid_authorization_header_is_rejected(tmp_path) -> None:
    async with running_app(tmp_path) as (_app, client):
        missing = await client.get("/api/v1/system/status")
        wrong_scheme = await client.get(
            "/api/v1/system/status", headers={"Authorization": "Basic abc"}
        )
        empty_bearer = await client.get(
            "/api/v1/system/status", headers={"Authorization": "Bearer   "}
        )
        unknown_token = await client.get(
            "/api/v1/system/status", headers={"Authorization": "Bearer gda_not-a-real-token"}
        )

    assert (missing.status_code, _error_code(missing)) == (401, "AUTH_REQUIRED")
    assert (wrong_scheme.status_code, _error_code(wrong_scheme)) == (401, "AUTH_INVALID")
    assert (empty_bearer.status_code, _error_code(empty_bearer)) == (401, "AUTH_INVALID")
    assert (unknown_token.status_code, _error_code(unknown_token)) == (401, "TOKEN_INVALID")


async def test_unknown_api_path_is_not_implicitly_allowed(tmp_path) -> None:
    async with running_app(tmp_path) as (_app, client):
        response = await client.get("/api/v1/security/not-a-route")

    assert response.status_code == 404
    assert _error_code(response) == "NOT_FOUND"
