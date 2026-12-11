"""E10-T10 / T12 / T15 / T16 签名、审批、发布与本地交付集成测试。"""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from bootstrap.application import create_app
from config.settings import load_settings
from core.errors import (
    DistributionInvalid,
    ReleaseApprovalMismatch,
    ReleaseApprovalRequired,
    ReleaseStateInvalid,
    SigningInvalid,
    SigningUnknown,
)
from modules.build_release.artifacts import ArtifactRegistryService
from modules.build_release.distribution import LocalDistributionAdapter
from modules.build_release.packaging import PackagingService
from modules.build_release.release_approvals import ReleaseApprovalService
from modules.build_release.release_candidates import ReleaseCandidateService
from modules.build_release.release_manager import ReleaseManagerService
from modules.build_release.signing import SigningOutcome, SigningService
from modules.build_release.smoke_test import SmokeTestService
from modules.project_registry.service import ProjectRegistryService


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'e10release.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        yield app


def _service(app, key: str, default):
    return app.state.services.get(key, default)


async def _project(app, tmp_path: Path) -> tuple[str, Path]:
    registry = _service(app, "project_registry_service", ProjectRegistryService)
    root = tmp_path / "game"
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    project = await registry.register(project_root=str(root), name="Platformer")
    return project.project_id, root


def _digest(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


async def _artifact(app, project_id: str, root: Path, payload: bytes = b"GAME"):
    (root / "build").mkdir(parents=True, exist_ok=True)
    (root / "build" / "game.exe").write_bytes(payload)
    files = [
        {
            "path": "build/game.exe",
            "size": len(payload),
            "hash": _digest(payload),
        }
    ]
    artifacts = _service(app, "artifact_registry_service", ArtifactRegistryService)
    artifact = await artifacts.register_artifact(
        project_id=project_id,
        platform="WINDOWS",
        architecture="x86_64",
        storage_reference="build/game.exe",
        files=files,
        format="exe",
    )
    return await artifacts.mark_verified(artifact.artifact_id)


async def _ready_candidate(app, project_id: str, artifact_id: str):
    packages = _service(app, "packaging_service", PackagingService)
    package = await packages.create_package(
        project_id=project_id, artifact_id=artifact_id, format="zip"
    )
    await packages.verify_package(package.package_id)
    candidates = _service(app, "release_candidate_service", ReleaseCandidateService)
    candidate = await candidates.create_candidate(
        project_id=project_id,
        version="1.0.0",
        artifact_id=artifact_id,
        package_id=package.package_id,
    )
    smoke = _service(app, "smoke_test_service", SmokeTestService)
    await smoke.record_smoke_test(
        project_id=project_id,
        artifact_id=artifact_id,
        checks=[{"name": "launch", "status": "PASSED", "evidence_reference": "ev-launch"}],
    )
    result = await candidates.validate_candidate(candidate.release_candidate_id)
    assert result.ready is True
    return candidate


class _FakeSigningAdapter:
    def __init__(self, outcome: SigningOutcome) -> None:
        self._outcome = outcome

    async def sign(self, *, profile, artifact) -> SigningOutcome:
        return self._outcome


@pytest.mark.asyncio
async def test_signing_profile_and_attempt(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id, root = await _project(app, tmp_path)
        signing = _service(app, "signing_service", SigningService)
        with pytest.raises(SigningInvalid):
            await signing.register_profile(
                project_id=project_id,
                platform="WINDOWS",
                signing_method="signtool",
                credential_reference="password=hunter2",
            )
        profile = await signing.register_profile(
            project_id=project_id,
            platform="WINDOWS",
            signing_method="signtool",
            certificate_reference="keychain://win/cert",
            credential_reference="keychain://win/key",
        )
        assert profile.status == "ACTIVE"

        artifact = await _artifact(app, project_id, root)
        attempt = await signing.sign_artifact(
            artifact_id=artifact.artifact_id,
            signing_profile_id=profile.signing_profile_id,
            adapter=_FakeSigningAdapter(
                SigningOutcome(
                    status="SUCCEEDED",
                    tool_version="signtool 1.0",
                    certificate_fingerprint="sha256:cert",
                    verified=True,
                )
            ),
        )
        assert attempt.status == "SUCCEEDED"
        assert attempt.verified is True
        required = await signing.require_signed(artifact.artifact_id)
        assert required.signing_attempt_id == attempt.signing_attempt_id


@pytest.mark.asyncio
async def test_signing_unknown_requires_reconciliation(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id, root = await _project(app, tmp_path)
        signing = _service(app, "signing_service", SigningService)
        profile = await signing.register_profile(
            project_id=project_id, platform="WINDOWS", signing_method="signtool"
        )
        artifact = await _artifact(app, project_id, root)
        attempt = await signing.sign_artifact(
            artifact_id=artifact.artifact_id,
            signing_profile_id=profile.signing_profile_id,
            adapter=_FakeSigningAdapter(SigningOutcome(status="UNKNOWN")),
        )
        assert attempt.status == "UNKNOWN"
        with pytest.raises(SigningUnknown):
            await signing.sign_artifact(
                artifact_id=artifact.artifact_id,
                signing_profile_id=profile.signing_profile_id,
            )
        reconciled = await signing.reconcile_attempt(
            attempt.signing_attempt_id, succeeded=True, certificate_fingerprint="sha256:cert"
        )
        assert reconciled.status == "SUCCEEDED"
        assert reconciled.verified is True


@pytest.mark.asyncio
async def test_release_requires_approval_binding(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id, root = await _project(app, tmp_path)
        artifact = await _artifact(app, project_id, root)
        candidate = await _ready_candidate(app, project_id, artifact.artifact_id)
        approvals = _service(app, "release_approval_service", ReleaseApprovalService)
        approval = await approvals.request_approval(
            release_candidate_id=candidate.release_candidate_id,
            distribution_channel="LOCAL_EXPORT",
        )
        assert approval.status == "PENDING"
        with pytest.raises(ReleaseApprovalRequired):
            await approvals.require_approved(approval.approval_id)

        approved = await approvals.approve(approval.approval_id, approved_by="owner-1")
        assert approved.status == "APPROVED"
        assert approved.approved_by == "owner-1"

        releases = _service(app, "release_manager_service", ReleaseManagerService)
        with pytest.raises(ReleaseApprovalMismatch):
            await releases.create_release(
                release_candidate_id=candidate.release_candidate_id,
                approval_id=approval.approval_id,
                channel="LOCAL",
            )


@pytest.mark.asyncio
async def test_local_release_lifecycle(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id, root = await _project(app, tmp_path)
        artifact = await _artifact(app, project_id, root)
        candidate = await _ready_candidate(app, project_id, artifact.artifact_id)
        approvals = _service(app, "release_approval_service", ReleaseApprovalService)
        approval = await approvals.request_approval(
            release_candidate_id=candidate.release_candidate_id,
            distribution_channel="LOCAL_EXPORT",
        )
        await approvals.approve(approval.approval_id, approved_by="owner-1")

        releases = _service(app, "release_manager_service", ReleaseManagerService)
        release = await releases.create_release(
            release_candidate_id=candidate.release_candidate_id,
            approval_id=approval.approval_id,
            channel="LOCAL_EXPORT",
        )
        assert release.status == "PENDING"
        with pytest.raises(ReleaseStateInvalid):
            await releases.start_release(release.release_id, target_reference=str(tmp_path))

        authorized = await releases.authorize_release(release.release_id)
        assert authorized.status == "AUTHORIZED"

        target = tmp_path / "delivery"
        target.mkdir()
        published = await releases.start_release(release.release_id, target_reference=str(target))
        assert published.status == "PUBLISHED"
        delivered = target / "game.exe"
        assert delivered.exists()

        repeated = await releases.start_release(release.release_id, target_reference=str(target))
        assert repeated.status == "PUBLISHED"
        operations = await releases.list_operations(release.release_id)
        assert len(operations) == 1
        assert operations[0].operation_status == "SUCCEEDED"

        verified = await releases.verify_release(release.release_id)
        assert verified.status == "COMPLETED"

        rolled_back = await releases.rollback_release(release.release_id)
        assert rolled_back.status == "ROLLED_BACK"


@pytest.mark.asyncio
async def test_local_release_withdraw_removes_delivery(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        project_id, root = await _project(app, tmp_path)
        artifact = await _artifact(app, project_id, root)
        candidate = await _ready_candidate(app, project_id, artifact.artifact_id)
        approvals = _service(app, "release_approval_service", ReleaseApprovalService)
        approval = await approvals.request_approval(
            release_candidate_id=candidate.release_candidate_id,
            distribution_channel="LOCAL",
        )
        await approvals.approve(approval.approval_id, approved_by="owner-1")
        releases = _service(app, "release_manager_service", ReleaseManagerService)
        release = await releases.create_release(
            release_candidate_id=candidate.release_candidate_id,
            approval_id=approval.approval_id,
            channel="LOCAL",
        )
        await releases.authorize_release(release.release_id)
        target = tmp_path / "withdraw"
        target.mkdir()
        published = await releases.start_release(release.release_id, target_reference=str(target))
        assert published.status == "PUBLISHED"
        delivered = target / "game.exe"
        assert delivered.exists()

        withdrawn = await releases.withdraw_release(release.release_id)
        assert withdrawn.status == "WITHDRAWN"
        assert not delivered.exists()


@pytest.mark.asyncio
async def test_release_rejects_source_path_escape(tmp_path: Path) -> None:
    """TR-8.1：交付源路径含 .. 逃逸项目目录时必须拒绝。"""

    async with _running(tmp_path) as app:
        project_id, _root = await _project(app, tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir(parents=True, exist_ok=True)
        payload = b"EVIL"
        (outside / "evil.exe").write_bytes(payload)
        artifacts = _service(app, "artifact_registry_service", ArtifactRegistryService)
        artifact = await artifacts.register_artifact(
            project_id=project_id,
            platform="WINDOWS",
            architecture="x86_64",
            storage_reference="../outside/evil.exe",
            files=[{"path": "../outside/evil.exe", "size": len(payload), "hash": _digest(payload)}],
            format="exe",
        )
        artifact = await artifacts.mark_verified(artifact.artifact_id)
        candidate = await _ready_candidate(app, project_id, artifact.artifact_id)
        approvals = _service(app, "release_approval_service", ReleaseApprovalService)
        approval = await approvals.request_approval(
            release_candidate_id=candidate.release_candidate_id,
            distribution_channel="LOCAL_EXPORT",
        )
        await approvals.approve(approval.approval_id, approved_by="owner-1")
        releases = _service(app, "release_manager_service", ReleaseManagerService)
        release = await releases.create_release(
            release_candidate_id=candidate.release_candidate_id,
            approval_id=approval.approval_id,
            channel="LOCAL_EXPORT",
        )
        await releases.authorize_release(release.release_id)
        target = tmp_path / "delivery"
        target.mkdir()
        with pytest.raises(DistributionInvalid):
            await releases.start_release(release.release_id, target_reference=str(target))
        assert not (target / "evil.exe").exists()


@pytest.mark.asyncio
async def test_distribution_digest_mismatch_fails(tmp_path: Path, monkeypatch) -> None:
    """TR-8.2：复制后内容与源制品摘要不一致时必须失败，不得假成功。"""

    from modules.build_release import distribution as distribution_module

    source = tmp_path / "source.exe"
    source.write_bytes(b"GOOD")
    target = tmp_path / "out"
    target.mkdir()

    def _tampered_copy(_src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"TAMPERED")

    monkeypatch.setattr(distribution_module.shutil, "copy2", _tampered_copy)
    result = await LocalDistributionAdapter().submit_release(
        source_path=source, target_reference=str(target), version="1.0.0"
    )
    assert result.status == "FAILED"
