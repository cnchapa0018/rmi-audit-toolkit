"""Regression tests for mode-based question routing (RoutingEngine).

Locks in the fix for the bug where ``assessment_modes`` was stored double-encoded
(``json.dumps`` into a JSON column) and the SQL ``.contains()`` filter raised on
Postgres ("operator does not exist: json ~~ text") — so QuickScan/Standard
returned nothing while DeepDive returned all 150. Routing now parses modes in
Python, so both a real JSON array and a double-encoded string work, and every
mode yields its expected per-subdomain count.
"""
import json

import pytest

from models_v2 import Domain, Subdomain, QuestionV2, DomainType, TargetRoleV2
from routing_engine import RoutingEngine

N_SUBDOMAINS = 3
QS_PER_SUBDOMAIN = 6


def _seed(db, *, modes_as_string):
    dom = Domain(code="WC", name="Workforce", display_order=1)
    db.add(dom)
    db.flush()
    for s in range(1, N_SUBDOMAINS + 1):
        sd = Subdomain(domain_id=dom.id, code=f"WC.{s}", name=f"Sub {s}", display_order=s)
        db.add(sd)
        db.flush()
        for q in range(1, QS_PER_SUBDOMAIN + 1):
            if q == 1:                       # the quickscan-tagged, critical one
                modes, critical = ["quickscan", "standard", "deepdive"], True
            elif q <= 4:                     # standard + deepdive
                modes, critical = ["standard", "deepdive"], False
            else:                            # deepdive-only
                modes, critical = ["deepdive"], False
            db.add(QuestionV2(
                question_code=f"WC.{s}-{q:02d}",
                question_text=f"Q{q}",
                domain=DomainType.WC,
                subdomain_id=sd.id,
                target_role=TargetRoleV2.TECHNICIAN,
                question_type="LIKERT",
                scoring_rubric={"1": "a", "5": "b"},
                # The prod bug stored this as json.dumps(...) (a string) in a JSON
                # column; exercise both shapes.
                assessment_modes=json.dumps(modes) if modes_as_string else modes,
                weight=float(QS_PER_SUBDOMAIN - q + 1),
                is_critical=critical,
                is_active=True,
            ))
    db.commit()


@pytest.mark.parametrize(
    "modes_as_string", [False, True], ids=["json-array", "double-encoded-string"]
)
def test_routing_counts_per_mode(db_session, modes_as_string):
    _seed(db_session, modes_as_string=modes_as_string)
    eng = RoutingEngine(db_session)

    # QuickScan: exactly one question per subdomain.
    assert len(eng._route_quickscan()) == N_SUBDOMAINS

    # Standard: 4-5 per subdomain (not everything, not nothing).
    std = eng._route_standard()
    assert N_SUBDOMAINS * 4 <= len(std) <= N_SUBDOMAINS * 5

    # DeepDive: every active question.
    assert len(eng._route_deepdive()) == N_SUBDOMAINS * QS_PER_SUBDOMAIN


def test_quickscan_only_picks_tagged_questions(db_session):
    _seed(db_session, modes_as_string=True)
    for q in RoutingEngine(db_session)._route_quickscan():
        assert "quickscan" in [m.lower() for m in q["assessment_modes"]]


def _seed_operations_bank(db):
    """LC.1 / LC.3 with real OPERATIONS question codes plus enough
    TECHNICIAN-targeted standard questions that Standard routing's
    min-per-subdomain back-fill never triggers. This isolates the primary
    role filter from the back-fill pool (covered separately below by
    ``test_routing_standard_backfill_excludes_operations_for_other_roles``,
    which seeds too few role-matched questions specifically to trigger it).
    """
    dom = Domain(code="LC", name="Leadership & Culture", display_order=1)
    db.add(dom)
    db.flush()
    plan = {
        "LC.1": ["LC.1-OP1", "LC.1-OP2", "LC.1-OP3"],
        "LC.3": ["LC.3-OP1", "LC.3-OP2", "LC.3-OP3", "LC.3-OP4"],
    }
    for order, (sd_code, op_codes) in enumerate(plan.items(), start=1):
        sd = Subdomain(domain_id=dom.id, code=sd_code, name=sd_code, display_order=order)
        db.add(sd)
        db.flush()
        for i in range(1, 5):  # 4 technician standard questions
            db.add(QuestionV2(
                question_code=f"{sd_code}-{i:02d}", question_text=f"{sd_code} q{i}",
                domain=DomainType.LC, subdomain_id=sd.id,
                target_role=TargetRoleV2.TECHNICIAN, question_type="LIKERT",
                scoring_rubric={"1": "a", "5": "b"},
                assessment_modes=["standard", "deepdive"],
                weight=1.0, is_critical=False, is_active=True,
            ))
        for code in op_codes:
            db.add(QuestionV2(
                question_code=code, question_text=code,
                domain=DomainType.LC, subdomain_id=sd.id,
                target_role=TargetRoleV2.OPERATIONS, question_type="LIKERT",
                scoring_rubric={"1": "a", "5": "b"},
                assessment_modes=["standard", "deepdive"],
                weight=1.5, is_critical=False, is_active=True,
            ))
    db.commit()


def test_routing_standard_includes_operations_questions_for_ops_role(db_session):
    """OPERATIONS respondents get the LC.1-OP*/LC.3-OP* questions in Standard
    mode; a TECHNICIAN respondent does not (Phase 2b OPERATIONS wiring)."""
    _seed_operations_bank(db_session)
    eng = RoutingEngine(db_session)

    ops_codes = {q["question_code"] for q in eng._route_standard(TargetRoleV2.OPERATIONS)}
    assert {"LC.1-OP1", "LC.1-OP2", "LC.1-OP3"} <= ops_codes
    assert {"LC.3-OP1", "LC.3-OP2", "LC.3-OP3", "LC.3-OP4"} <= ops_codes

    tech_codes = {q["question_code"] for q in eng._route_standard(TargetRoleV2.TECHNICIAN)}
    assert not any("-OP" in c for c in tech_codes)


def _seed_operations_backfill_bank(db):
    """A single LC.1 subdomain with only 2 TECHNICIAN-targeted standard
    questions (below STANDARD_MIN_PER_SUBDOMAIN=4), 3 OPERATIONS-targeted
    standard questions, and 3 SUPERVISOR-targeted standard questions.

    A TECHNICIAN respondent's role-matched pool has only 2 matches, so
    `_route_standard` must back-fill from the wider candidate pool to reach
    the minimum of 4 — exactly the path that used to leak OPERATIONS
    perception questions to non-Operations respondents. The SUPERVISOR
    questions give the back-fill legitimate (non-OPERATIONS) other-role
    candidates to pull from, so this test can distinguish "back-fill ran and
    correctly skipped OP" from "back-fill never ran at all".
    """
    dom = Domain(code="LC", name="Leadership & Culture", display_order=1)
    db.add(dom)
    db.flush()
    sd = Subdomain(domain_id=dom.id, code="LC.1", name="LC.1", display_order=1)
    db.add(sd)
    db.flush()

    for i in range(1, 3):  # only 2 technician standard questions
        db.add(QuestionV2(
            question_code=f"LC.1-{i:02d}", question_text=f"LC.1 tech q{i}",
            domain=DomainType.LC, subdomain_id=sd.id,
            target_role=TargetRoleV2.TECHNICIAN, question_type="LIKERT",
            scoring_rubric={"1": "a", "5": "b"},
            assessment_modes=["standard", "deepdive"],
            weight=1.0, is_critical=False, is_active=True,
        ))
    for code in ("LC.1-OP1", "LC.1-OP2", "LC.1-OP3"):
        db.add(QuestionV2(
            question_code=code, question_text=code,
            domain=DomainType.LC, subdomain_id=sd.id,
            target_role=TargetRoleV2.OPERATIONS, question_type="LIKERT",
            scoring_rubric={"1": "a", "5": "b"},
            assessment_modes=["standard", "deepdive"],
            weight=1.5, is_critical=False, is_active=True,
        ))
    for i in range(1, 4):  # legitimate other-role back-fill candidates
        db.add(QuestionV2(
            question_code=f"LC.1-SUP{i}", question_text=f"LC.1 supervisor q{i}",
            domain=DomainType.LC, subdomain_id=sd.id,
            target_role=TargetRoleV2.SUPERVISOR, question_type="LIKERT",
            scoring_rubric={"1": "a", "5": "b"},
            assessment_modes=["standard", "deepdive"],
            weight=0.9, is_critical=False, is_active=True,
        ))
    db.commit()


def test_routing_standard_backfill_excludes_operations_for_other_roles(db_session):
    """A technician's Standard routing back-fill must never pull in
    OPERATIONS-targeted questions, even when the role-matched pool is too
    small to hit STANDARD_MIN_PER_SUBDOMAIN and back-fill triggers."""
    _seed_operations_backfill_bank(db_session)
    eng = RoutingEngine(db_session)

    tech = eng._route_standard(TargetRoleV2.TECHNICIAN)
    tech_codes = {q["question_code"] for q in tech}
    # Back-fill did trigger and pulled in the (non-OP) supervisor questions to
    # reach the per-subdomain minimum, proving this test actually exercises
    # the back-fill path rather than trivially passing on an empty pool.
    assert len(tech) == 4
    assert {"LC.1-01", "LC.1-02"} <= tech_codes
    assert any(c.startswith("LC.1-SUP") for c in tech_codes)
    assert not any(q["target_role"] == "OPERATIONS" for q in tech)
    assert not any("-OP" in c for c in tech_codes)

    # Sanity: an OPERATIONS respondent still gets the ops questions.
    ops = eng._route_standard(TargetRoleV2.OPERATIONS)
    ops_codes = {q["question_code"] for q in ops}
    assert {"LC.1-OP1", "LC.1-OP2", "LC.1-OP3"} <= ops_codes


def test_routing_standard_backfill_starves_rather_than_leaks_operations(db_session, caplog):
    """When the ONLY remaining back-fill candidates are OPERATIONS-targeted,
    a non-Operations respondent's subdomain runs short of
    STANDARD_MIN_PER_SUBDOMAIN rather than leaking perception questions —
    a deliberate trade-off, made observable via a logged warning."""
    import logging

    dom = Domain(code="LC", name="Leadership & Culture", display_order=1)
    db_session.add(dom)
    db_session.flush()
    sd = Subdomain(domain_id=dom.id, code="LC.1", name="LC.1", display_order=1)
    db_session.add(sd)
    db_session.flush()
    for i in range(1, 3):  # only 2 technician standard questions, nothing else but OP
        db_session.add(QuestionV2(
            question_code=f"LC.1-{i:02d}", question_text=f"LC.1 tech q{i}",
            domain=DomainType.LC, subdomain_id=sd.id,
            target_role=TargetRoleV2.TECHNICIAN, question_type="LIKERT",
            scoring_rubric={"1": "a", "5": "b"},
            assessment_modes=["standard", "deepdive"],
            weight=1.0, is_critical=False, is_active=True,
        ))
    for code in ("LC.1-OP1", "LC.1-OP2", "LC.1-OP3"):
        db_session.add(QuestionV2(
            question_code=code, question_text=code,
            domain=DomainType.LC, subdomain_id=sd.id,
            target_role=TargetRoleV2.OPERATIONS, question_type="LIKERT",
            scoring_rubric={"1": "a", "5": "b"},
            assessment_modes=["standard", "deepdive"],
            weight=1.5, is_critical=False, is_active=True,
        ))
    db_session.commit()

    eng = RoutingEngine(db_session)
    with caplog.at_level(logging.WARNING, logger="routing_engine"):
        tech = eng._route_standard(TargetRoleV2.TECHNICIAN)

    tech_codes = {q["question_code"] for q in tech}
    assert tech_codes == {"LC.1-01", "LC.1-02"}  # short of the 4 minimum
    assert not any("-OP" in c for c in tech_codes)
    assert any("under-filled subdomain LC.1" in r.message for r in caplog.records)
