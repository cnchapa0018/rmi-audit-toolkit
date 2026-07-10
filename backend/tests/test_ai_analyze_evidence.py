"""AIScoringEngine.analyze_evidence hardening — no network, mocked OpenAI client.

Covers: verdict normalization for images/PDFs, unsupported-mime manual review,
provider timeout (fail-closed: no credit), image downscaling before base64,
corrupt/oversized image fallback, and one end-to-end upload→verify→score flow.
"""
from __future__ import annotations

import base64
import io
import json
from datetime import date
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _reset_login_limiter():
    """Clear the shared per-username login rate limiter around each test
    (conftest reuses user1@example.com, so extra logins here would starve
    later test files of the 10/min budget)."""
    from security_utils import login_limiter
    login_limiter._hits.clear()
    yield
    login_limiter._hits.clear()


# ── Fakes ──────────────────────────────────────────────────────────────────

class _FakeCompletions:
    def __init__(self, outer):
        self._outer = outer

    def create(self, **kwargs):
        self._outer.calls.append(kwargs)
        if self._outer.exc is not None:
            raise self._outer.exc
        msg = SimpleNamespace(content=self._outer.content)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class FakeClient:
    """Stands in for openai.OpenAI — records calls, returns canned JSON."""

    def __init__(self, content: str | None = None, exc: Exception | None = None):
        self.calls: list[dict] = []
        self.content = content
        self.exc = exc
        self.chat = SimpleNamespace(completions=_FakeCompletions(self))


def _engine(monkeypatch, *, content=None, exc=None):
    from config import settings
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test")
    from ai_scoring import AIScoringEngine

    engine = AIScoringEngine()
    engine._client = FakeClient(content=content, exc=exc)
    return engine


def _png_bytes(width=32, height=32):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (180, 40, 40)).save(buf, format="PNG")
    return buf.getvalue()


_RELEVANT_JSON = json.dumps({
    "is_evidence": True,
    "verdict": "Relevant",  # mixed case on purpose — must normalize
    "reason": "CMMS dashboard screenshot showing PM compliance",
    "numeric_score": 4.2,
    "observations": "Shows scheduled vs completed PMs",
    "confidence": "HIGH",
    "key_findings": ["PM compliance tracked weekly"],
})


# ── Engine-level tests ─────────────────────────────────────────────────────

class TestAnalyzeEvidenceEngine:
    def test_image_relevant_verdict_normalized(self, monkeypatch):
        engine = _engine(monkeypatch, content=_RELEVANT_JSON)
        result = engine.analyze_evidence(
            question_text="Is PM compliance tracked?", question_code="WM.1-01",
            file_bytes=_png_bytes(), mime_type="image/png", filename="e.png",
        )
        assert result["verdict"] == "relevant"
        assert result["is_evidence"] is True
        assert result["numeric_score"] == 4.2
        assert result["analyzed_kind"] == "image"
        assert result["key_findings"] == ["PM compliance tracked weekly"]
        assert len(engine._client.calls) == 1

    def test_pdf_path_uses_extracted_text(self, monkeypatch):
        from ai_scoring import AIScoringEngine

        engine = _engine(monkeypatch, content=_RELEVANT_JSON)
        monkeypatch.setattr(
            AIScoringEngine, "_extract_pdf_text",
            staticmethod(lambda file_bytes, max_chars=8000: "PM procedure section 4.2"),
        )
        result = engine.analyze_evidence(
            question_text="Is there a PM procedure?", question_code="WM.1-01",
            file_bytes=b"%PDF-1.4 junk", mime_type="application/pdf", filename="e.pdf",
        )
        assert result["analyzed_kind"] == "pdf"
        assert result["verdict"] == "relevant"
        # The extracted text (not raw bytes) is what the model sees.
        prompt = engine._client.calls[0]["messages"][1]["content"]
        assert "PM procedure section 4.2" in prompt

    def test_unsupported_mime_manual_review_no_credit(self, monkeypatch):
        from api_v2 import _status_for_verdict
        from models_v2 import EvidenceStatus

        engine = _engine(monkeypatch, content=_RELEVANT_JSON)
        # gif is no longer in IMAGE_MIME_TYPES (config allowlist blocks it anyway)
        result = engine.analyze_evidence(
            question_text="?", question_code="WM.1-01",
            file_bytes=b"GIF89a....", mime_type="image/gif", filename="e.gif",
        )
        assert result["analyzed_kind"] == "unsupported"
        assert result["numeric_score"] is None
        assert "verdict" not in result  # no gate decision was made
        assert engine._client.calls == []  # never hit the API
        # Caller maps a missing verdict to 'unclear' → fail-closed, no credit.
        verdict = str(result.get("verdict") or "unclear")
        assert _status_for_verdict(verdict, True) == EvidenceStatus.PENDING_EVIDENCE

    def test_provider_timeout_fails_closed(self, monkeypatch):
        from api_v2 import _status_for_verdict
        from models_v2 import EvidenceStatus

        engine = _engine(monkeypatch, exc=TimeoutError("request timed out"))
        result = engine.analyze_evidence(
            question_text="?", question_code="WM.1-01",
            file_bytes=_png_bytes(), mime_type="image/png", filename="e.png",
        )
        assert result["numeric_score"] is None
        assert "verdict" not in result  # outage payload carries no verdict
        assert "AI analysis failed" in result["observations"]
        # An AI outage must dock, never credit: 'unclear' → PENDING_EVIDENCE.
        assert _status_for_verdict("unclear", True) == EvidenceStatus.PENDING_EVIDENCE

    def test_large_image_downscaled_before_send(self, monkeypatch):
        from PIL import Image

        engine = _engine(monkeypatch, content=_RELEVANT_JSON)
        result = engine.analyze_evidence(
            question_text="?", question_code="WM.1-01",
            file_bytes=_png_bytes(4000, 3000), mime_type="image/png", filename="big.png",
        )
        assert result["verdict"] == "relevant"

        # Inspect what was actually sent to the (mock) API.
        content = engine._client.calls[0]["messages"][1]["content"]
        data_url = content[1]["image_url"]["url"]
        assert data_url.startswith("data:image/jpeg;base64,")
        sent = base64.b64decode(data_url.split(",", 1)[1])
        img = Image.open(io.BytesIO(sent))
        assert max(img.size) <= 2048
        assert img.format == "JPEG"

    def test_large_transparent_png_composited_over_white(self, monkeypatch):
        from PIL import Image

        engine = _engine(monkeypatch, content=_RELEVANT_JSON)
        buf = io.BytesIO()
        # Fully transparent black RGBA: a bare convert("RGB") would composite
        # over BLACK and the JPEG would come out black; the downscaler must
        # composite over white so transparent screenshots stay legible.
        Image.new("RGBA", (4000, 3000), (0, 0, 0, 0)).save(buf, format="PNG")
        engine.analyze_evidence(
            question_text="?", question_code="WM.1-01",
            file_bytes=buf.getvalue(), mime_type="image/png", filename="t.png",
        )
        content = engine._client.calls[0]["messages"][1]["content"]
        sent = base64.b64decode(content[1]["image_url"]["url"].split(",", 1)[1])
        img = Image.open(io.BytesIO(sent))
        r, g, b = img.getpixel((img.width // 2, img.height // 2))[:3]
        assert min(r, g, b) >= 250, "transparent pixels must land on white"

    def test_corrupt_oversized_bytes_manual_review(self, monkeypatch):
        engine = _engine(monkeypatch, content=_RELEVANT_JSON)
        junk = b"\xff\x00" * (8 * 1024 * 1024)  # 16MB, not an image (> 15MB fallback cap)
        result = engine.analyze_evidence(
            question_text="?", question_code="WM.1-01",
            file_bytes=junk, mime_type="image/png", filename="huge.png",
        )
        assert result["analyzed_kind"] == "image"
        assert result["numeric_score"] is None
        assert "verdict" not in result  # manual review, no gate decision
        assert "Manual review" in result["observations"]
        assert engine._client.calls == []  # never sent to the API

    def test_small_image_sent_unchanged(self, monkeypatch):
        engine = _engine(monkeypatch, content=_RELEVANT_JSON)
        original = _png_bytes(64, 64)
        engine.analyze_evidence(
            question_text="?", question_code="WM.1-01",
            file_bytes=original, mime_type="image/png", filename="small.png",
        )
        content = engine._client.calls[0]["messages"][1]["content"]
        data_url = content[1]["image_url"]["url"]
        assert data_url.startswith("data:image/png;base64,")
        assert base64.b64decode(data_url.split(",", 1)[1]) == original


# ── End-to-end: upload → verify → score ────────────────────────────────────

def _setup(db_session, creator_id):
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
        evidence_required=True, is_active=True,
    )
    db_session.add(q); db_session.commit()
    return a, sd, q


class TestUploadVerifyScoreE2E:
    def test_relevant_upload_then_accept_lifts_cap(
        self, client, db_session, make_user, auth_headers, monkeypatch
    ):
        import api_v2

        creator = make_user()
        headers = auth_headers(creator)
        a, _sd, q = _setup(db_session, creator[0].id)

        # 1. Answer the question with a 5 — capped until evidence is accepted.
        resp = client.post(
            f"/api/v2/assessments/{a.id}/responses",
            json={"question_id": q.id, "numeric_score": 5},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_status"] == "pending_evidence"

        # 2. Upload evidence; the AI gate (mocked) says 'relevant'.
        def fake_gate(question, file_bytes, mime, filename):
            return {
                "verdict": "relevant", "is_evidence": True, "numeric_score": 4.0,
                "observations": "CMMS screenshot", "reason": "CMMS screenshot",
                "confidence": "HIGH", "key_findings": ["tracked weekly"],
            }

        monkeypatch.setattr(api_v2, "_run_evidence_gate", fake_gate)
        resp = client.post(
            f"/api/v2/assessments/{a.id}/responses/{q.id}/evidence",
            files={"file": ("e.png", _png_bytes(), "image/png")},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["evidence_status"] == "pending_verification"
        assert body["ai_verdict"] == "relevant"
        assert body["key_findings"] == ["tracked weekly"]

        # Still capped: AI relevance alone must not lift the cap.
        resp = client.post(f"/api/v2/assessments/{a.id}/calculate-scores", headers=headers)
        assert resp.status_code == 200, resp.text
        capped = resp.json()["domains"]["WC"]["subdomains"]["WC.1"]["final_score"]
        assert capped == 3.0

        # 3. Human reviewer accepts → cap lifts.
        resp = client.patch(
            f"/api/v2/assessments/{a.id}/responses/{q.id}/evidence-status",
            json={"status": "accepted"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["evidence_status"] == "accepted"

        resp = client.post(f"/api/v2/assessments/{a.id}/calculate-scores", headers=headers)
        assert resp.status_code == 200, resp.text
        lifted = resp.json()["domains"]["WC"]["subdomains"]["WC.1"]["final_score"]
        assert lifted == 5.0
