"""交付包封装与完整性校验（E10-T09）。

规则：

- Package 必须绑定 Artifact 与清单哈希；
- 包哈希覆盖工件内容哈希、清单哈希与包版本；
- 校验失败标记 REJECTED 并拒绝交付；
- 同一 Artifact 可生成多个包版本，但不能覆盖历史。
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.errors import ArtifactHashMismatch, NotFoundError, PackageInvalid
from core.security.tokens import utcnow
from infrastructure.database.service import DatabaseService
from infrastructure.database.transaction import transaction
from modules.build_release.artifacts import ArtifactRegistryService, _sha256_of_file
from modules.build_release.models import (
    PACKAGE_CREATED,
    PACKAGE_REJECTED,
    PACKAGE_TRANSITIONS,
    PACKAGE_VERIFIED,
    PackageManifestModel,
    PackageModel,
)
from modules.build_release.repository import (
    PackageManifestRepository,
    PackageRepository,
)
from modules.build_release.service import _dump, _hash_payload, _load, _new_id


@dataclass(frozen=True, slots=True)
class PackageView:
    package_id: str
    project_id: str
    package_version: int
    artifact_id: str
    format: str
    manifest_hash: str
    package_hash: str
    storage_reference: str
    status: str
    manifest: dict[str, Any]
    created_at: datetime


def _package_view(entity: PackageModel, manifest: PackageManifestModel | None) -> PackageView:
    return PackageView(
        package_id=entity.package_id,
        project_id=entity.project_id,
        package_version=entity.package_version,
        artifact_id=entity.artifact_id,
        format=entity.format,
        manifest_hash=entity.manifest_hash,
        package_hash=entity.package_hash,
        storage_reference=entity.storage_reference,
        status=entity.status,
        manifest=_load(manifest.manifest_json, {}) if manifest is not None else {},
        created_at=entity.created_at,
    )


def _zip_arcname(raw: str) -> str:
    """把制品清单路径规范化为 zip 内相对路径，拒绝绝对路径与上级逃逸。"""

    parts = [part for part in Path(raw).parts if part not in ("", ".", "/")]
    if not parts or any(part == ".." for part in parts) or Path(raw).is_absolute():
        raise PackageInvalid("交付包文件路径非法", details={"path": raw})
    return "/".join(parts)


class PackagingService:
    """交付包封装与校验。"""

    def __init__(self, database: DatabaseService, *, artifacts: ArtifactRegistryService) -> None:
        self._database = database
        self._artifacts = artifacts

    @staticmethod
    def _write_zip(destination: Path, file_paths: dict[str, Path]) -> str:
        """把真实制品文件写入 ZIP，返回读取校验后的真实 SHA-256。"""

        destination.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for raw_path, real_path in sorted(file_paths.items()):
                archive.write(real_path, arcname=_zip_arcname(raw_path))
        if not zipfile.is_zipfile(destination):
            raise PackageInvalid("交付包写入后无法读取", details={"path": str(destination)})
        return _sha256_of_file(destination)

    async def create_package(
        self,
        *,
        project_id: str,
        artifact_id: str,
        format: str = "zip",
        storage_reference: str = "",
    ) -> PackageView:
        artifact = await self._artifacts.get_artifact(artifact_id)
        if artifact.project_id != project_id:
            raise PackageInvalid("制品不属于该项目", details={"artifact_id": artifact_id})
        if not artifact.files:
            raise PackageInvalid("制品缺少文件清单", details={"artifact_id": artifact_id})
        package_digest = ""
        zip_destination: Path | None = None
        if storage_reference and format == "zip":
            zip_destination = Path(storage_reference)
            file_paths = await self._artifacts.artifact_file_paths(artifact_id)
            missing = [
                str(item["path"]) for item in artifact.files if str(item["path"]) not in file_paths
            ]
            if missing:
                raise PackageInvalid(
                    "制品文件缺失，无法创建真实交付包",
                    details={"artifact_id": artifact_id, "missing": missing},
                )
            package_digest = self._write_zip(zip_destination, file_paths)
        now = utcnow()
        async with self._database.session() as session, transaction(session):
            repo = PackageRepository(session)
            version = await repo.next_version(artifact_id)
            manifest = {
                "artifact_id": artifact.artifact_id,
                "artifact_version": artifact.artifact_version,
                "artifact_content_hash": artifact.content_hash,
                "format": format,
                "package_version": version,
                "files": list(artifact.files),
            }
            if package_digest:
                manifest["package_digest"] = package_digest
            manifest_hash = _hash_payload(manifest)
            package_hash = _hash_payload(
                {
                    "manifest_hash": manifest_hash,
                    "artifact_content_hash": artifact.content_hash,
                    "format": format,
                    "package_version": version,
                }
            )
            reference = str(zip_destination) if zip_destination is not None else storage_reference
            entity = PackageModel(
                package_id=_new_id("pkg"),
                project_id=project_id,
                package_version=version,
                artifact_id=artifact_id,
                format=format,
                manifest_hash=manifest_hash,
                package_hash=package_hash,
                storage_reference=reference,
                status=PACKAGE_CREATED,
                created_at=now,
            )
            await repo.add(entity)
            await PackageManifestRepository(session).add(
                PackageManifestModel(
                    manifest_id=_new_id("pman"),
                    package_id=entity.package_id,
                    manifest_json=_dump(manifest),
                    manifest_hash=manifest_hash,
                    created_at=now,
                )
            )
        return _package_view(
            entity,
            PackageManifestModel(
                manifest_id="",
                package_id=entity.package_id,
                manifest_json=_dump(manifest),
                manifest_hash=manifest_hash,
                created_at=now,
            ),
        )

    async def get_package(self, package_id: str) -> PackageView:
        async with self._database.session() as session:
            entity = await PackageRepository(session).get(package_id)
            if entity is None:
                raise NotFoundError("交付包不存在", details={"package_id": package_id})
            manifest = await PackageManifestRepository(session).get_for_package(package_id)
        return _package_view(entity, manifest)

    async def list_packages(
        self,
        project_id: str,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        async with self._database.session() as session:
            page = await PackageRepository(session).list_page(
                project_id=project_id, status=status, limit=limit, offset=offset
            )
            manifests = {
                item.package_id: await PackageManifestRepository(session).get_for_package(
                    item.package_id
                )
                for item in page.items
            }
        return {
            "items": [_package_view(item, manifests.get(item.package_id)) for item in page.items],
            "total": page.total,
            "limit": page.limit,
            "offset": page.offset,
        }

    async def verify_package(self, package_id: str) -> PackageView:
        view = await self.get_package(package_id)
        artifact = await self._artifacts.get_artifact(view.artifact_id)
        manifest_hash = _hash_payload(view.manifest)
        if manifest_hash != view.manifest_hash:
            await self._mark_rejected(package_id)
            raise PackageInvalid("交付包清单哈希不一致", details={"package_id": package_id})
        if view.manifest.get("artifact_content_hash") != artifact.content_hash:
            await self._mark_rejected(package_id)
            raise ArtifactHashMismatch(
                "交付包绑定的制品内容已变化", details={"package_id": package_id}
            )
        expected_package_hash = _hash_payload(
            {
                "manifest_hash": view.manifest_hash,
                "artifact_content_hash": artifact.content_hash,
                "format": view.format,
                "package_version": view.package_version,
            }
        )
        if expected_package_hash != view.package_hash:
            await self._mark_rejected(package_id)
            raise PackageInvalid("交付包包哈希不一致", details={"package_id": package_id})
        # 真实 ZIP 包必须重新读取落盘文件并比对摘要，防御自报通过。
        expected_digest = str(view.manifest.get("package_digest", ""))
        if expected_digest:
            reference = view.storage_reference
            path = Path(reference) if reference else None
            if path is None or not path.is_file():
                await self._mark_rejected(package_id)
                raise PackageInvalid(
                    "交付包文件缺失，无法校验真实内容", details={"package_id": package_id}
                )
            if not zipfile.is_zipfile(path) or _sha256_of_file(path) != expected_digest:
                await self._mark_rejected(package_id)
                raise ArtifactHashMismatch(
                    "交付包实际内容摘要不一致", details={"package_id": package_id}
                )
        async with self._database.session() as session, transaction(session):
            entity = await PackageRepository(session).get(package_id)
            assert entity is not None
            if PACKAGE_VERIFIED not in PACKAGE_TRANSITIONS.get(entity.status, frozenset()):
                raise PackageInvalid(
                    "交付包当前状态不可验证",
                    details={"package_id": package_id, "status": entity.status},
                )
            entity.status = PACKAGE_VERIFIED
            await session.flush()
        return await self.get_package(package_id)

    async def require_verified(self, package_id: str) -> PackageView:
        view = await self.get_package(package_id)
        if view.status != PACKAGE_VERIFIED:
            raise PackageInvalid(
                "交付包未通过校验，禁止发布",
                details={"package_id": package_id, "status": view.status},
            )
        return view

    async def _mark_rejected(self, package_id: str) -> None:
        async with self._database.session() as session, transaction(session):
            entity = await PackageRepository(session).get(package_id)
            if entity is None:
                return
            if PACKAGE_REJECTED in PACKAGE_TRANSITIONS.get(entity.status, frozenset()):
                entity.status = PACKAGE_REJECTED
                await session.flush()
