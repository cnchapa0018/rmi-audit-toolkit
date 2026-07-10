"""
Characterization tests for ScoringEngineV2 (Phase 0 of a larger remediation).

These tests lock in the engine's CURRENT observed behavior — including a
couple of oddities flagged with "NOTE: current behavior" — so later phases
have a regression net. No production code is changed here.

Pattern follows test_scoring_evidence_cap.py / test_evidence_gate.py: build
domains/subdomains/questions/responses by hand (no question-bank seeder).
"""
from datetime import datetime

import pytest


# ═══════════════════════════════════════════
#  Module-level helper factory
# ═══════════════════════════════════════════

def make_scored_assessment(
    db,
    creator_id,
    responses,
    *,
    mode=None,
    industry=None,
    site_name="Plant A",
    client_name="ACME",
    assessment_date=None,
):
    """
    Build a minimal AssessmentV2 + whatever domains/subdomains/questions are
    implied by the response list, then attach the responses.

    `responses` is a list of either:
      - 4-tuples: (question_code, role, score, evidence_status)
        evidence_status=None means EvidenceStatus.NOT_REQUIRED and
        evidence_required=False on the question.
      - dicts with keys: question_code, role, score, evidence_status,
        evidence_grade, weight, evidence_required, is_draft (all but the
        first three optional).

    question_code is parsed as "<DOMAIN>.<N>-<NN>" e.g. "LC.2-01" ->
    domain "LC", subdomain "LC.2". Domains/subdomains/questions are created
    on first use and reused across responses within the same db_session.

    Returns (assessment, subdomains_by_code, questions_by_code).
    """
    from models_v2 import (
        AssessmentV2, AssessmentMode, Domain, Subdomain, QuestionV2,
        ResponseV2, DomainType, TargetRoleV2, EvidenceStatus, IndustryModule,
    )

    a = AssessmentV2(
        client_name=client_name,
        site_name=site_name,
        assessment_mode=mode or AssessmentMode.STANDARD,
        industry_module=IndustryModule(industry) if industry else None,
        assessment_date=assessment_date or datetime(2026, 1, 1),
        status="in_progress",
        creator_id=creator_id,
    )
    db.add(a)
    db.flush()

    domains_by_code = {}
    subdomains_by_code = {}
    questions_by_code = {}

    def _get_domain(code):
        if code not in domains_by_code:
            existing = db.query(Domain).filter(Domain.code == code).first()
            if existing is None:
                existing = Domain(code=code, name=code, description="",
                                  display_order=len(domains_by_code) + 1)
                db.add(existing)
                db.flush()
            domains_by_code[code] = existing
        return domains_by_code[code]

    def _get_subdomain(sd_code):
        if sd_code not in subdomains_by_code:
            existing = db.query(Subdomain).filter(Subdomain.code == sd_code).first()
            if existing is None:
                dom = _get_domain(sd_code.split(".")[0])
                existing = Subdomain(domain_id=dom.id, code=sd_code, name=sd_code,
                                     display_order=len(subdomains_by_code) + 1)
                db.add(existing)
                db.flush()
            subdomains_by_code[sd_code] = existing
        return subdomains_by_code[sd_code]

    def _get_question(q_code, *, evidence_required, weight):
        if q_code not in questions_by_code:
            existing = db.query(QuestionV2).filter(QuestionV2.question_code == q_code).first()
            if existing is None:
                sd_code = q_code.split("-")[0]
                sd = _get_subdomain(sd_code)
                dom_code = sd_code.split(".")[0]
                existing = QuestionV2(
                    subdomain_id=sd.id,
                    question_code=q_code,
                    question_text=q_code,
                    question_type="likert",
                    domain=DomainType(dom_code),
                    target_role=TargetRoleV2.TECHNICIAN,
                    weight=weight,
                    scoring_rubric={"1": "no", "5": "yes"},
                    is_critical=False,
                    evidence_required=evidence_required,
                    is_active=True,
                )
                db.add(existing)
                db.flush()
            questions_by_code[q_code] = existing
        return questions_by_code[q_code]

    for item in responses:
        if isinstance(item, dict):
            q_code = item["question_code"]
            role = item["role"]
            score = item["score"]
            evidence_status = item.get("evidence_status", None)
            evidence_grade = item.get("evidence_grade")
            weight = item.get("weight", 1.0)
            evidence_required = item.get("evidence_required")
            is_draft = item.get("is_draft", False)
            is_na = item.get("is_na", False)
        else:
            q_code, role, score, evidence_status = item
            evidence_grade = None
            weight = 1.0
            evidence_required = None
            is_draft = False
            is_na = False

        if evidence_required is None:
            evidence_required = evidence_status not in (None, "not_required")
        if evidence_status is None:
            evidence_status = "not_required"

        q = _get_question(q_code, evidence_required=evidence_required, weight=weight)
        r = ResponseV2(
            assessment_id=a.id,
            question_id=q.id,
            numeric_score=score,
            respondent_role=TargetRoleV2(role) if role else None,
            is_draft=is_draft,
            is_na=is_na,
            evidence_status=EvidenceStatus(evidence_status),
            evidence_grade=evidence_grade,
        )
        db.add(r)

    db.commit()
    db.refresh(a)
    return a, subdomains_by_code, questions_by_code


# ═══════════════════════════════════════════
#  1. Critical caps
# ═══════════════════════════════════════════

class TestCriticalCaps:
    def test_lc2_01_score_1_caps_all_lc_subdomains(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("LC.1-01", "TECHNICIAN", 5.0, None),
                ("LC.2-01", "TECHNICIAN", 1.0, None),  # single respondent, non-draft
                ("LC.3-01", "TECHNICIAN", 5.0, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        for sd_code in ("LC.1", "LC.2", "LC.3"):
            assert result["domains"]["LC"]["subdomains"][sd_code]["final_score"] <= 2.0

        lc_caps = [c for c in result["caps_applied"] if c.get("domain") == "LC"]
        assert len(lc_caps) == 1
        assert lc_caps[0]["question"] == "LC.2-01"
        assert lc_caps[0]["cap"] == 2.0

    def test_wm3_03_score_2_caps_wm_domain_at_3(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("WM.1-01", "TECHNICIAN", 5.0, None),
                ("WM.2-01", "TECHNICIAN", 5.0, None),
                ("WM.3-03", "TECHNICIAN", 2.0, None),  # single respondent, <=2 triggers
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        for sd_code in ("WM.1", "WM.2", "WM.3"):
            assert result["domains"]["WM"]["subdomains"][sd_code]["final_score"] <= 3.0

        wm_caps = [c for c in result["caps_applied"] if c.get("domain") == "WM"]
        assert len(wm_caps) == 1
        assert wm_caps[0]["cap"] == 3.0

    # ── Phase 2 (2c): deterministic weakest-link trigger. The engine now
    # filters to non-draft, non-N/A, scored responses and triggers on the
    # MINIMUM numeric_score instead of an unordered .first(). ──

    def test_draft_score_1_does_not_trigger_critical_cap(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id,
            [
                # Draft "1" on the critical question must be ignored…
                {"question_code": "LC.2-01", "role": "TECHNICIAN", "score": 1.0,
                 "is_draft": True},
                # …while the submitted answer (5) does not trigger.
                {"question_code": "LC.2-01", "role": "SUPERVISOR", "score": 5.0},
                ("LC.1-01", "TECHNICIAN", 5.0, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        lc_caps = [c for c in result["caps_applied"] if c.get("domain") == "LC"]
        assert lc_caps == []
        assert result["domains"]["LC"]["subdomains"]["LC.1"]["final_score"] == 5.0

    def test_two_respondents_trigger_on_minimum_score(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("LC.2-01", "SUPERVISOR", 3.0, None),
                ("LC.2-01", "TECHNICIAN", 1.0, None),  # weakest link decides
                ("LC.1-01", "TECHNICIAN", 5.0, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        lc_caps = [c for c in result["caps_applied"] if c.get("domain") == "LC"]
        assert len(lc_caps) == 1
        assert lc_caps[0]["question"] == "LC.2-01"
        assert lc_caps[0]["cap"] == 2.0
        assert lc_caps[0]["trigger_score"] == 1.0
        for sd_code in ("LC.1", "LC.2"):
            assert result["domains"]["LC"]["subdomains"][sd_code]["final_score"] <= 2.0


# ═══════════════════════════════════════════
#  2. Cross-domain caps
# ═══════════════════════════════════════════

class TestCrossDomainCaps:
    def test_ai_below_2_caps_wc_lc_wm_sg_at_4(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("AI.3-01", "TECHNICIAN", 1.0, None),   # AI.3 not critical / not CMMS-required
                ("WC.2-01", "TECHNICIAN", 5.0, None),
                ("LC.1-01", "TECHNICIAN", 5.0, None),
                ("WM.1-01", "TECHNICIAN", 5.0, None),
                ("SG.2-01", "TECHNICIAN", 5.0, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        assert result["domains"]["AI"]["score"] < 2.0
        for code in ("WC", "LC", "WM", "SG"):
            assert result["domains"][code]["score"] == 4.0

        ai_cap_targets = {
            c["target"] for c in result["caps_applied"]
            if c.get("label", "").startswith("AI < 2.0")
        }
        assert ai_cap_targets == {"WC", "LC", "WM", "SG"}

    def test_sg_below_2_caps_overall_rmi_at_3_5(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("WC.2-01", "TECHNICIAN", 5.0, None),
                ("LC.3-01", "TECHNICIAN", 5.0, None),
                ("WM.1-01", "TECHNICIAN", 5.0, None),
                ("AI.3-01", "TECHNICIAN", 5.0, None),
                ("SG.2-01", "TECHNICIAN", 1.0, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        assert result["domains"]["SG"]["score"] < 2.0
        # Unclamped weighted mean would be (5+5+5+5+1)/5 = 4.2; SG<2.0 caps overall at 3.5.
        assert result["overall_rmi"] == 3.5

        overall_caps = [c for c in result["caps_applied"] if c.get("target") == "__overall__"]
        assert len(overall_caps) == 1
        assert overall_caps[0]["cap"] == 3.5


# ═══════════════════════════════════════════
#  3. CMMS evidence caps
# ═══════════════════════════════════════════

class TestCmmsEvidenceCaps:
    def test_no_snapshot_caps_ai1_ai2_wm2(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("AI.1-01", "TECHNICIAN", 5.0, None),  # critical Q, but score != 1, no critical trigger
                ("AI.2-01", "TECHNICIAN", 5.0, None),
                ("WM.2-01", "TECHNICIAN", 5.0, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        assert result["domains"]["AI"]["subdomains"]["AI.1"]["final_score"] <= 2.0
        assert result["domains"]["AI"]["subdomains"]["AI.2"]["final_score"] <= 2.5
        assert result["domains"]["WM"]["subdomains"]["WM.2"]["final_score"] <= 3.0

    def test_metrics_derived_caps_via_direct_call(self, db_session, make_user):
        """Call _apply_cmms_evidence_caps directly with hand-built sd_results,
        as suggested — wiring a real snapshot through the upload API is fiddly
        and unnecessary for a unit-level characterization test."""
        from scoring_engine_v2 import ScoringEngineV2
        from models_v2 import AssessmentMode, AssessmentV2, CMMSUploadV2

        user, _ = make_user()
        a = AssessmentV2(
            client_name="ACME", site_name="Plant A",
            assessment_mode=AssessmentMode.STANDARD,
            assessment_date=datetime(2026, 1, 1),
            status="in_progress", creator_id=user.id,
        )
        db_session.add(a)
        db_session.flush()

        db_session.add(CMMSUploadV2(
            assessment_id=a.id, kind="work_orders", file_path="wo.csv", status="processed",
            metrics={"data_quality": {"score": 3.0}, "reactive_ratio": {"reactive_ratio": 0.6}},
        ))
        db_session.add(CMMSUploadV2(
            assessment_id=a.id, kind="pm", file_path="pm.csv", status="processed",
            metrics={"pm_compliance_rate": 0.6},
        ))
        db_session.commit()

        sd_results = {
            "AI.1": {"final_score": 5.0, "cap_applied": False, "cap_reason": None},
            "AI.2": {"final_score": 5.0, "cap_applied": False, "cap_reason": None},
            "WM.1": {"final_score": 5.0, "cap_applied": False, "cap_reason": None},
            "WM.2": {"final_score": 5.0, "cap_applied": False, "cap_reason": None},
        }
        engine = ScoringEngineV2(db_session)
        engine._apply_cmms_evidence_caps(a.id, sd_results)

        assert sd_results["AI.2"]["final_score"] == pytest.approx(3.5)   # dq(3.0) + 0.5
        assert sd_results["WM.1"]["final_score"] == pytest.approx(3.0)   # reactive_ratio 0.6 > 0.5
        assert sd_results["WM.2"]["final_score"] == pytest.approx(3.7)   # 1.0 + 0.6*4.0 + 0.3
        # NOTE: current behavior — a "work_orders" snapshot being present satisfies
        # AI.1's `needs`, so the no-snapshot cap is skipped for AI.1. But no
        # metrics-derived formula targets AI.1 (only AI.2 gets the data-quality
        # cap), so a present-but-poor-quality snapshot leaves AI.1 completely
        # uncapped by this function.
        assert sd_results["AI.1"]["final_score"] == 5.0


# ═══════════════════════════════════════════
#  4. Velocity
# ═══════════════════════════════════════════

class TestVelocity:
    def test_baseline_when_no_prior_assessment(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2
        from models_v2 import AssessmentMode, AssessmentV2

        user, _ = make_user()
        a = AssessmentV2(
            client_name="ACME", site_name="Solo Site",
            assessment_mode=AssessmentMode.STANDARD,
            assessment_date=datetime(2026, 1, 1), status="in_progress",
            creator_id=user.id, overall_rmi=3.0,
        )
        db_session.add(a)
        db_session.commit()
        db_session.refresh(a)

        engine = ScoringEngineV2(db_session)
        result = engine._calculate_velocity(a)
        assert result == {"status": "baseline", "message": "No previous assessment for velocity"}

    @pytest.mark.parametrize(
        "delta, expected_label",
        [
            (1.5, "Suspicious — verify evidence"),
            (0.8, "Rapid improvement"),
            (0.5, "Healthy improvement"),
            (0.1, "Slow improvement"),
            (-0.3, "Stagnation"),
            (-0.6, "Regression"),
        ],
    )
    def test_interpretation_bands(self, db_session, make_user, delta, expected_label):
        from scoring_engine_v2 import ScoringEngineV2
        from models_v2 import AssessmentMode, AssessmentV2

        user, _ = make_user()
        site = f"Site {expected_label}"
        prev_date = datetime(2025, 1, 1)
        curr_date = datetime(2026, 1, 1)  # ~365 days later (~12 months)

        previous = AssessmentV2(
            client_name="ACME", site_name=site, assessment_mode=AssessmentMode.STANDARD,
            assessment_date=prev_date, status="finalized", creator_id=user.id,
            overall_rmi=3.0,
        )
        db_session.add(previous)
        db_session.flush()

        current = AssessmentV2(
            client_name="ACME", site_name=site, assessment_mode=AssessmentMode.STANDARD,
            assessment_date=curr_date, status="in_progress", creator_id=user.id,
            overall_rmi=round(3.0 + delta, 2),
        )
        db_session.add(current)
        db_session.commit()
        db_session.refresh(current)

        engine = ScoringEngineV2(db_session)
        result = engine._calculate_velocity(current)

        months = max((curr_date - prev_date).days / 30.44, 1)
        expected_velocity = round((current.overall_rmi - previous.overall_rmi) / (months / 12), 2)

        assert result["status"] == "calculated"
        assert result["velocity_per_year"] == expected_velocity
        assert result["interpretation"] == expected_label


# ═══════════════════════════════════════════
#  5. Blind spots
# ═══════════════════════════════════════════

class TestBlindSpots:
    def test_variance_1_6_is_warning(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, sds, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("WC.1-05", "TECHNICIAN", 5.0, None),
                ("WC.1-06", "MANAGER", 3.4, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        bs = engine._detect_blind_spot(a.id, sds["WC.1"])
        assert bs is not None
        assert bs["variance"] == 1.6
        assert bs["severity"] == "warning"

    def test_variance_2_2_is_critical(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, sds, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("WC.1-05", "TECHNICIAN", 5.0, None),
                ("WC.1-06", "MANAGER", 2.8, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        bs = engine._detect_blind_spot(a.id, sds["WC.1"])
        assert bs is not None
        assert bs["variance"] == 2.2
        assert bs["severity"] == "critical"

    def test_single_role_returns_none(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, sds, _ = make_scored_assessment(
            db_session, user.id,
            [("WC.1-05", "TECHNICIAN", 5.0, None)],
        )
        engine = ScoringEngineV2(db_session)
        bs = engine._detect_blind_spot(a.id, sds["WC.1"])
        assert bs is None


# ═══════════════════════════════════════════
#  6. ISO 55001 readiness
# ═══════════════════════════════════════════

class TestIsoReadiness:
    def test_fraction_of_subdomains_at_or_above_3(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        engine = ScoringEngineV2(db_session)
        sd_results = {
            "A": {"final_score": 3.5},
            "B": {"final_score": 2.9},
            "C": {"final_score": 4.0},
        }
        result = engine._iso_readiness(sd_results)
        assert result == pytest.approx(2 / 3)


# ═══════════════════════════════════════════
#  7. Overall RMI weighting
# ═══════════════════════════════════════════

class TestOverallRmiWeighting:
    RESPONSES = [
        ("WC.2-01", "TECHNICIAN", 4.0, None),
        ("LC.3-01", "TECHNICIAN", 3.0, None),
        ("WM.1-01", "TECHNICIAN", 2.5, None),
        ("AI.3-01", "TECHNICIAN", 4.5, None),
        ("SG.2-01", "TECHNICIAN", 3.5, None),
    ]

    def test_default_equal_weights(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(db_session, user.id, self.RESPONSES)
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        expected = round((4.0 + 3.0 + 2.5 + 4.5 + 3.5) / 5, 2)
        assert result["overall_rmi"] == expected == 3.5

    def test_industry_weight_override_utl(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id, self.RESPONSES, industry="UTL",
        )
        engine = ScoringEngineV2(db_session)
        result = engine.calculate(a.id, persist=False)

        weights = ScoringEngineV2.INDUSTRY_WEIGHTS["UTL"]
        expected = round(
            4.0 * weights["WC"] + 3.0 * weights["LC"] + 2.5 * weights["WM"]
            + 4.5 * weights["AI"] + 3.5 * weights["SG"],
            2,
        )
        assert result["overall_rmi"] == expected


# ═══════════════════════════════════════════
#  8. Role weights
# ═══════════════════════════════════════════

class TestRoleWeights:
    def test_technician_vs_manager_weighted_mean(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, sds, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("WC.2-05", "TECHNICIAN", 5.0, None),
                ("WC.2-05", "MANAGER", 1.0, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine._score_subdomain(a.id, sds["WC.2"], a.assessment_mode)

        tech_w = ScoringEngineV2.ROLE_WEIGHTS["TECHNICIAN"]
        mgr_w = ScoringEngineV2.ROLE_WEIGHTS["MANAGER"]
        expected = round((5.0 * tech_w + 1.0 * mgr_w) / (tech_w + mgr_w), 2)
        assert result["final_score"] == expected == 3.8

    def test_operations_weight_applied(self, db_session, make_user):
        """OPERATIONS is explicitly mapped at 0.20 (SCORING_POLICY.md §3)."""
        from scoring_engine_v2 import ScoringEngineV2

        assert ScoringEngineV2.ROLE_WEIGHTS["OPERATIONS"] == 0.20

        user, _ = make_user()
        a, sds, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("LC.1-01", "TECHNICIAN", 5.0, None),
                ("LC.1-01", "OPERATIONS", 2.0, None),
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine._score_subdomain(a.id, sds["LC.1"], a.assessment_mode)

        expected = round((5.0 * 0.35 + 2.0 * 0.20) / (0.35 + 0.20), 2)
        assert result["final_score"] == expected

    def test_unmapped_role_falls_back_to_neutral_with_warning(
        self, db_session, make_user, caplog
    ):
        """A response with no mapped role gets neutral 0.20 and logs a warning."""
        import logging
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, sds, _ = make_scored_assessment(
            db_session, user.id,
            [("WC.2-05", None, 4.0, None)],  # respondent_role=None → unmapped
        )
        engine = ScoringEngineV2(db_session)
        with caplog.at_level(logging.WARNING, logger="scoring_engine_v2"):
            result = engine._score_subdomain(a.id, sds["WC.2"], a.assessment_mode)

        # Weight cancels in a single-response mean; the observable contract is
        # the score still computes and the fallback is loudly logged.
        assert result["final_score"] == 4.0
        assert any("Unmapped respondent role" in r.message for r in caplog.records)


# ═══════════════════════════════════════════
#  9. Evidence-grade multiplier stacking
# ═══════════════════════════════════════════

class TestEvidenceGradeMultiplier:
    def test_grade_c_multiplies_by_0_85(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, sds, _ = make_scored_assessment(
            db_session, user.id,
            [
                {
                    "question_code": "WC.3-01", "role": "TECHNICIAN", "score": 5.0,
                    "evidence_status": "accepted", "evidence_grade": "C",
                    "evidence_required": True,
                },
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine._score_subdomain(a.id, sds["WC.3"], a.assessment_mode)
        assert result["final_score"] == 4.25  # 5.0 * 0.85

    def test_grade_none_multiplier_is_1(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2

        user, _ = make_user()
        a, sds, _ = make_scored_assessment(
            db_session, user.id,
            [
                {
                    "question_code": "WC.3-01", "role": "TECHNICIAN", "score": 5.0,
                    "evidence_status": "accepted", "evidence_grade": None,
                    "evidence_required": True,
                },
            ],
        )
        engine = ScoringEngineV2(db_session)
        result = engine._score_subdomain(a.id, sds["WC.3"], a.assessment_mode)
        assert result["final_score"] == 5.0


# ═══════════════════════════════════════════
#  10. Persist true/false
# ═══════════════════════════════════════════

class TestCalculatePersist:
    def test_persist_true_writes_subdomain_scores_and_overall_rmi(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2
        from models_v2 import SubdomainScore

        user, _ = make_user()
        a, _, _ = make_scored_assessment(db_session, user.id, [("WC.2-01", "TECHNICIAN", 4.0, None)])
        engine = ScoringEngineV2(db_session)
        engine.calculate(a.id, persist=True)

        db_session.refresh(a)
        assert a.overall_rmi is not None
        rows = db_session.query(SubdomainScore).filter(SubdomainScore.assessment_id == a.id).all()
        assert len(rows) > 0

    def test_persist_false_writes_nothing(self, db_session, make_user):
        from scoring_engine_v2 import ScoringEngineV2
        from models_v2 import SubdomainScore

        user, _ = make_user()
        a, _, _ = make_scored_assessment(db_session, user.id, [("WC.2-01", "TECHNICIAN", 4.0, None)])
        engine = ScoringEngineV2(db_session)
        engine.calculate(a.id, persist=False)

        db_session.refresh(a)
        assert a.overall_rmi is None
        rows = db_session.query(SubdomainScore).filter(SubdomainScore.assessment_id == a.id).all()
        assert rows == []


# ═══════════════════════════════════════════
#  11. Confidence: N/A responses excluded from the evidence-gap dock
# ═══════════════════════════════════════════

class TestConfidenceNaExclusion:
    def test_na_response_at_pending_evidence_does_not_dock(self, db_session, make_user):
        """SCORING_POLICY.md §7: the evidence-gap dock is a fraction of non-N/A
        responses — an N/A row parked at pending_evidence must not inflate the
        numerator (it is excluded from the denominator too)."""
        from scoring_engine_v2 import ScoringEngineV2
        from models_v2 import AssessmentMode

        user, _ = make_user()
        a, _, _ = make_scored_assessment(
            db_session, user.id,
            [
                ("WC.1-01", "TECHNICIAN", 4.0, None),
                {
                    "question_code": "WC.1-02", "role": "TECHNICIAN", "score": None,
                    "evidence_status": "pending_evidence", "evidence_required": True,
                    "is_na": True,
                },
            ],
        )
        conf = ScoringEngineV2(db_session)._calculate_confidence(
            a.id, AssessmentMode.STANDARD, []
        )
        assert conf == 1.0
