"""Human evidence-verification endpoint + fail-closed regressions.

Covers PATCH /api/v2/assessments/{id}/responses/{qid}/evidence-status:
the ONLY writer of EvidenceStatus.ACCEPTED (which lifts the 3.0 scoring cap)
and of evidence_grade. Also locks in that a raw POST /responses can never
self-mark evidence as accepted, and that re-saving an answer preserves the
evidence lifecycle state — except that raising the claimed score above what
was reviewed demotes ACCEPTED back to PENDING_VERIFICATION (fail-closed).
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest


@pytest.fixture(autouse=True)
def _reset_login_limiter():
    """The in-process login limiter keys on (ip, username); conftest reuses
    user1@example.com across tests, so a file with many logins would trip the
    10/min budget for the whole suite. Clear it around each test here."""
    from security_utils import login_limiter
    login_limiter._hits.clear()
    yield
    login_limiter._hits.clear()


def _setup(db_session, creator_id, *, evidence_required=True):
    """Assessment + domain/subdomain + one question. Returns (assessment, sd, q)."""
    from models_v2 import (
        AssessmentMode, AssessmentV2, Domain, DomainType, QuestionV2,
        Subdomain, TargetRoleV2,
    )

    a = AssessmentV2(
        client_name="ACME", site_name="Plant A",
        assessment_mode=AssessmentMode.STANDARD, assessment_date=date.today(),
        status="in_progress", creator_id=creator_id,
    )
    db_session.add(a); db_session.flush()
    dom = Domain(code="WC", name="Workforce", description="", display_order=1)
    db_session.add(dom); db_session.flush()
    sd = Subdomain(domain_id=dom.id, code="WC.1", name="Tech", display_order=1)
    db_session.add(sd); db_session.flush()
    q = QuestionV2(
        subdomain_id=sd.id, question_code="WC.1-01", question_text="?",
        question_type="likert", domain=DomainType.WC,
        target_role=TargetRoleV2.TECHNICIAN, weight=1.0,
        scoring_rubric={"1": "no", "5": "yes"}, is_critical=False,
        evidence_required=evidence_required, is_active=True,
    )
    db_session.add(q); db_session.commit()
    return a, sd, q


def _make_response(db_session, *, assessment_id, question_id, score=5.0,
                   status="pending_verification", with_file=True, grade=None):
    from models_v2 import EvidenceStatus, ResponseV2

    r = ResponseV2(
        assessment_id=assessment_id, question_id=question_id,
        numeric_score=score, respondent_role=None, is_draft=False, is_na=False,
        evidence_status=EvidenceStatus(status), evidence_grade=grade,
        evidence_file_path="/uploads/assessments/1/evidence/e.png" if with_file else None,
        evidence_filename="e.png" if with_file else None,
        evidence_mime="image/png" if with_file else None,
    )
    db_session.add(r); db_session.commit(); db_session.refresh(r)
    return r


def _url(assessment_id, question_id):
    return f"/api/v2/assessments/{assessment_id}/responses/{question_id}/evidence-status"


def _add_member(db_session, assessment_id, user_id):
    from models_extra import AssessmentMember

    m = AssessmentMember(
        assessment_table="v2", assessment_id=assessment_id,
        user_id=user_id, role="contributor",
    )
    db_session.add(m); db_session.commit()
    return m


class TestAcceptLiftsCap:
    def test_creator_accept_lifts_cap_end_to_end(self, client, db_session, make_user, auth_headers):
        from scoring_engine_v2 import ScoringEngineV2

        creator = make_user()
        a, sd, q = _setup(db_session, creator[0].id)
        r = _make_response(db_session, assessment_id=a.id, question_id=q.id,
                           score=5.0, status="pending_verification", with_file=True)

        engine = ScoringEngineV2(db_session)
        before = engine._score_subdomain(a.id, sd, a.assessment_mode)
        assert before["final_score"] == 3.0  # capped: not yet human-accepted

        resp = client.patch(_url(a.id, q.id), json={"status": "accepted"},
                            headers=auth_headers(creator))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["evidence_status"] == "accepted"
        assert body["evidence_grade"] == "A"  # default grade
        assert body["question_id"] == q.id

        db_session.refresh(r)
        after = ScoringEngineV2(db_session)._score_subdomain(a.id, sd, a.assessment_mode)
        assert after["evidence_blocked"] == 0
        assert after["final_score"] == 5.0  # cap lifted by human acceptance

    def test_accept_with_grade_applies_grade(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id)

        resp = client.patch(_url(a.id, q.id),
                            json={"status": "accepted", "evidence_grade": "C"},
                            headers=auth_headers(creator))
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_grade"] == "C"


class TestAccessControl:
    def test_member_can_accept(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        member = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _add_member(db_session, a.id, member[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id)

        resp = client.patch(_url(a.id, q.id), json={"status": "accepted"},
                            headers=auth_headers(member))
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_status"] == "accepted"

    def test_non_member_403(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        outsider = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id)

        resp = client.patch(_url(a.id, q.id), json={"status": "accepted"},
                            headers=auth_headers(outsider))
        assert resp.status_code == 403

    def test_finalized_assessment_403(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id)
        a.finalized_at = datetime.utcnow()
        db_session.commit()

        resp = client.patch(_url(a.id, q.id), json={"status": "accepted"},
                            headers=auth_headers(creator))
        assert resp.status_code == 403


class TestFailClosedGuards:
    def test_accept_without_file_409(self, client, db_session, make_user, auth_headers):
        """No file, no credit — even from pending_verification."""
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id,
                       status="pending_verification", with_file=False)

        resp = client.patch(_url(a.id, q.id), json={"status": "accepted"},
                            headers=auth_headers(creator))
        assert resp.status_code == 409

    def test_pending_evidence_without_file_all_targets_409(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id,
                       status="pending_evidence", with_file=False)

        for target in ("accepted", "rejected", "pending_verification"):
            resp = client.patch(_url(a.id, q.id), json={"status": target},
                                headers=auth_headers(creator))
            assert resp.status_code == 409, f"{target}: {resp.text}"

    def test_pending_evidence_with_file_can_be_verified(self, client, db_session, make_user, auth_headers):
        """Human overrides an AI-unsure verdict when a file is on record."""
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id,
                       status="pending_evidence", with_file=True)

        resp = client.patch(_url(a.id, q.id), json={"status": "pending_verification"},
                            headers=auth_headers(creator))
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_status"] == "pending_verification"

    def test_not_evidence_required_question_409(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id, evidence_required=False)
        _make_response(db_session, assessment_id=a.id, question_id=q.id,
                       status="not_required", with_file=True)

        resp = client.patch(_url(a.id, q.id), json={"status": "accepted"},
                            headers=auth_headers(creator))
        assert resp.status_code == 409

    def test_not_required_row_status_409(self, client, db_session, make_user, auth_headers):
        """Legacy row stuck at not_required on an evidence-required question."""
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id, evidence_required=True)
        _make_response(db_session, assessment_id=a.id, question_id=q.id,
                       status="not_required", with_file=True)

        resp = client.patch(_url(a.id, q.id), json={"status": "rejected"},
                            headers=auth_headers(creator))
        assert resp.status_code == 409

    def test_unknown_status_422(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id)

        for bad in ("bogus", "pending_evidence", "not_required", ""):
            resp = client.patch(_url(a.id, q.id), json={"status": bad},
                                headers=auth_headers(creator))
            assert resp.status_code == 422, f"{bad!r}: {resp.status_code}"

    def test_bad_grade_422(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id)

        resp = client.patch(_url(a.id, q.id),
                            json={"status": "accepted", "evidence_grade": "F"},
                            headers=auth_headers(creator))
        assert resp.status_code == 422


class TestTransitions:
    def test_rejected_to_accepted_requires_note(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id, status="rejected")

        resp = client.patch(_url(a.id, q.id), json={"status": "accepted"},
                            headers=auth_headers(creator))
        assert resp.status_code == 409  # no note

        resp = client.patch(_url(a.id, q.id),
                            json={"status": "accepted", "note": "Verified with site manager"},
                            headers=auth_headers(creator))
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_status"] == "accepted"

    def test_rejected_to_pending_verification_allowed(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id, status="rejected")

        resp = client.patch(_url(a.id, q.id), json={"status": "pending_verification"},
                            headers=auth_headers(creator))
        assert resp.status_code == 200

    def test_revoke_clears_grade(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        r = _make_response(db_session, assessment_id=a.id, question_id=q.id,
                           status="accepted", grade="B")

        resp = client.patch(_url(a.id, q.id), json={"status": "pending_verification"},
                            headers=auth_headers(creator))
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_grade"] is None
        db_session.refresh(r)
        assert r.evidence_grade is None
        assert r.evidence_status.value == "pending_verification"

    def test_same_status_noop_returns_200(self, client, db_session, make_user, auth_headers):
        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        r = _make_response(db_session, assessment_id=a.id, question_id=q.id,
                           status="accepted", grade="B")

        resp = client.patch(_url(a.id, q.id), json={"status": "accepted"},
                            headers=auth_headers(creator))
        assert resp.status_code == 200
        # No-op must not touch the existing grade.
        assert resp.json()["evidence_grade"] == "B"
        db_session.refresh(r)
        assert r.evidence_grade == "B"

    def test_audit_row_written_with_from_to(self, client, db_session, make_user, auth_headers):
        from models_extra import AuditLog

        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        _make_response(db_session, assessment_id=a.id, question_id=q.id,
                       status="pending_verification")

        resp = client.patch(_url(a.id, q.id),
                            json={"status": "accepted", "evidence_grade": "B"},
                            headers=auth_headers(creator))
        assert resp.status_code == 200

        row = (
            db_session.query(AuditLog)
            .filter(AuditLog.action == "response.evidence.verify")
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert row is not None
        assert row.actor_email == creator[0].email
        details = json.loads(row.details)
        assert details["from_status"] == "pending_verification"
        assert details["to_status"] == "accepted"
        assert details["grade"] == "B"
        assert details["question_id"] == q.id


class TestUpsertRegressions:
    """A raw POST /responses must never mint or launder evidence credit."""

    def test_client_supplied_accepted_is_ignored(self, client, db_session, make_user, auth_headers):
        from models_v2 import EvidenceStatus, ResponseV2

        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)

        resp = client.post(
            f"/api/v2/assessments/{a.id}/responses",
            json={"question_id": q.id, "numeric_score": 5,
                  "evidence_status": "accepted", "evidence_grade": "A"},
            headers=auth_headers(creator),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_status"] == "pending_evidence"

        row = db_session.query(ResponseV2).filter(
            ResponseV2.assessment_id == a.id, ResponseV2.question_id == q.id
        ).first()
        assert row.evidence_status == EvidenceStatus.PENDING_EVIDENCE
        assert row.evidence_grade is None

    def test_resave_preserves_lifecycle_status_and_grade(self, client, db_session, make_user, auth_headers):
        # NOTE: re-saves use an EQUAL score (4 → 4) here. Raising the score
        # above the reviewed claim intentionally demotes ACCEPTED — see
        # TestResaveScoreVsAccepted for that fail-closed rule.
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        r = _make_response(db_session, assessment_id=a.id, question_id=q.id,
                           score=4.0, status="pending_evidence")
        headers = auth_headers(creator)

        for status, grade in (
            ("rejected", None),
            ("pending_evidence", None),
            ("pending_verification", None),
            ("accepted", "B"),
        ):
            r.evidence_status = EvidenceStatus(status)
            r.evidence_grade = grade
            r.numeric_score = 4.0
            db_session.commit()

            resp = client.post(
                f"/api/v2/assessments/{a.id}/responses",
                json={"question_id": q.id, "numeric_score": 4,
                      "evidence_status": "not_required"},
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            db_session.refresh(r)
            assert r.evidence_status == EvidenceStatus(status), status
            assert r.evidence_grade == grade, status
            assert r.numeric_score == 4.0

    def test_resave_client_status_cannot_launder_rejected(self, client, db_session, make_user, auth_headers):
        """Explicitly posting pending_verification over a REJECTED row is ignored."""
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, _sd, q = _setup(db_session, creator[0].id)
        r = _make_response(db_session, assessment_id=a.id, question_id=q.id,
                           status="rejected")

        resp = client.post(
            f"/api/v2/assessments/{a.id}/responses",
            json={"question_id": q.id, "numeric_score": 5,
                  "evidence_status": "pending_verification"},
            headers=auth_headers(creator),
        )
        assert resp.status_code == 200, resp.text
        db_session.refresh(r)
        assert r.evidence_status == EvidenceStatus.REJECTED


class TestResaveScoreVsAccepted:
    """FAIL-CLOSED: acceptance vouches for the claim that was reviewed.

    A member must not accept evidence for a "3", then re-save a "5" and keep
    the lifted scoring cap without re-review. Raising the score demotes the
    row to PENDING_VERIFICATION and clears the grade; equal-or-lower re-saves
    keep ACCEPTED (lowering a claim is fail-safe).
    """

    def _accepted_row(self, db_session, creator_id, *, score=3.0):
        a, _sd, q = _setup(db_session, creator_id)
        r = _make_response(db_session, assessment_id=a.id, question_id=q.id,
                           score=score, status="accepted", grade="B")
        return a, q, r

    def _resave(self, client, headers, assessment_id, question_id, score):
        return client.post(
            f"/api/v2/assessments/{assessment_id}/responses",
            json={"question_id": question_id, "numeric_score": score},
            headers=headers,
        )

    def test_equal_score_resave_keeps_accepted_and_grade(self, client, db_session, make_user, auth_headers):
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, q, r = self._accepted_row(db_session, creator[0].id, score=3.0)

        resp = self._resave(client, auth_headers(creator), a.id, q.id, 3)
        assert resp.status_code == 200, resp.text
        db_session.refresh(r)
        assert r.evidence_status == EvidenceStatus.ACCEPTED
        assert r.evidence_grade == "B"

    def test_lower_score_resave_keeps_accepted_and_grade(self, client, db_session, make_user, auth_headers):
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, q, r = self._accepted_row(db_session, creator[0].id, score=3.0)

        resp = self._resave(client, auth_headers(creator), a.id, q.id, 2)
        assert resp.status_code == 200, resp.text
        db_session.refresh(r)
        assert r.evidence_status == EvidenceStatus.ACCEPTED
        assert r.evidence_grade == "B"
        assert r.numeric_score == 2.0

    def test_higher_score_resave_demotes_to_pending_verification(self, client, db_session, make_user, auth_headers):
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, q, r = self._accepted_row(db_session, creator[0].id, score=3.0)

        resp = self._resave(client, auth_headers(creator), a.id, q.id, 5)
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_status"] == "pending_verification"
        db_session.refresh(r)
        assert r.evidence_status == EvidenceStatus.PENDING_VERIFICATION
        assert r.evidence_grade is None  # re-verification cycle: grade is void
        assert r.numeric_score == 5.0

    def test_accepted_row_with_null_score_demotes_on_any_score(self, client, db_session, make_user, auth_headers):
        """Existing None score is treated as always-lower — any numeric claim
        over an unreviewed-None baseline needs re-verification."""
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, q, r = self._accepted_row(db_session, creator[0].id, score=None)

        resp = self._resave(client, auth_headers(creator), a.id, q.id, 1)
        assert resp.status_code == 200, resp.text
        db_session.refresh(r)
        assert r.evidence_status == EvidenceStatus.PENDING_VERIFICATION
        assert r.evidence_grade is None


class TestAnalyzeDoesNotDemoteAccepted:
    def _prep_accepted_with_real_file(self, db_session, tmp_path, creator_id):
        a, _sd, q = _setup(db_session, creator_id)
        r = _make_response(db_session, assessment_id=a.id, question_id=q.id,
                           status="accepted", grade="A")
        f = tmp_path / "evidence.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\nfakebytes")
        r.evidence_file_path = str(f)  # local backend: plain absolute path
        db_session.commit()
        return a, q, r

    def _mock_engine(self, monkeypatch, verdict):
        from config import settings
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test")

        import ai_scoring

        def fake_analyze(self, **kwargs):
            return {
                "numeric_score": None, "observations": "re-run", "confidence": "LOW",
                "key_findings": [], "analyzed_kind": "image",
                "is_evidence": None, "verdict": verdict, "reason": "re-run",
            }

        monkeypatch.setattr(ai_scoring.AIScoringEngine, "analyze_evidence", fake_analyze)

    def test_unclear_rerun_keeps_accepted(self, client, db_session, make_user, auth_headers,
                                          monkeypatch, tmp_path):
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, q, r = self._prep_accepted_with_real_file(db_session, tmp_path, creator[0].id)
        self._mock_engine(monkeypatch, "unclear")

        resp = client.post(
            f"/api/v2/assessments/{a.id}/responses/{q.id}/analyze-evidence",
            headers=auth_headers(creator),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_status"] == "accepted"
        db_session.refresh(r)
        assert r.evidence_status == EvidenceStatus.ACCEPTED
        assert r.evidence_grade == "A"  # human grade survives an unsure re-run

    def test_irrelevant_rerun_demotes_accepted(self, client, db_session, make_user, auth_headers,
                                               monkeypatch, tmp_path):
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, q, r = self._prep_accepted_with_real_file(db_session, tmp_path, creator[0].id)
        self._mock_engine(monkeypatch, "irrelevant")

        resp = client.post(
            f"/api/v2/assessments/{a.id}/responses/{q.id}/analyze-evidence",
            headers=auth_headers(creator),
        )
        assert resp.status_code == 200, resp.text
        db_session.refresh(r)
        assert r.evidence_status == EvidenceStatus.REJECTED
        assert r.evidence_grade is None

    def test_finalized_assessment_403_and_status_unchanged(self, client, db_session, make_user,
                                                           auth_headers, monkeypatch, tmp_path):
        """Analyze mutates evidence_status, so it must honor the finalized
        guard like its upload/delete/verify siblings."""
        from models_v2 import EvidenceStatus

        creator = make_user()
        a, q, r = self._prep_accepted_with_real_file(db_session, tmp_path, creator[0].id)
        # 'irrelevant' would demote ACCEPTED → REJECTED if the guard failed.
        self._mock_engine(monkeypatch, "irrelevant")
        a.finalized_at = datetime.utcnow()
        db_session.commit()

        resp = client.post(
            f"/api/v2/assessments/{a.id}/responses/{q.id}/analyze-evidence",
            headers=auth_headers(creator),
        )
        assert resp.status_code == 403, resp.text
        db_session.refresh(r)
        assert r.evidence_status == EvidenceStatus.ACCEPTED
        assert r.evidence_grade == "A"
