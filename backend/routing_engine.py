"""
RMI vNext Routing Engine
Selects questions based on assessment mode (QuickScan / Standard / DeepDive),
respondent role, and optional industry module.
"""
import json
import logging
from typing import List, Dict, Optional
from sqlalchemy.orm import Session

from models_v2 import (
    QuestionV2, Subdomain, Domain, AssessmentV2,
    AssessmentMode, TargetRoleV2, IndustryModule
)

logger = logging.getLogger(__name__)


class RoutingEngine:
    """
    Determines which questions to present for a given assessment
    based on mode, respondent role, and industry module.
    """

    # ── QuickScan: 1 question per subdomain (15 total) ──
    QUICKSCAN_PER_SUBDOMAIN = 1

    # ── Standard: 4-5 questions per subdomain (60-75 total) ──
    STANDARD_MIN_PER_SUBDOMAIN = 4
    STANDARD_MAX_PER_SUBDOMAIN = 5

    # ── DeepDive: all questions (150+) ──

    # ── Role weights for Standard mode routing ──
    ROLE_PRIORITY = [
        TargetRoleV2.TECHNICIAN,
        TargetRoleV2.SUPERVISOR,
        TargetRoleV2.MANAGER,
        TargetRoleV2.PLANNER,
        TargetRoleV2.RELIABILITY_ENGINEER,
    ]

    def __init__(self, db: Session):
        self.db = db

    def get_questions(
        self,
        assessment_id: int,
        respondent_role: Optional[TargetRoleV2] = None,
    ) -> List[Dict]:
        """
        Return the ordered list of questions for this assessment.

        Returns list of dicts with question metadata.
        """
        assessment = self.db.query(AssessmentV2).filter(
            AssessmentV2.id == assessment_id
        ).first()
        if not assessment:
            raise ValueError(f"Assessment {assessment_id} not found")

        mode = assessment.assessment_mode

        if mode == AssessmentMode.QUICKSCAN:
            return self._route_quickscan()
        elif mode == AssessmentMode.STANDARD:
            return self._route_standard(respondent_role)
        elif mode == AssessmentMode.DEEPDIVE:
            return self._route_deepdive(respondent_role)
        else:
            raise ValueError(f"Unknown assessment mode: {mode}")

    # ─────────────────────────────────────────
    #  QuickScan (15 questions)
    # ─────────────────────────────────────────

    # ── Mode membership (robust to JSON-column quirks) ──
    @staticmethod
    def _modes_of(q: QuestionV2) -> set:
        """Return the lowercase mode tags for a question.

        ``assessment_modes`` has historically been written either as a JSON array
        or as a JSON-encoded *string* (an older seed double-encoded it with
        ``json.dumps``). Parse both here so mode filtering is correct regardless
        of how the row was stored — and so routing never depends on a
        DB-specific JSON ``contains`` operator (which raises on a Postgres
        ``json`` column: "operator does not exist: json ~~ text").
        """
        modes = q.assessment_modes
        if isinstance(modes, str):
            try:
                modes = json.loads(modes)
            except (json.JSONDecodeError, TypeError):
                modes = [modes]
        if isinstance(modes, str):
            modes = [modes]
        if not isinstance(modes, (list, tuple, set)):
            modes = []
        return {str(m).strip().lower() for m in modes}

    def _subdomain_candidates(self, sd_id: int) -> List[QuestionV2]:
        """Active questions for a subdomain, best-first (critical, then weight)."""
        return (
            self.db.query(QuestionV2)
            .filter(QuestionV2.subdomain_id == sd_id, QuestionV2.is_active == True)
            .order_by(
                QuestionV2.is_critical.desc(),
                QuestionV2.weight.desc(),
                QuestionV2.question_code,
            )
            .all()
        )

    def _route_quickscan(self) -> List[Dict]:
        """One question per subdomain: the quickscan-tagged one (critical /
        highest-weight first). Falls back to the top question when a subdomain
        has none explicitly tagged, so QuickScan always covers all 15 subdomains.
        """
        subdomains = self.db.query(Subdomain).order_by(Subdomain.display_order).all()
        questions = []

        for sd in subdomains:
            candidates = self._subdomain_candidates(sd.id)
            tagged = [q for q in candidates if "quickscan" in self._modes_of(q)]
            chosen = (tagged or candidates)[: self.QUICKSCAN_PER_SUBDOMAIN]
            for q in chosen:
                questions.append(self._format_question(q, sd))

        return questions

    # ─────────────────────────────────────────
    #  Standard (60-75 questions)
    # ─────────────────────────────────────────

    def _route_standard(self, respondent_role: Optional[TargetRoleV2] = None) -> List[Dict]:
        """
        Select 4-5 questions per subdomain, preferring:
        1. Critical questions always included
        2. Questions matching respondent role
        3. Questions tagged for 'standard' mode
        4. Highest weight first
        """
        subdomains = self.db.query(Subdomain).order_by(Subdomain.display_order).all()
        questions = []

        for sd in subdomains:
            candidates = self._subdomain_candidates(sd.id)
            standard = [q for q in candidates if "standard" in self._modes_of(q)]

            # Critical standard questions are always included.
            critical = [q for q in standard if q.is_critical]
            non_critical = [q for q in standard if not q.is_critical]
            if respondent_role is not None:
                non_critical = [q for q in non_critical if q.target_role == respondent_role]

            selected = list(critical)
            remaining_slots = self.STANDARD_MAX_PER_SUBDOMAIN - len(selected)
            if remaining_slots > 0:
                selected.extend(non_critical[:remaining_slots])

            # Ensure a per-subdomain minimum by back-filling from the wider pool.
            # OPERATIONS-targeted questions are perception questions meant only
            # for Operations respondents (e.g. LC.1-OP*, LC.3-OP*) — exclude them
            # from the back-fill pool for every other role so they never leak to
            # non-Operations respondents. When the respondent IS Operations,
            # non_critical above is already filtered to OPERATIONS-only, so this
            # exclusion is a no-op for that role.
            if len(selected) < self.STANDARD_MIN_PER_SUBDOMAIN:
                chosen_ids = {q.id for q in selected}
                extras = [
                    q for q in candidates
                    if q.id not in chosen_ids
                    and (
                        respondent_role == TargetRoleV2.OPERATIONS
                        or q.target_role != TargetRoleV2.OPERATIONS
                    )
                ]
                selected.extend(extras[: self.STANDARD_MIN_PER_SUBDOMAIN - len(selected)])
                if len(selected) < self.STANDARD_MIN_PER_SUBDOMAIN:
                    # Deliberate trade-off: correctness over the count floor.
                    # Rather than leak OPERATIONS perception questions to other
                    # roles, this subdomain runs short — make that visible.
                    logger.warning(
                        "Standard routing under-filled subdomain %s for role %s: "
                        "%d of %d questions (remaining candidates are "
                        "OPERATIONS-targeted or already selected)",
                        sd.code,
                        respondent_role.value if respondent_role else None,
                        len(selected), self.STANDARD_MIN_PER_SUBDOMAIN,
                    )

            for q in selected:
                questions.append(self._format_question(q, sd))

        return questions

    # ─────────────────────────────────────────
    #  DeepDive (150+ questions)
    # ─────────────────────────────────────────

    def _route_deepdive(self, respondent_role: Optional[TargetRoleV2] = None) -> List[Dict]:
        """Active questions filtered by role, ordered by subdomain then question_code."""
        query = (
            self.db.query(QuestionV2)
            .join(Subdomain)
            .filter(QuestionV2.is_active == True)
            .order_by(Subdomain.display_order, QuestionV2.question_code)
        )

        if respondent_role:
            # Filter to only questions targeting this role
            query = query.filter(QuestionV2.target_role == respondent_role)

        ordered = query.all()

        # Need subdomain info
        sd_map = {sd.id: sd for sd in self.db.query(Subdomain).all()}

        return [self._format_question(q, sd_map.get(q.subdomain_id)) for q in ordered]

    # ─────────────────────────────────────────
    #  Mode Transition
    # ─────────────────────────────────────────

    def upgrade_mode(self, assessment_id: int, new_mode: AssessmentMode) -> Dict:
        """
        Upgrade assessment mode (QuickScan → Standard → DeepDive).
        Existing responses are preserved; new questions are added.
        """
        assessment = self.db.query(AssessmentV2).filter(
            AssessmentV2.id == assessment_id
        ).first()
        if not assessment:
            raise ValueError(f"Assessment {assessment_id} not found")

        mode_order = [AssessmentMode.QUICKSCAN, AssessmentMode.STANDARD, AssessmentMode.DEEPDIVE]
        current_idx = mode_order.index(assessment.assessment_mode)
        new_idx = mode_order.index(new_mode)

        if new_idx <= current_idx:
            raise ValueError(
                f"Cannot downgrade from {assessment.assessment_mode.value} to {new_mode.value}. "
                "Mode transitions are one-way: QuickScan → Standard → DeepDive."
            )

        old_mode = assessment.assessment_mode
        assessment.assessment_mode = new_mode
        self.db.commit()

        # Calculate new questions
        new_questions = self.get_questions(assessment_id)

        return {
            "assessment_id": assessment_id,
            "previous_mode": old_mode.value,
            "new_mode": new_mode.value,
            "total_questions": len(new_questions),
            "message": f"Upgraded from {old_mode.value} to {new_mode.value}. "
                       f"Existing responses preserved. {len(new_questions)} questions now available.",
        }

    # ─────────────────────────────────────────
    #  Helpers
    # ─────────────────────────────────────────

    def _format_question(self, q: QuestionV2, sd: Optional[Subdomain]) -> Dict:
        """Format a question for API response."""
        rubric = q.scoring_rubric
        if isinstance(rubric, str):
            try:
                rubric = json.loads(rubric)
            except (json.JSONDecodeError, TypeError):
                rubric = {}

        modes = q.assessment_modes
        if isinstance(modes, str):
            try:
                modes = json.loads(modes)
            except (json.JSONDecodeError, TypeError):
                modes = []

        # Derive domain info from subdomain relationship
        domain = sd.domain if sd and hasattr(sd, 'domain') and sd.domain else None
        domain_code = domain.code if domain else (sd.code.split('.')[0] if sd and sd.code else None)
        domain_name = domain.name if domain else None

        return {
            "id": q.id,
            "question_code": q.question_code,
            "question_text": q.question_text,
            "question_type": q.question_type,
            "domain_code": domain_code,
            "domain_name": domain_name,
            "subdomain_code": sd.code if sd else None,
            "subdomain_name": sd.name if sd else None,
            "target_role": q.target_role.value if q.target_role else None,
            "weight": q.weight,
            "is_critical": q.is_critical,
            "evidence_required": q.evidence_required,
            "evidence_guidance": q.evidence_guidance,
            "scoring_rubric": rubric,
            "calibration_anchor": q.calibration_anchor,
            "assessment_modes": modes,
            "iso_55001_clause": q.iso_55001_clause,
        }

    def get_progress(self, assessment_id: int) -> Dict:
        """Calculate assessment completion progress."""
        from models_v2 import ResponseV2

        assessment = self.db.query(AssessmentV2).filter(
            AssessmentV2.id == assessment_id
        ).first()
        if not assessment:
            raise ValueError(f"Assessment {assessment_id} not found")

        total_questions = len(self.get_questions(assessment_id))
        answered = self.db.query(ResponseV2).filter(
            ResponseV2.assessment_id == assessment_id,
            ResponseV2.is_draft == False,
        ).count()

        return {
            "assessment_id": assessment_id,
            "mode": assessment.assessment_mode.value,
            "total_questions": total_questions,
            "answered": answered,
            "remaining": max(total_questions - answered, 0),
            "completion_pct": round(answered / total_questions * 100, 1) if total_questions > 0 else 0,
        }
