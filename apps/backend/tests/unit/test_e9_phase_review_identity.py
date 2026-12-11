"""Phase Review API 的审计身份必须取自已认证 principal，而非请求体（FR-19）。"""

from dataclasses import dataclass
from types import SimpleNamespace

from app.api.verification import decide_phase_review, submit_verification_phase_review
from app.schemas.verification import PhaseReviewDecisionRequest, PhaseReviewSubmitRequest


@dataclass
class _ReviewView:
    project_id: str = "prj_identity"


@dataclass
class _Submitted:
    review_id: str
    submitted_by: str


@dataclass
class _Decided:
    review_id: str
    decision: str
    actor_id: str
    comment: str


class _FakeVerificationService:
    def __init__(self) -> None:
        self.submitted_by: str | None = None
        self.decided_actor: str | None = None

    async def get_phase_review(self, review_id: str) -> _ReviewView:
        return _ReviewView()

    async def submit_phase_review(self, review_id: str, *, submitted_by: str | None = None):
        self.submitted_by = submitted_by
        return _Submitted(review_id, submitted_by or "")

    async def decide_phase_review(
        self,
        review_id: str,
        *,
        decision: str,
        actor_id: str,
        comment: str = "",
    ) -> _Decided:
        self.decided_actor = actor_id
        return _Decided(review_id, decision, actor_id, comment)


class _Services:
    def __init__(self, service: _FakeVerificationService) -> None:
        self._service = service

    def get(self, name: str, cls: object | None = None):
        return self._service

    def try_get(self, name: str):
        return None


def _request(service: _FakeVerificationService, client_id: str) -> SimpleNamespace:
    principal = SimpleNamespace(
        client_id=client_id,
        client_type="admin",
        session_id=None,
        role="admin",
    )
    return SimpleNamespace(
        state=SimpleNamespace(principal=principal),
        app=SimpleNamespace(state=SimpleNamespace(services=_Services(service))),
    )


async def test_phase_review_submit_uses_principal_identity() -> None:
    service = _FakeVerificationService()
    request = _request(service, "cli_trusted")
    payload = PhaseReviewSubmitRequest(submitted_by="cli_spoofed")

    result = await submit_verification_phase_review("rev_1", payload, request)

    assert service.submitted_by == "cli_trusted"
    assert result["submitted_by"] == "cli_trusted"


async def test_phase_review_decision_uses_principal_identity() -> None:
    service = _FakeVerificationService()
    request = _request(service, "cli_trusted")
    payload = PhaseReviewDecisionRequest(decision="ACCEPT", actor_id="cli_spoofed", comment="ok")

    result = await decide_phase_review("rev_1", payload, request)

    assert service.decided_actor == "cli_trusted"
    assert result["actor_id"] == "cli_trusted"
