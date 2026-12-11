"""E10-T08 / T09 / T13 制品、交付包、来源与证据集成测试。"""

from __future__ import annotations

import hashlib
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from bootstrap.application import create_app
from config.settings import load_settings
from core.errors import (
    ArtifactHashMismatch,
    BuildStateInvalid,
    NotFoundError,
    ValidationFailed,
)
from modules.build_release.artifacts import ArtifactRegistryService
from modules.build_release.packaging import PackagingService
from modules.build_release.provenance import BuildProvenanceService
from modules.build_release.smoke_test import ArtifactVerificationService, SmokeTestService
from modules.project_registry.service import ProjectRegistryService


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'e10artifacts.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        yield app


async def _project(app, tmp_path: Path) -> str:
    registry = app.state.services.get("project_registry_service", ProjectRegistryService)
    root = tmp_path / "game"
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    project = await registry.register(project_root=str(root), name="Platformer")
    return project.project_id


def _artifacts(app) -> ArtifactRegistryService:
    return app.state.services.get("artifact_registry_service", ArtifactRegistryService)


def _packages(app) -> PackagingService:
    return app.state.services.get("packaging_service", PackagingService)


def _provenance(app) -> BuildProvenanceService:
    return app.state.services.get("provenance_service", BuildProvenanceService)


def _verification(app) -> ArtifactVerificationService:
    return app.state.services.get("artifact_verification_service", ArtifactVerificationService)


def _smoke(app) -> SmokeTestService:
    return app.state.services.get("smoke_test_service", SmokeTestService)


def _digest(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _files(payload: bytes = b"GAME") -> list[dict]:
    return [
        {"path": "game.exe", "size": len(payload), "hash": "sha256:deadbeef"},
    ]


@pytest.mark.asyncio
async def test_artifact_registration_versioning_and_idempotency(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id = await _project(app, tmp_path)
        artifacts = _artifacts(app)
        first = await artifacts.register_artifact(
            project_id=project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="build/win/game.exe",
            files=_files(b"AAAA"),
            name="game.exe",
            format="exe",
        )
        assert first.artifact_version == 1
        again = await artifacts.register_artifact(
            project_id=project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="build/win/game.exe",
            files=_files(b"AAAA"),
            name="game.exe",
            format="exe",
        )
        assert again.artifact_id == first.artifact_id
        second = await artifacts.register_artifact(
            project_id=project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="build/win/game2.exe",
            files=[{"path": "game.exe", "size": 4, "hash": "sha256:cafebabe"}],
            name="game.exe",
            format="exe",
        )
        assert second.artifact_version == 2
        assert second.content_hash != first.content_hash
        assert await artifacts.verify_integrity(first.artifact_id, _files(b"AAAA")) is True
        with pytest.raises(ArtifactHashMismatch):
            await artifacts.verify_integrity(
                first.artifact_id,
                [{"path": "game.exe", "size": 4, "hash": "sha256:tampered"}],
            )


@pytest.mark.asyncio
async def test_artifact_verification_transitions(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id = await _project(app, tmp_path)
        artifacts = _artifacts(app)
        artifact = await artifacts.register_artifact(
            project_id=project_id,
            platform="LINUX",
            architecture="x86_64",
            storage_reference="build/linux/game",
            files=_files(),
        )
        with pytest.raises(BuildStateInvalid):
            await artifacts.transition_verification(artifact.artifact_id, "VERIFIED")
        verified = await artifacts.mark_verified(artifact.artifact_id)
        assert verified.verification_status == "VERIFIED"
        required = await artifacts.require_verified(artifact.artifact_id)
        assert required.artifact_id == artifact.artifact_id


@pytest.mark.asyncio
async def test_package_create_and_verify(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id = await _project(app, tmp_path)
        artifacts = _artifacts(app)
        packages = _packages(app)
        artifact = await artifacts.register_artifact(
            project_id=project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="build/win/game.exe",
            files=_files(),
            format="exe",
        )
        package = await packages.create_package(
            project_id=project_id, artifact_id=artifact.artifact_id, format="zip"
        )
        assert package.status == "CREATED"
        assert package.manifest["artifact_content_hash"] == artifact.content_hash
        verified = await packages.verify_package(package.package_id)
        assert verified.status == "VERIFIED"
        required = await packages.require_verified(package.package_id)
        assert required.package_id == package.package_id


@pytest.mark.asyncio
async def test_package_requires_files(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id = await _project(app, tmp_path)
        # 空清单与不存在的制品都必须被拒绝
        with pytest.raises(ValidationFailed):
            await _artifacts(app).register_artifact(
                project_id=project_id,
                platform="WINDOWS",
                architecture="x86_64",
                storage_reference="build/win/empty",
                files=[],
            )
        with pytest.raises(NotFoundError):
            await _packages(app).create_package(
                project_id=project_id, artifact_id="missing-artifact"
            )


@pytest.mark.asyncio
async def test_provenance_and_evidence_append_only(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id = await _project(app, tmp_path)
        provenance = _provenance(app)
        first = await provenance.record_provenance(
            project_id=project_id,
            build_id="bld-1",
            attempt_id="bat-1",
            source_revision="abc123",
            environment_fingerprint="sha256:env",
            inputs={"config": "hash"},
            outputs={"artifact": "sha256:out"},
        )
        repeat = await provenance.record_provenance(
            project_id=project_id,
            build_id="bld-1",
            attempt_id="bat-1",
            source_revision="different",
        )
        assert repeat.provenance_id == first.provenance_id
        assert repeat.source_revision == "abc123"
        listed = await provenance.list_provenance("bld-1")
        assert len(listed) == 1

        evidence = await provenance.add_evidence(
            project_id=project_id,
            evidence_type="verification",
            reference="campaign-1",
            details={"status": "PASSED"},
        )
        assert evidence.evidence_type == "verification"
        page = await provenance.list_evidence(project_id)
        assert page["total"] == 1
        candidate = await provenance.add_evidence(
            project_id=project_id,
            evidence_type="approval",
            release_candidate_id="rc-1",
            reference="approval-1",
        )
        by_candidate = await provenance.list_candidate_evidence("rc-1")
        assert [item.evidence_id for item in by_candidate] == [candidate.evidence_id]


@pytest.mark.asyncio
async def test_artifact_verify_uses_real_disk_content(tmp_path: Path) -> None:
    """TR-7.3：制品实际内容与登记哈希不符时不得标记 VERIFIED。"""

    async with _running(tmp_path) as app:
        project_id = await _project(app, tmp_path)
        root = tmp_path / "game"
        real_file = root / "build" / "game.exe"
        real_file.parent.mkdir(parents=True, exist_ok=True)
        real_file.write_bytes(b"REAL")
        artifacts = _artifacts(app)
        artifact = await artifacts.register_artifact(
            project_id=project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="build/game.exe",
            files=[{"path": "build/game.exe", "size": 4, "hash": _digest(b"REAL")}],
            format="exe",
        )

        real_file.write_bytes(b"EVIL")
        with pytest.raises(ArtifactHashMismatch):
            await _verification(app).verify_artifact(artifact.artifact_id, [])
        reloaded = await artifacts.get_artifact(artifact.artifact_id)
        assert reloaded.verification_status != "VERIFIED"


@pytest.mark.asyncio
async def test_artifact_verify_passes_when_disk_matches(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id = await _project(app, tmp_path)
        root = tmp_path / "game"
        real_file = root / "build" / "game.exe"
        real_file.parent.mkdir(parents=True, exist_ok=True)
        real_file.write_bytes(b"REAL")
        artifacts = _artifacts(app)
        artifact = await artifacts.register_artifact(
            project_id=project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="build/game.exe",
            files=[{"path": "build/game.exe", "size": 4, "hash": _digest(b"REAL")}],
            format="exe",
        )
        verified = await _verification(app).verify_artifact(artifact.artifact_id, [])
        assert verified.verification_status == "VERIFIED"


@pytest.mark.asyncio
async def test_package_creates_and_reads_real_zip(tmp_path: Path) -> None:
    """TR-7.3：交付包必须真实创建 ZIP 并读取校验；被篡改则拒绝。"""

    async with _running(tmp_path) as app:
        project_id = await _project(app, tmp_path)
        root = tmp_path / "game"
        real_file = root / "build" / "game.exe"
        real_file.parent.mkdir(parents=True, exist_ok=True)
        real_file.write_bytes(b"GAME")
        artifacts = _artifacts(app)
        packages = _packages(app)
        artifact = await artifacts.register_artifact(
            project_id=project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="build/game.exe",
            files=[{"path": "build/game.exe", "size": 4, "hash": _digest(b"GAME")}],
            format="exe",
        )
        destination = tmp_path / "dist" / "game.zip"
        package = await packages.create_package(
            project_id=project_id,
            artifact_id=artifact.artifact_id,
            format="zip",
            storage_reference=str(destination),
        )
        assert destination.is_file() and zipfile.is_zipfile(destination)
        assert (await packages.verify_package(package.package_id)).status == "VERIFIED"

        tampered = tmp_path / "dist" / "tampered.zip"
        package2 = await packages.create_package(
            project_id=project_id,
            artifact_id=artifact.artifact_id,
            format="zip",
            storage_reference=str(tampered),
        )
        tampered.write_bytes(b"not a zip")
        with pytest.raises(ArtifactHashMismatch):
            await packages.verify_package(package2.package_id)
        rejected = await packages.get_package(package2.package_id)
        assert rejected.status == "REJECTED"


@pytest.mark.asyncio
async def test_smoke_rejects_cross_project_artifact(tmp_path: Path) -> None:
    """TR-7.2：冒烟测试不得绑定其他项目的制品。"""

    async with _running(tmp_path) as app:
        project_a = await _project(app, tmp_path)
        registry = app.state.services.get("project_registry_service", ProjectRegistryService)
        other_root = tmp_path / "other"
        other_root.mkdir(parents=True, exist_ok=True)
        (other_root / "project.godot").write_text("[application]\n", encoding="utf-8")
        project_b = await registry.register(project_root=str(other_root), name="Other")
        artifacts = _artifacts(app)
        foreign = await artifacts.register_artifact(
            project_id=project_b.project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="build/win/game.exe",
            files=_files(),
            format="exe",
        )
        with pytest.raises(ValidationFailed):
            await _smoke(app).record_smoke_test(
                project_id=project_a,
                artifact_id=foreign.artifact_id,
                checks=[{"name": "launch", "status": "PASSED", "evidence_reference": "ev"}],
            )
