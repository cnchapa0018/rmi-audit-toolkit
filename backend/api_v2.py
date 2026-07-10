"""
RMI vNext API v2 Router
All new endpoints under /api/v2/
v1 endpoints remain untouched at root.
"""
import logging
import os
import tempfile
from datetime import datetime, date
from typing import Optional
import json

from fastapi import (
    APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import audit
import storage
from auth import get_current_user
from database import get_db
from models import User
from models_v2 import (
    AssessmentV2, ResponseV2, QuestionV2, SubdomainScore,
    Domain, Subdomain,
    CMMSUploadV2,
    AssessmentMode, IndustryModule, EvidenceStatus, TargetRoleV2,
)
from rbac import filter_v2_visible, get_v2_assessment_or_403
from scoring_engine_v2 import ScoringEngineV2
from routing_engine import RoutingEngine
from benchmarking_engine import BenchmarkingEngine
from practice_engine import PracticeEngine
from security_utils import (
    save_upload,
    assessment_upload_subdir,
    materialize_local,
)
from storage import StoredObject

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2", tags=["vNext"])


# ═══════════════════════════════════════════
#  Pydantic Schemas
# ═══════════════════════════════════════════

class AssessmentCreate(BaseModel):
    organization_name: str
    site_name: str
    assessment_mode: str = "standard"
    assessment_date: Optional[str] = None
    industry_module: Optional[str] = None
    region: Optional[str] = None
    employee_count: Optional[int] = None
    lead_assessor: Optional[str] = None


class AssessmentResponse(BaseModel):
    id: int
    organization_name: str
    site_name: str
    assessment_mode: str
    industry_module: Optional[str]
    overall_rmi: Optional[float]
    maturity_level: Optional[str]
    confidence_score: Optional[float]
    assessment_date: Optional[str]
    status: str

    class Config:
        from_attributes = True


class QuestionResponseCreate(BaseModel):
    question_id: int
    numeric_score: Optional[float] = None
    text_response: Optional[str] = None
    respondent_role: Optional[str] = None
    respondent_name: Optional[str] = None
    is_na: bool = False
    is_draft: bool = False
    evidence_status: str = "not_required"
    evidence_grade: Optional[str] = None
    notes: Optional[str] = None


class EvidenceStatusUpdate(BaseModel):
    """Body for the human evidence-verification endpoint."""
    status: str
    evidence_grade: Optional[str] = None
    note: Optional[str] = None


class ModeUpgrade(BaseModel):
    new_mode: str


# ═══════════════════════════════════════════
#  Health
# ═══════════════════════════════════════════

@router.get("/health")
def health():
    return {"status": "ok", "version": "2.0", "framework": "RMI vNext"}


# ═══════════════════════════════════════════
#  Framework Structure
# ═══════════════════════════════════════════

@router.get("/framework")
def get_framework(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Return the full domain/subdomain structure."""
    domains = db.query(Domain).order_by(Domain.display_order).all()
    result = []
    for dom in domains:
        subdomains = db.query(Subdomain).filter(
            Subdomain.domain_id == dom.id
        ).order_by(Subdomain.display_order).all()

        result.append({
            "code": dom.code,
            "name": dom.name,
            "description": dom.description,
            "subdomains": [
                {"code": sd.code, "name": sd.name}
                for sd in subdomains
            ],
        })
    return {"domains": result}


# ═══════════════════════════════════════════
#  Assessments
# ═══════════════════════════════════════════

@router.post("/assessments", response_model=AssessmentResponse)
def create_assessment(data: AssessmentCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Create a new vNext assessment."""
    try:
        mode = AssessmentMode(data.assessment_mode)
    except ValueError:
        raise HTTPException(400, f"Invalid mode: {data.assessment_mode}. "
                                 f"Use: quickscan, standard, or deepdive")

    industry = None
    if data.industry_module:
        try:
            industry = IndustryModule(data.industry_module)
        except ValueError:
            raise HTTPException(400, f"Invalid industry: {data.industry_module}")

    assess_date = date.today()
    if data.assessment_date:
        try:
            assess_date = date.fromisoformat(data.assessment_date[:10])
        except (ValueError, TypeError):
            pass

    assessment = AssessmentV2(
        client_name=data.organization_name,
        site_name=data.site_name,
        assessment_mode=mode,
        industry_module=industry,
        assessment_date=assess_date,
        region=(data.region or None),
        employee_count=data.employee_count,
        lead_assessor=(data.lead_assessor or None),
        status="in_progress",
        creator_id=current_user.id,
    )
    db.add(assessment)
    db.commit()
    db.refresh(assessment)

    return _format_assessment(assessment)


@router.get("/assessments")
def list_assessments(
    skip: int = 0, limit: int = 20,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List vNext assessments visible to the current user (admin sees all)."""
    query = db.query(AssessmentV2).order_by(AssessmentV2.assessment_date.desc())
    query = filter_v2_visible(db, query, current_user)
    assessments = query.offset(skip).limit(limit).all()

    return [_format_assessment(a) for a in assessments]


@router.get("/assessments/{assessment_id}")
def get_assessment(assessment_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Get a single assessment with subdomain scores."""
    assessment = get_v2_assessment_or_403(db, assessment_id, current_user)

    result = _format_assessment(assessment)

    # Include subdomain scores if scored
    if assessment.overall_rmi is not None:
        scores = (
            db.query(SubdomainScore, Subdomain)
            .join(Subdomain)
            .filter(SubdomainScore.assessment_id == assessment_id)
            .order_by(Subdomain.display_order)
            .all()
        )
        result["subdomain_scores"] = [
            {
                "subdomain_code": sd.code,
                "subdomain_name": sd.name,
                "raw_score": sc.raw_score,
                "final_score": sc.final_score,
                "cap_applied": sc.cap_applied,
                "cap_reason": sc.cap_reason,
            }
            for sc, sd in scores
        ]

    return result


# ═══════════════════════════════════════════
#  Questions / Routing
# ═══════════════════════════════════════════

@router.get("/assessments/{assessment_id}/questions")
def get_questions(
    assessment_id: int,
    respondent_role: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get routed questions for an assessment based on its mode."""
    get_v2_assessment_or_403(db, assessment_id, current_user)
    engine = RoutingEngine(db)
    role_filter = None
    if respondent_role and respondent_role != 'ALL':
        try:
            role_filter = TargetRoleV2(respondent_role)
        except ValueError:
            pass
    try:
        # role_counts is always derived from the full (unfiltered) set. When no
        # role filter is requested (the common "ALL" path) we reuse that set and
        # skip a second routing pass. Role-specific routing is NOT a plain subset
        # of the full set (critical questions + min-fill), so it must go through
        # the engine when a role is requested.
        all_questions = engine.get_questions(assessment_id, None)
        questions = all_questions if role_filter is None else engine.get_questions(assessment_id, role_filter)
    except ValueError as e:
        raise HTTPException(404, str(e))

    role_counts: dict = {}
    for q in all_questions:
        r = q.get("target_role") or "UNKNOWN"
        role_counts[r] = role_counts.get(r, 0) + 1

    return {
        "questions": questions,
        "total": len(questions),
        "role_counts": role_counts,
    }


@router.get("/assessments/{assessment_id}/progress")
def get_progress(assessment_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Get completion progress for an assessment."""
    get_v2_assessment_or_403(db, assessment_id, current_user)
    engine = RoutingEngine(db)
    try:
        return engine.get_progress(assessment_id)
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.post("/assessments/{assessment_id}/upgrade-mode")
def upgrade_mode(
    assessment_id: int,
    data: ModeUpgrade,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upgrade assessment mode (QuickScan → Standard → DeepDive)."""
    get_v2_assessment_or_403(db, assessment_id, current_user)
    try:
        new_mode = AssessmentMode(data.new_mode)
    except ValueError:
        raise HTTPException(400, f"Invalid mode: {data.new_mode}")

    engine = RoutingEngine(db)
    try:
        return engine.upgrade_mode(assessment_id, new_mode)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ═══════════════════════════════════════════
#  Responses
# ═══════════════════════════════════════════

@router.get("/assessments/{assessment_id}/responses")
def get_responses(assessment_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Return all saved responses for an assessment."""
    get_v2_assessment_or_403(db, assessment_id, current_user)

    responses = db.query(ResponseV2).filter(
        ResponseV2.assessment_id == assessment_id
    ).all()

    return [
        {
            "id": r.id,
            "question_id": r.question_id,
            "numeric_score": r.numeric_score,
            "response_value": r.response_value,
            "respondent_role": r.respondent_role.value if r.respondent_role else None,
            "evidence_notes": r.evidence_notes,
            "evidence_status": r.evidence_status.value if r.evidence_status else None,
            "evidence_grade": r.evidence_grade,
            "evidence_file": {
                "filename": r.evidence_filename,
                "mime": r.evidence_mime,
                "size_bytes": r.evidence_size_bytes,
                "uploaded_at": r.evidence_uploaded_at.isoformat() if r.evidence_uploaded_at else None,
            } if r.evidence_file_path else None,
            "ai_analysis": {
                "suggested_score": r.ai_suggested_score,
                "observations": r.ai_observations,
                "confidence": r.ai_confidence,
                "analyzed_at": r.ai_analyzed_at.isoformat() if r.ai_analyzed_at else None,
            } if r.ai_analyzed_at else None,
            "is_na": r.is_na,
            "is_draft": r.is_draft,
        }
        for r in responses
    ]


def _upsert_response(db: Session, assessment_id: int, data: QuestionResponseCreate) -> ResponseV2:
    """Upsert a single response WITHOUT committing (caller owns the transaction).

    Raises HTTPException(404) if the question is unknown.

    SECURITY: the client-supplied `evidence_status` and `evidence_grade`
    fields are accepted for wire compatibility but IGNORED. Evidence status is
    derived server-side (upload gate + the verify endpoint own it) and the
    grade is owned solely by PATCH .../evidence-status — otherwise a raw POST
    could self-mark evidence "accepted" and lift the scoring cap with no file
    or review on record (fail-open bypass). Lifecycle states are preserved on
    re-save, with one fail-closed exception: an ACCEPTED row whose score is
    re-saved strictly HIGHER than the reviewed claim is demoted to
    PENDING_VERIFICATION (grade cleared) — the acceptance vouched for the old
    claim, not the new, higher one.
    """
    question = db.query(QuestionV2).filter(QuestionV2.id == data.question_id).first()
    if not question:
        raise HTTPException(404, "Question not found")

    role_enum = None
    if data.respondent_role:
        try:
            role_enum = TargetRoleV2(data.respondent_role)
        except ValueError:
            pass

    existing = db.query(ResponseV2).filter(
        ResponseV2.assessment_id == assessment_id,
        ResponseV2.question_id == data.question_id,
        ResponseV2.respondent_role == role_enum,
    ).first()

    # Derive evidence_status server-side (never trust the payload):
    #   - question doesn't require evidence → NOT_REQUIRED
    #   - row already in a real evidence lifecycle state → preserve it
    #     unchanged (re-saving an answer must not launder REJECTED into
    #     PENDING_VERIFICATION, nor drop a human ACCEPTED)
    #   - EXCEPT: an ACCEPTED row re-saved with a strictly HIGHER score is
    #     demoted to PENDING_VERIFICATION and its grade cleared (FAIL-CLOSED:
    #     the reviewer accepted evidence for the *old* claim; a member must
    #     not accept a "3", then re-save a "5" and keep the lifted cap
    #     without re-review). Equal-or-lower re-saves keep ACCEPTED —
    #     lowering a claim is fail-safe.
    #   - otherwise → PENDING_EVIDENCE (confidence correctly docked)
    prior_status = existing.evidence_status if existing else None
    demote_accepted = False
    if not question.evidence_required:
        evidence_enum = EvidenceStatus.NOT_REQUIRED
    elif prior_status == EvidenceStatus.ACCEPTED:
        prior_score = existing.numeric_score
        claim_raised = data.numeric_score is not None and (
            prior_score is None or data.numeric_score > prior_score
        )
        if claim_raised:
            demote_accepted = True
            evidence_enum = EvidenceStatus.PENDING_VERIFICATION
        else:
            evidence_enum = prior_status
    elif prior_status in (
        EvidenceStatus.PENDING_VERIFICATION,
        EvidenceStatus.REJECTED,
        EvidenceStatus.PENDING_EVIDENCE,
    ):
        evidence_enum = prior_status
    else:
        evidence_enum = EvidenceStatus.PENDING_EVIDENCE

    if existing:
        existing.numeric_score = data.numeric_score
        existing.response_value = data.text_response or (str(data.numeric_score) if data.numeric_score else None)
        existing.is_na = data.is_na
        existing.is_draft = data.is_draft
        existing.evidence_status = evidence_enum
        if demote_accepted:
            # Re-verification cycle: the grade belonged to the old, lower claim.
            existing.evidence_grade = None
        # Otherwise evidence_grade is deliberately untouched — owned by the
        # verify endpoint.
        existing.evidence_notes = data.notes
        existing.answered_at = datetime.utcnow()
        return existing

    response = ResponseV2(
        assessment_id=assessment_id,
        question_id=data.question_id,
        numeric_score=data.numeric_score,
        response_value=data.text_response or (str(data.numeric_score) if data.numeric_score else None),
        respondent_role=role_enum,
        is_na=data.is_na,
        is_draft=data.is_draft,
        evidence_status=evidence_enum,
        evidence_notes=data.notes,
    )
    db.add(response)
    return response


@router.post("/assessments/{assessment_id}/responses")
def submit_response(
    assessment_id: int,
    data: QuestionResponseCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Submit a single question response."""
    assessment = get_v2_assessment_or_403(db, assessment_id, current_user)
    if getattr(assessment, "finalized_at", None) is not None:
        raise HTTPException(
            status_code=403,
            detail="Assessment is finalized; responses cannot be modified.",
        )

    response = _upsert_response(db, assessment_id, data)
    db.commit()
    db.refresh(response)

    return {
        "id": response.id,
        "question_id": response.question_id,
        "numeric_score": response.numeric_score,
        "evidence_status": response.evidence_status.value if response.evidence_status else None,
        "is_draft": response.is_draft,
    }


# ═══════════════════════════════════════════
#  Scoring
# ═══════════════════════════════════════════

@router.post("/assessments/{assessment_id}/calculate-scores")
def calculate_scores(assessment_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Run the full vNext scoring pipeline."""
    get_v2_assessment_or_403(db, assessment_id, current_user)
    engine = ScoringEngineV2(db)
    try:
        result = engine.calculate(assessment_id)
        audit.record(
            db,
            action="assessment.score",
            actor_id=int(current_user.id),  # type: ignore[arg-type]
            actor_email=str(current_user.email),  # type: ignore[arg-type]
            target_type="assessment_v2",
            target_id=assessment_id,
            details={"overall_rmi": result.get("overall_rmi")},
        )
        return result
    except ValueError as e:
        raise HTTPException(404, str(e))


# ═══════════════════════════════════════════
#  ISO 55001 gap report
# ═══════════════════════════════════════════

@router.get("/assessments/{assessment_id}/iso-55001-gaps")
def iso_55001_gaps(
    assessment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Clause-by-clause ISO 55001 readiness report.

    For each ISO 55001 clause referenced by the question bank, returns the
    mean response score, gap from the readiness floor (3.0), and any
    low-scoring questions feeding that clause.
    """
    get_v2_assessment_or_403(db, assessment_id, current_user)
    from iso_55001 import build_gap_report
    return build_gap_report(db, assessment_id)


# ═══════════════════════════════════════════
#  Benchmarking
# ═══════════════════════════════════════════

@router.get("/assessments/{assessment_id}/benchmark")
def benchmark_assessment(assessment_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Get percentile benchmarks for an assessment."""
    get_v2_assessment_or_403(db, assessment_id, current_user)
    engine = BenchmarkingEngine(db)
    try:
        return engine.benchmark_assessment(assessment_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ═══════════════════════════════════════════
#  Practice Library
# ═══════════════════════════════════════════

@router.get("/assessments/{assessment_id}/recommendations")
def get_recommendations(
    assessment_id: int,
    top_n: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get prioritized improvement recommendations."""
    get_v2_assessment_or_403(db, assessment_id, current_user)
    engine = PracticeEngine(db)
    try:
        return engine.get_recommendations(assessment_id, top_n)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ═══════════════════════════════════════════
#  Evidence Upload & AI Analysis
# ═══════════════════════════════════════════

def _get_response_or_404(
    db: Session, assessment_id: int, question_id: int, current_user: User
) -> ResponseV2:
    """Resolve the response row for (assessment, question). 403/404 as needed."""
    get_v2_assessment_or_403(db, assessment_id, current_user)
    response = (
        db.query(ResponseV2)
        .filter(
            ResponseV2.assessment_id == assessment_id,
            ResponseV2.question_id == question_id,
        )
        .order_by(ResponseV2.id.desc())
        .first()
    )
    if not response:
        raise HTTPException(404, "Response not found — answer the question before uploading evidence.")
    return response


def _status_for_verdict(verdict: str, evidence_required: bool) -> EvidenceStatus:
    """Map an AI relevance verdict to an evidence status — fail-CLOSED on credit.

    Only confidently-relevant, AI-verified evidence is credited (pending
    verification). Irrelevant is rejected. 'unclear' or an AI outage is NOT
    credited — it stays 'awaiting evidence' (a confidence drag) so junk can
    never buy confidence while the reviewer is unavailable; the file is kept and
    can be re-checked with the Analyze action.
    """
    if not evidence_required:
        return EvidenceStatus.NOT_REQUIRED
    if verdict == "relevant":
        return EvidenceStatus.PENDING_VERIFICATION
    if verdict == "irrelevant":
        return EvidenceStatus.REJECTED
    return EvidenceStatus.PENDING_EVIDENCE


def _run_evidence_gate(question, file_bytes: bytes, mime: Optional[str],
                       filename: Optional[str]) -> dict:
    """Review an uploaded evidence file with the AI relevance gate.

    Returns the analyze_evidence payload (verdict / is_evidence / reason / score).
    Never blocks the upload on AI failure; the verdict falls back to 'unclear',
    which is NOT credited (fail-closed on scoring credit).
    """
    try:
        from ai_scoring import AIScoringEngine
        rubric = question.scoring_rubric if question else None
        if isinstance(rubric, str):
            try:
                rubric = json.loads(rubric)
            except (json.JSONDecodeError, TypeError):
                rubric = None
        return AIScoringEngine().analyze_evidence(
            question_text=(question.question_text if question else "") or "",
            question_code=(question.question_code if question else "") or "",
            scoring_rubric=rubric if isinstance(rubric, dict) else None,
            file_bytes=file_bytes, mime_type=mime, filename=filename,
        )
    except Exception as exc:  # noqa: BLE001 - never block an upload on AI failure
        logger.warning("evidence relevance gate unavailable: %s", exc)
        return {"verdict": "unclear", "is_evidence": None, "numeric_score": None,
                "confidence": "LOW",
                "reason": "AI evidence check unavailable; accepted pending manual review."}


@router.post("/assessments/{assessment_id}/responses/{question_id}/evidence")
async def upload_evidence(
    assessment_id: int,
    question_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Attach an evidence file to a response, gated by an AI relevance check."""
    assessment = get_v2_assessment_or_403(db, assessment_id, current_user)
    if getattr(assessment, "finalized_at", None) is not None:
        raise HTTPException(403, "Assessment is finalized; evidence cannot be modified.")

    response = _get_response_or_404(db, assessment_id, question_id, current_user)

    subdir = assessment_upload_subdir(assessment_id, "evidence")
    raw = await file.read()        # bytes for the AI gate
    await file.seek(0)             # rewind so save_upload re-reads the stream
    stored = await save_upload(file, subdir=subdir)

    # If there was a prior evidence file, drop the old object
    if response.evidence_file_path:
        try:
            storage.delete_object(StoredObject.parse(response.evidence_file_path))
        except Exception as exc:
            logger.warning("Failed to delete prior evidence: %s", exc)

    response.evidence_file_path = stored.serialize()
    response.evidence_filename = file.filename
    response.evidence_mime = stored.mime or file.content_type
    response.evidence_size_bytes = stored.bytes
    response.evidence_uploaded_at = datetime.utcnow()

    # ── AI relevance gate ──────────────────────────────────────────────
    # An LLM reviews the file so an unrelated image (e.g. a selfie) can't be
    # passed off as evidence to remove the confidence penalty. Runs off the
    # event loop. The upload itself always succeeds even if the AI is down or
    # unsure — but credit stays fail-closed: those cases map to 'unclear' →
    # PENDING_EVIDENCE via _status_for_verdict (never credited).
    question = db.query(QuestionV2).filter(QuestionV2.id == question_id).first()
    gate = await run_in_threadpool(
        _run_evidence_gate, question, raw, response.evidence_mime, file.filename
    )
    verdict = str(gate.get("verdict") or "unclear").lower()
    response.ai_suggested_score = gate.get("numeric_score")
    response.ai_observations = ((gate.get("reason") or gate.get("observations") or "")[:1000]) or None
    response.ai_confidence = gate.get("confidence")
    response.ai_analyzed_at = datetime.utcnow()

    response.evidence_status = _status_for_verdict(
        verdict, bool(question and question.evidence_required)
    )
    # A new file starts a new verification cycle — any prior human-assigned
    # grade applied to the old file no longer holds.
    response.evidence_grade = None

    db.commit()
    db.refresh(response)

    audit.record(
        db,
        action="response.evidence.upload",
        actor_id=int(current_user.id),
        actor_email=str(current_user.email),
        target_type="response_v2",
        target_id=response.id,
        details={"question_id": question_id, "filename": file.filename,
                 "bytes": stored.bytes, "ai_verdict": verdict},
    )

    return {
        "filename": response.evidence_filename,
        "mime": response.evidence_mime,
        "size_bytes": response.evidence_size_bytes,
        "uploaded_at": response.evidence_uploaded_at.isoformat(),
        "evidence_status": response.evidence_status.value if response.evidence_status else None,
        "ai_verdict": verdict,                       # relevant | irrelevant | unclear
        "ai_reason": response.ai_observations,
        "ai_suggested_score": response.ai_suggested_score,
        "ai_confidence": response.ai_confidence,
        "key_findings": gate.get("key_findings") or [],
        "accepted": verdict != "irrelevant",
    }


@router.get("/assessments/{assessment_id}/responses/{question_id}/evidence")
def download_evidence(
    assessment_id: int,
    question_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Stream the evidence file back to the caller. Supabase signed URLs are
    returned via 302 by the storage layer; local files stream directly."""
    response = _get_response_or_404(db, assessment_id, question_id, current_user)
    if not response.evidence_file_path:
        raise HTTPException(404, "No evidence uploaded for this response")

    stored = StoredObject.parse(response.evidence_file_path)

    signed = storage.get_signed_url(stored, ttl_seconds=300)
    if signed:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(signed, status_code=302)

    return StreamingResponse(
        storage.open_stream(stored),
        media_type=response.evidence_mime or "application/octet-stream",
        headers={
            "Content-Disposition": f'inline; filename="{response.evidence_filename or "evidence"}"',
        },
    )


@router.delete("/assessments/{assessment_id}/responses/{question_id}/evidence")
def delete_evidence(
    assessment_id: int,
    question_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Detach (and delete) the evidence file from a response."""
    assessment = get_v2_assessment_or_403(db, assessment_id, current_user)
    if getattr(assessment, "finalized_at", None) is not None:
        raise HTTPException(403, "Assessment is finalized; evidence cannot be modified.")

    response = _get_response_or_404(db, assessment_id, question_id, current_user)
    if not response.evidence_file_path:
        return {"deleted": False}

    try:
        storage.delete_object(StoredObject.parse(response.evidence_file_path))
    except Exception as exc:
        logger.warning("Storage delete failed (continuing): %s", exc)

    response.evidence_file_path = None
    response.evidence_filename = None
    response.evidence_mime = None
    response.evidence_size_bytes = None
    response.evidence_uploaded_at = None
    response.ai_suggested_score = None
    response.ai_observations = None
    response.ai_confidence = None
    response.ai_analyzed_at = None

    # Drop evidence_status back to the right resting state for this question
    question = db.query(QuestionV2).filter(QuestionV2.id == question_id).first()
    if question and question.evidence_required:
        response.evidence_status = EvidenceStatus.PENDING_EVIDENCE
    else:
        response.evidence_status = EvidenceStatus.NOT_REQUIRED
    # No file → no verified evidence → no grade.
    response.evidence_grade = None

    db.commit()

    return {"deleted": True}


@router.post("/assessments/{assessment_id}/responses/{question_id}/analyze-evidence")
def analyze_evidence(
    assessment_id: int,
    question_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Run the AI evidence analyzer against the uploaded file."""
    from config import settings

    # Same finalized guard as its siblings (upload/delete/verify): analysis
    # mutates evidence_status, so a finalized assessment must reject it.
    assessment = get_v2_assessment_or_403(db, assessment_id, current_user)
    if getattr(assessment, "finalized_at", None) is not None:
        raise HTTPException(403, "Assessment is finalized; evidence cannot be modified.")

    if not settings.OPENAI_API_KEY:
        raise HTTPException(503, "AI analysis unavailable — OPENAI_API_KEY is not configured.")

    response = _get_response_or_404(db, assessment_id, question_id, current_user)
    if not response.evidence_file_path:
        raise HTTPException(400, "Upload evidence before running AI analysis.")

    question = db.query(QuestionV2).filter(QuestionV2.id == question_id).first()
    if not question:
        raise HTTPException(404, "Question not found")

    rubric = question.scoring_rubric
    if isinstance(rubric, str):
        try:
            rubric = json.loads(rubric)
        except (json.JSONDecodeError, TypeError):
            rubric = {}

    # Read the file bytes
    stored = StoredObject.parse(response.evidence_file_path)
    file_bytes = b"".join(storage.open_stream(stored))

    # Lazy import so the rest of the API still works without OpenAI configured
    from ai_scoring import AIScoringEngine

    engine = AIScoringEngine()
    result = engine.analyze_evidence(
        question_text=question.question_text,
        question_code=question.question_code,
        scoring_rubric=rubric if isinstance(rubric, dict) else None,
        file_bytes=file_bytes,
        mime_type=response.evidence_mime,
        filename=response.evidence_filename,
        existing_notes=response.evidence_notes,
    )

    verdict = str(result.get("verdict") or "unclear").lower()
    response.ai_suggested_score = result.get("numeric_score")
    response.ai_observations = result.get("reason") or result.get("observations")
    response.ai_confidence = result.get("confidence")
    response.ai_analyzed_at = datetime.utcnow()
    # Re-running the expert review re-applies the verdict, so a previously
    # 'unclear' (uncredited) file can be credited once verified relevant — and
    # junk that slipped through is rejected. One exception: a human-ACCEPTED
    # row is only demoted when the re-run says the file is outright
    # 'irrelevant' (→ REJECTED); a 'relevant' or 'unclear' re-run must not
    # silently overturn a human acceptance.
    new_status = _status_for_verdict(verdict, bool(question.evidence_required))
    if (
        response.evidence_status == EvidenceStatus.ACCEPTED
        and new_status != EvidenceStatus.REJECTED
    ):
        pass  # keep human acceptance (and its grade)
    else:
        response.evidence_status = new_status
        if new_status != EvidenceStatus.ACCEPTED:
            response.evidence_grade = None
    db.commit()

    audit.record(
        db,
        action="response.evidence.analyze",
        actor_id=int(current_user.id),
        actor_email=str(current_user.email),
        target_type="response_v2",
        target_id=response.id,
        details={
            "question_id": question_id,
            "suggested_score": result.get("numeric_score"),
            "confidence": result.get("confidence"),
            "ai_verdict": verdict,
        },
    )

    return {
        "suggested_score": result.get("numeric_score"),
        "observations": result.get("reason") or result.get("observations"),
        "confidence": result.get("confidence"),
        "key_findings": result.get("key_findings", []),
        "analyzed_kind": result.get("analyzed_kind"),
        "analyzed_at": response.ai_analyzed_at.isoformat(),
        "ai_verdict": verdict,
        "accepted": verdict != "irrelevant",
        "evidence_status": response.evidence_status.value if response.evidence_status else None,
        "evidence_grade": response.evidence_grade,
    }


@router.patch("/assessments/{assessment_id}/responses/{question_id}/evidence-status")
def update_evidence_status(
    assessment_id: int,
    question_id: int,
    data: EvidenceStatusUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Human verification step for uploaded evidence.

    The ONLY writer of EvidenceStatus.ACCEPTED (which lifts the 3.0 scoring
    cap) and of evidence_grade. Any assessment member may verify — a product
    decision; the audit log records who did it.

    Fail-closed invariants:
      - acceptance always requires an evidence file on record;
      - overriding a prior rejection requires an explanatory note;
      - revoking acceptance clears the grade.
    """
    assessment = get_v2_assessment_or_403(db, assessment_id, current_user)
    if getattr(assessment, "finalized_at", None) is not None:
        raise HTTPException(403, "Assessment is finalized; evidence cannot be modified.")

    response = _get_response_or_404(db, assessment_id, question_id, current_user)

    question = db.query(QuestionV2).filter(QuestionV2.id == question_id).first()
    if not question:
        raise HTTPException(404, "Question not found")
    if not question.evidence_required:
        raise HTTPException(409, "This question does not require evidence; there is nothing to verify.")

    # ── Input validation (422) ──
    _status_422 = HTTPException(
        422, "status must be one of: accepted, rejected, pending_verification"
    )
    try:
        target = EvidenceStatus(str(data.status or "").strip().lower())
    except ValueError:
        raise _status_422
    if target not in (
        EvidenceStatus.ACCEPTED,
        EvidenceStatus.REJECTED,
        EvidenceStatus.PENDING_VERIFICATION,
    ):
        raise _status_422

    grade: Optional[str] = None
    if data.evidence_grade is not None:
        grade = str(data.evidence_grade).strip().upper()
        if grade not in {"A", "B", "C", "D"}:
            raise HTTPException(422, "evidence_grade must be one of: A, B, C, D")

    note = (data.note or "").strip() or None

    current = response.evidence_status or EvidenceStatus.PENDING_EVIDENCE
    has_file = bool(response.evidence_file_path)

    # ── State machine (409 on illegal transitions) ──
    if target == current:
        # accepted→accepted / rejected→rejected / pv→pv are 200 no-ops.
        return {
            "question_id": question_id,
            "evidence_status": current.value,
            "evidence_grade": response.evidence_grade,
        }

    if current == EvidenceStatus.NOT_REQUIRED:
        raise HTTPException(
            409, "This response has no evidence lifecycle (status not_required)."
        )

    # FAIL-CLOSED: no file, no credit — regardless of the current state.
    if target == EvidenceStatus.ACCEPTED and not has_file:
        raise HTTPException(
            409, "Cannot accept evidence: no evidence file is on record for this response."
        )

    if current == EvidenceStatus.PENDING_EVIDENCE and not has_file:
        raise HTTPException(
            409, "Upload an evidence file before changing its verification status."
        )

    if (
        current == EvidenceStatus.REJECTED
        and target == EvidenceStatus.ACCEPTED
        and not note
    ):
        raise HTTPException(
            409, "Overriding a rejection requires a note explaining the decision."
        )

    from_status = current.value
    response.evidence_status = target
    if target == EvidenceStatus.ACCEPTED:
        response.evidence_grade = grade or "A"
    else:
        # rejected / pending_verification (incl. revoking acceptance): no grade.
        response.evidence_grade = None
    db.commit()
    db.refresh(response)

    audit.record(
        db,
        action="response.evidence.verify",
        actor_id=int(current_user.id),
        actor_email=str(current_user.email),
        target_type="response_v2",
        target_id=response.id,
        details={
            "question_id": question_id,
            "from_status": from_status,
            "to_status": target.value,
            "grade": response.evidence_grade,
            "note": note,
        },
    )

    return {
        "question_id": question_id,
        "evidence_status": target.value,
        "evidence_grade": response.evidence_grade,
    }


# ═══════════════════════════════════════════
#  CMMS Snapshot Upload
# ═══════════════════════════════════════════

def _analyze_cmms_file(kind: str, local_path: str) -> dict:
    """CPU-bound CMMS parse + metrics. Runs in a threadpool (no DB access)."""
    from data_analysis_module import CMMSDataAnalyzer

    analyzer = CMMSDataAnalyzer(db=None)  # the methods used here don't touch the DB
    if kind == "work_orders":
        df = analyzer.import_work_orders(local_path)
        metrics = analyzer.analyze_work_orders(0, 0, local_path)
        try:
            ba = analyzer.detect_bad_actors(df, top_n=10).to_dict()
            bad_actors = list(ba.get("failure_count", {}).items()) if isinstance(ba, dict) else []
        except Exception:
            bad_actors = []  # bad-actor detection needs an asset column; optional
        return {"metrics": metrics, "bad_actors": bad_actors, "record_count": int(len(df))}

    df = analyzer.import_pm_data(local_path)
    metrics = analyzer.analyze_pm_compliance(0, 0, local_path)
    return {"metrics": metrics, "bad_actors": None, "record_count": int(len(df))}


@router.post("/assessments/{assessment_id}/cmms-uploads")
async def upload_cmms_snapshot(
    assessment_id: int,
    file: UploadFile = File(...),
    kind: str = Form("work_orders"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Upload a CMMS data snapshot (CSV or Excel) and run analysis.

    `kind` is "work_orders" (default) or "pm".
    """
    assessment = get_v2_assessment_or_403(db, assessment_id, current_user)
    if getattr(assessment, "finalized_at", None) is not None:
        raise HTTPException(403, "Assessment is finalized; uploads disabled.")

    kind = kind.lower().strip()
    if kind not in {"work_orders", "pm"}:
        raise HTTPException(400, "kind must be 'work_orders' or 'pm'")

    subdir = assessment_upload_subdir(assessment_id, "cmms")
    stored = await save_upload(file, subdir=subdir)

    upload = CMMSUploadV2(
        assessment_id=assessment_id,
        kind=kind,
        file_path=stored.serialize(),
        original_filename=file.filename,
        file_size_bytes=stored.bytes,
        uploaded_by=current_user.id,
        status="processing",
    )
    db.add(upload)
    db.commit()
    db.refresh(upload)

    # Materialize the file to a local path for pandas, then run the CPU-bound
    # parse/metrics in a threadpool so the async event loop isn't blocked.
    local_path, is_temp = materialize_local(stored)
    try:
        analysis = await run_in_threadpool(_analyze_cmms_file, kind, local_path)
        upload.metrics = analysis["metrics"]
        if analysis["bad_actors"] is not None:
            upload.bad_actors = analysis["bad_actors"]
        upload.record_count = analysis["record_count"]
        upload.status = "processed"
    except Exception as exc:
        logger.exception("CMMS analysis failed")
        upload.status = "error"
        upload.error_message = str(exc)[:500]
    finally:
        if is_temp:
            try:
                os.remove(local_path)
            except Exception:
                pass

    db.commit()
    db.refresh(upload)

    audit.record(
        db,
        action="assessment.cmms.upload",
        actor_id=int(current_user.id),
        actor_email=str(current_user.email),
        target_type="assessment_v2",
        target_id=assessment_id,
        details={"upload_id": upload.id, "kind": kind, "status": upload.status},
    )

    return _format_cmms_upload(upload)


@router.get("/assessments/{assessment_id}/cmms-uploads")
def list_cmms_uploads(
    assessment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List CMMS uploads attached to an assessment."""
    get_v2_assessment_or_403(db, assessment_id, current_user)
    rows = (
        db.query(CMMSUploadV2)
        .filter(CMMSUploadV2.assessment_id == assessment_id)
        .order_by(CMMSUploadV2.uploaded_at.desc())
        .all()
    )
    return [_format_cmms_upload(r) for r in rows]


@router.delete("/assessments/{assessment_id}/cmms-uploads/{upload_id}")
def delete_cmms_upload(
    assessment_id: int,
    upload_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete a CMMS upload (file + metrics)."""
    assessment = get_v2_assessment_or_403(db, assessment_id, current_user)
    if getattr(assessment, "finalized_at", None) is not None:
        raise HTTPException(403, "Assessment is finalized; uploads cannot be modified.")

    row = (
        db.query(CMMSUploadV2)
        .filter(CMMSUploadV2.id == upload_id, CMMSUploadV2.assessment_id == assessment_id)
        .first()
    )
    if not row:
        raise HTTPException(404, "CMMS upload not found")

    try:
        storage.delete_object(StoredObject.parse(row.file_path))
    except Exception as exc:
        logger.warning("Failed to delete CMMS file from storage: %s", exc)

    db.delete(row)
    db.commit()
    return {"deleted": True}


def _format_cmms_upload(u: CMMSUploadV2) -> dict:
    return {
        "id": u.id,
        "assessment_id": u.assessment_id,
        "kind": u.kind,
        "original_filename": u.original_filename,
        "file_size_bytes": u.file_size_bytes,
        "status": u.status,
        "error_message": u.error_message,
        "metrics": u.metrics,
        "bad_actors": u.bad_actors,
        "record_count": u.record_count,
        "uploaded_at": u.uploaded_at.isoformat() if u.uploaded_at else None,
    }


# ═══════════════════════════════════════════
#  Helpers
# ═══════════════════════════════════════════

def _format_assessment(a: AssessmentV2) -> dict:
    return {
        "id": a.id,
        "organization_name": a.client_name,
        "site_name": a.site_name,
        "assessment_mode": a.assessment_mode.value if a.assessment_mode else None,
        "industry_module": a.industry_module.value if a.industry_module else None,
        "overall_rmi": a.overall_rmi,
        "maturity_level": a.maturity_level,
        "confidence_score": a.confidence_score,
        "assessment_date": a.assessment_date.isoformat() if a.assessment_date else None,
        "status": a.status or "in_progress",
        "region": a.region,
        "employee_count": a.employee_count,
        "lead_assessor": a.lead_assessor,
    }
