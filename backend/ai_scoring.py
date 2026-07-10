"""
AI Evidence Analysis Module
Reviews uploaded evidence files (images/PDFs) against RMI questions using
OpenAI, acting as the relevance gate for evidence credit. Fail-closed: any
failure path returns a payload WITHOUT a confident 'relevant' verdict, so the
caller can never credit evidence on an AI outage.
"""
from __future__ import annotations

import base64
import io
import json
import logging
from typing import Any, Dict, Optional, Tuple

import openai

from config import settings
from reliability_expert import EXPERT_SYSTEM, FRAMEWORK_BRIEF, evidence_examples_for

logger = logging.getLogger(__name__)


# Keep this in sync with config.settings.ALLOWED_UPLOAD_MIME — the upload
# allowlist only admits png/jpeg images, so listing webp/gif here would be
# dead code that can never reach the analyzer.
IMAGE_MIME_TYPES = {
    "image/png",
    "image/jpeg",
    "image/jpg",
}
PDF_MIME_TYPES = {"application/pdf"}

# Image preparation limits (see _prepare_image)
_MAX_IMAGE_BYTES = 2 * 1024 * 1024        # send unchanged at or below this
_MAX_IMAGE_DIM = 2048                     # longest side, px
_FALLBACK_MAX_BYTES = 15 * 1024 * 1024    # absolute cap when Pillow can't process


class AIScoringEngine:
    """
    Evidence relevance gate + suggested-score analysis.

    An OpenAI-backed reviewer (senior reliability-consultant persona from
    reliability_expert.py) decides whether an uploaded file is genuine,
    relevant evidence for a question and, if so, suggests a maturity score.
    All API calls go through a client configured with a bounded timeout and a
    single retry so a hung provider cannot stall the request thread.
    """

    def __init__(self):
        if not settings.OPENAI_API_KEY:
            raise ValueError("OPENAI_API_KEY not configured")
        self._client = openai.OpenAI(
            api_key=settings.OPENAI_API_KEY,
            timeout=60.0,
            max_retries=1,
        )

    def analyze_evidence(
        self,
        question_text: str,
        question_code: str,
        scoring_rubric: Optional[Dict] = None,
        file_bytes: Optional[bytes] = None,
        mime_type: Optional[str] = None,
        filename: Optional[str] = None,
        existing_notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Analyze an uploaded evidence file against an RMI question.

        - Images: downscaled/re-encoded if oversized, then sent to GPT-4o vision.
        - PDFs: best-effort text extraction (pypdf if available), then scored
          as text. If text extraction fails, returns a manual-review flag.
        - Anything else: manual review.

        Returns:
            {
                "numeric_score": float (1-5) | None,
                "observations": str,
                "confidence": "HIGH" | "MEDIUM" | "LOW",
                "key_findings": [str, ...],
                "analyzed_kind": "image" | "pdf" | "unsupported",
                # present when the model returned a gate decision:
                "verdict": "relevant" | "irrelevant" | "unclear",
                "is_evidence": bool,
                "reason": str,
            }

        Payloads without a "verdict" key are treated as 'unclear' by callers
        (api_v2._status_for_verdict), which does NOT credit the evidence.
        """
        if not file_bytes or not mime_type:
            return {
                "numeric_score": None,
                "observations": "No evidence file provided.",
                "confidence": "LOW",
                "key_findings": [],
                "analyzed_kind": "unsupported",
            }

        mime = mime_type.lower()
        rubric_block = self._format_rubric(scoring_rubric)
        notes_block = f"\n\n**Auditor notes:** {existing_notes}" if existing_notes else ""

        if mime in IMAGE_MIME_TYPES:
            return self._analyze_image_evidence(
                question_text=question_text,
                question_code=question_code,
                rubric_block=rubric_block,
                notes_block=notes_block,
                file_bytes=file_bytes,
                mime=mime,
            )

        if mime in PDF_MIME_TYPES:
            extracted = self._extract_pdf_text(file_bytes)
            if not extracted:
                return {
                    "numeric_score": None,
                    "observations": (
                        f"Uploaded PDF '{filename or 'evidence.pdf'}' could not be parsed. "
                        "Manual review required."
                    ),
                    "confidence": "LOW",
                    "key_findings": [],
                    "analyzed_kind": "pdf",
                }
            return self._analyze_text_evidence(
                question_text=question_text,
                question_code=question_code,
                rubric_block=rubric_block,
                notes_block=notes_block,
                extracted_text=extracted,
                analyzed_kind="pdf",
            )

        return {
            "numeric_score": None,
            "observations": (
                f"Evidence type {mime} is not supported by AI analysis yet. "
                "Manual review required."
            ),
            "confidence": "LOW",
            "key_findings": [],
            "analyzed_kind": "unsupported",
        }

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    @staticmethod
    def _format_rubric(rubric: Optional[Dict]) -> str:
        if not rubric:
            return ""
        try:
            items = sorted(rubric.items(), key=lambda kv: float(kv[0]))
        except Exception:
            items = list(rubric.items())
        lines = [f"{level}: {desc}" for level, desc in items]
        return "\n**Scoring rubric:**\n" + "\n".join(lines)

    @staticmethod
    def _extract_pdf_text(file_bytes: bytes, max_chars: int = 8000) -> Optional[str]:
        """Best-effort PDF text extraction. Returns None if no extractor is installed."""
        try:
            from pypdf import PdfReader  # type: ignore
        except Exception:
            try:
                from PyPDF2 import PdfReader  # type: ignore
            except Exception:
                logger.info("No PDF text extractor (pypdf / PyPDF2) installed.")
                return None

        try:
            reader = PdfReader(io.BytesIO(file_bytes))
            chunks = []
            for page in reader.pages[:20]:  # cap at 20 pages
                try:
                    chunks.append(page.extract_text() or "")
                except Exception:
                    continue
            text = "\n\n".join(c.strip() for c in chunks if c and c.strip())
            return text[:max_chars] if text else None
        except Exception as exc:
            logger.warning("PDF extraction failed: %s", exc)
            return None

    @staticmethod
    def _prepare_image(file_bytes: bytes, mime: str) -> Optional[Tuple[bytes, str]]:
        """Bound the payload we base64 into the vision request.

        - Small images (<= 2MB AND longest side <= 2048px) pass through unchanged.
        - Anything larger is thumbnailed to 2048px, converted to RGB, and
          re-encoded as JPEG q85.
        - If Pillow cannot process the bytes at all, the original is sent only
          if it is <= 15MB; otherwise returns None so the caller emits a
          manual-review payload (no verdict → 'unclear' → not credited).
        """
        try:
            from PIL import Image

            img = Image.open(io.BytesIO(file_bytes))
            width, height = img.size
            if len(file_bytes) <= _MAX_IMAGE_BYTES and max(width, height) <= _MAX_IMAGE_DIM:
                return file_bytes, mime

            img.thumbnail((_MAX_IMAGE_DIM, _MAX_IMAGE_DIM))
            if img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            ):
                # Composite transparency over WHITE before JPEG. A bare
                # convert("RGB") composites over black, which can render
                # transparent-background screenshots (dark text on nothing)
                # illegible to the vision model.
                rgba = img.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.getchannel("A"))
                img = background
            elif img.mode != "RGB":
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85)
            return buf.getvalue(), "image/jpeg"
        except Exception as exc:
            logger.warning("Image preparation failed (%s); falling back.", exc)
            if len(file_bytes) <= _FALLBACK_MAX_BYTES:
                return file_bytes, mime
            return None

    def _analyze_image_evidence(
        self,
        *,
        question_text: str,
        question_code: str,
        rubric_block: str,
        notes_block: str,
        file_bytes: bytes,
        mime: str,
    ) -> Dict[str, Any]:
        prepared = self._prepare_image(file_bytes, mime)
        if prepared is None:
            # No verdict key → caller treats as 'unclear' → evidence NOT credited.
            return {
                "numeric_score": None,
                "observations": (
                    "Image is too large or corrupt for AI analysis. "
                    "Manual review required."
                ),
                "confidence": "LOW",
                "key_findings": [],
                "analyzed_kind": "image",
            }
        file_bytes, mime = prepared

        b64 = base64.b64encode(file_bytes).decode("ascii")
        data_url = f"data:{mime};base64,{b64}"

        context = f"{FRAMEWORK_BRIEF}\n\n{evidence_examples_for(question_code)}".strip()
        user_prompt = (
            f"{context}\n\n"
            f"A client uploaded this image as EVIDENCE for the maturity question below.\n\n"
            f"**Question ({question_code}):** {question_text}{rubric_block}{notes_block}\n\n"
            "STEP 1 — GATEKEEP. Decide whether this image is genuine, relevant evidence for "
            "THIS question. Valid evidence looks like: equipment/asset photos, maintenance "
            "boards, control-room/CMMS/dashboard screenshots, work orders, logs, procedures, "
            "documents. It is NOT valid evidence if it is a selfie or portrait, a random or "
            "unrelated photo, a blank/illegible image, a meme/joke, or has nothing to do with "
            "the question's topic.\n"
            "  - is_evidence: true only if it is plausibly relevant evidence for THIS question.\n"
            "  - verdict: \"relevant\" | \"irrelevant\" | \"unclear\" (use unclear only if you truly cannot tell).\n"
            "  - reason: ONE sentence — what you see, and whether it relates to the question.\n\n"
            "STEP 2 — If relevant, also give a suggested maturity score 1-5 (decimals OK) and "
            "2-4 concrete observations. If irrelevant, set numeric_score to null.\n\n"
            "Respond as JSON: "
            '{"is_evidence": <true|false>, "verdict": "<relevant|irrelevant|unclear>", '
            '"reason": "<string>", "numeric_score": <number|null>, "observations": "<string>", '
            '"confidence": "<HIGH|MEDIUM|LOW>", "key_findings": ["<finding>", ...]}'
        )

        try:
            response = self._client.chat.completions.create(
                model="gpt-4o",
                messages=[
                    {"role": "system", "content": EXPERT_SYSTEM + " Respond ONLY with valid JSON."},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": user_prompt},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    },
                ],
                temperature=0.2,
                max_tokens=600,
                response_format={"type": "json_object"},
            )
            # Empty content normalizes to an 'unclear' verdict (fail-closed).
            payload = json.loads(response.choices[0].message.content or "{}")
        except Exception as exc:
            logger.warning("AI image evidence analysis failed: %s", exc)
            return {
                "numeric_score": None,
                # Client-facing field: keep provider error detail (which can
                # echo request metadata, e.g. a masked API key) in logs only.
                "observations": "AI analysis failed — not counted; retry with Analyze or verify manually.",
                "confidence": "LOW",
                "key_findings": [],
                "analyzed_kind": "image",
            }

        return self._normalize_payload(payload, "image")

    def _analyze_text_evidence(
        self,
        *,
        question_text: str,
        question_code: str,
        rubric_block: str,
        notes_block: str,
        extracted_text: str,
        analyzed_kind: str,
    ) -> Dict[str, Any]:
        context = f"{FRAMEWORK_BRIEF}\n\n{evidence_examples_for(question_code)}".strip()
        prompt = (
            f"{context}\n\n"
            f"A client uploaded this document as EVIDENCE for the maturity question below.\n\n"
            f"**Question ({question_code}):** {question_text}{rubric_block}{notes_block}\n\n"
            f"**Extracted document text:**\n{extracted_text}\n\n"
            "STEP 1 — GATEKEEP. Decide whether this document is genuine, relevant evidence for "
            "THIS question (e.g. a procedure, policy, work order, report, log, register). It is "
            "NOT valid evidence if it is unrelated to the question's topic, empty, or junk.\n"
            "  - is_evidence: true only if it is plausibly relevant evidence for THIS question.\n"
            "  - verdict: \"relevant\" | \"irrelevant\" | \"unclear\".\n"
            "  - reason: ONE sentence explaining the verdict.\n\n"
            "STEP 2 — If relevant, also give a suggested maturity score (1-5, decimals OK) and "
            "2-4 concrete observations. If irrelevant, set numeric_score to null.\n\n"
            "Respond as JSON: "
            '{"is_evidence": <true|false>, "verdict": "<relevant|irrelevant|unclear>", '
            '"reason": "<string>", "numeric_score": <number|null>, "observations": "<string>", '
            '"confidence": "<HIGH|MEDIUM|LOW>", "key_findings": ["<finding>", ...]}'
        )

        try:
            response = self._client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": EXPERT_SYSTEM + " Respond ONLY with valid JSON."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.2,
                max_tokens=600,
                response_format={"type": "json_object"},
            )
            # Empty content normalizes to an 'unclear' verdict (fail-closed).
            payload = json.loads(response.choices[0].message.content or "{}")
        except Exception as exc:
            logger.warning("AI text evidence analysis failed: %s", exc)
            return {
                "numeric_score": None,
                # Client-facing field: provider error detail stays in logs only.
                "observations": "AI analysis failed — not counted; retry with Analyze or verify manually.",
                "confidence": "LOW",
                "key_findings": [],
                "analyzed_kind": analyzed_kind,
            }

        return self._normalize_payload(payload, analyzed_kind)

    @staticmethod
    def _normalize_payload(payload: Dict[str, Any], kind: str) -> Dict[str, Any]:
        raw_score = payload.get("numeric_score")
        score: Optional[float]
        if raw_score is None:
            score = None
        else:
            try:
                score = max(1.0, min(5.0, float(raw_score)))
                score = round(score, 1)
            except (TypeError, ValueError):
                score = None

        confidence = str(payload.get("confidence", "MEDIUM")).upper()
        if confidence not in {"HIGH", "MEDIUM", "LOW"}:
            confidence = "MEDIUM"

        findings = payload.get("key_findings") or []
        if not isinstance(findings, list):
            findings = [str(findings)]

        # Relevance gate verdict.
        verdict = str(payload.get("verdict", "")).strip().lower()
        if verdict not in {"relevant", "irrelevant", "unclear"}:
            # Derive from is_evidence if the model didn't return a verdict string.
            ev = payload.get("is_evidence")
            verdict = "relevant" if ev is True else ("irrelevant" if ev is False else "unclear")
        is_evidence = verdict == "relevant"

        return {
            "numeric_score": score,
            "observations": str(payload.get("observations") or ""),
            "confidence": confidence,
            "key_findings": [str(f) for f in findings],
            "analyzed_kind": kind,
            "is_evidence": is_evidence,
            "verdict": verdict,
            "reason": str(payload.get("reason") or payload.get("observations") or "").strip(),
        }
