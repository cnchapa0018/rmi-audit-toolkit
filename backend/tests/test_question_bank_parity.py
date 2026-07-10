"""Question-bank parity tests (Phase 2a).

The repo used to carry TWO question banks: docs/rmi-vnext/04-question-bank.json
(150 questions, no OPERATIONS role) and backend/04-question-bank.json (157
questions incl. LC.1-OP*/LC.3-OP*). The seeder preferred the docs/ copy while
the b2d3f4a5c6e7 migration preferred backend/, so a fresh `init_db.py` seed
diverged from a migrated production database. The docs copy is now deleted and
both resolvers point at backend/04-question-bank.json — these tests lock that
in.
"""
import importlib.util
import json
import random
from pathlib import Path

import pytest

from question_bank_v2 import ROLE_MAP, _locate_json, seed_question_bank_v2
from models_v2 import QuestionV2, TargetRoleV2

BACKEND_DIR = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    BACKEND_DIR / "alembic" / "versions"
    / "b2d3f4a5c6e7_add_operations_role_questions.py"
)

OPS_CODES = {
    "LC.1-OP1", "LC.1-OP2", "LC.1-OP3",
    "LC.3-OP1", "LC.3-OP2", "LC.3-OP3", "LC.3-OP4",
}


def _load_migration_module():
    spec = importlib.util.spec_from_file_location(
        "migration_b2d3f4a5c6e7", MIGRATION_PATH
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _bank_questions() -> dict:
    """{question_code: question-dict} straight from the canonical JSON."""
    with open(_locate_json(), encoding="utf-8") as f:
        data = json.load(f)
    return {
        q["question_code"]: q
        for d in data["domains"]
        for sd in d["subdomains"]
        for q in sd["questions"]
    }


def test_seeder_and_migration_resolve_same_bank_file():
    """(a) The seeder and the enum migration must read the SAME file."""
    seeder_path = _locate_json().resolve()
    mig = _load_migration_module()
    mig_path = mig._locate_bank()
    assert mig_path is not None, "migration _locate_bank() found no bank file"
    assert Path(mig_path).resolve() == seeder_path
    assert seeder_path.exists()
    assert seeder_path.name == "04-question-bank.json"
    # And it is the backend copy, not a docs/ copy.
    assert seeder_path.parent == BACKEND_DIR


def test_bank_json_has_157_questions_including_operations():
    """(b) Canonical bank: 157 questions, incl. the 7 OPERATIONS items."""
    bank = _bank_questions()
    assert len(bank) == 157

    for code in OPS_CODES:
        assert code in bank, f"{code} missing from canonical bank"
        assert bank[code]["target_role"] == "OPERATIONS"

    # No other question claims the OPERATIONS role.
    ops_in_bank = {c for c, q in bank.items()
                   if (q.get("target_role") or "").upper() == "OPERATIONS"}
    assert ops_in_bank == OPS_CODES


def test_fresh_seed_matches_bank_json(db_session):
    """(c) A fresh seed yields exactly the JSON's question_code set, with
    matching per-question fields for the 7 ops questions + 5 random others."""
    seed_question_bank_v2(db_session)

    bank = _bank_questions()
    seeded = {q.question_code: q for q in db_session.query(QuestionV2).all()}
    assert set(seeded) == set(bank)
    assert len(seeded) == 157

    others = random.Random(42).sample(sorted(set(bank) - OPS_CODES), 5)
    for code in sorted(OPS_CODES) + others:
        j, q = bank[code], seeded[code]
        assert q.question_type == j["question_type"], code
        assert q.weight == pytest.approx(j.get("weight", 1.0)), code
        # The seeder maps JSON role strings to enums (AUDITOR → RE).
        expected_role = ROLE_MAP.get(j.get("target_role"), TargetRoleV2.TECHNICIAN)
        assert q.target_role == expected_role, code
        assert q.is_critical == j.get("is_critical", False), code
        assert q.evidence_required == j.get("evidence_required", False), code

    # The 7 ops questions specifically carry the OPERATIONS enum.
    for code in OPS_CODES:
        assert seeded[code].target_role == TargetRoleV2.OPERATIONS


def test_scoring_rubric_levels_are_1_through_5():
    """Every question's scoring_rubric key set must be a subset of {"1".."5"}
    (the numeric answer scale the score selector renders). This guards the
    BINARY Yes/No mapping (Yes -> max rubric level, No -> 1) and the 1-5 score
    buttons for every other question type — a stray "0" or "6" key, or a
    non-numeric key, would silently break the UI mapping."""
    bank = _bank_questions()
    allowed = {"1", "2", "3", "4", "5"}
    for code, q in bank.items():
        rubric = q.get("scoring_rubric") or {}
        assert isinstance(rubric, dict), f"{code}: scoring_rubric is not a dict"
        keys = set(rubric.keys())
        assert keys, f"{code}: scoring_rubric is empty"
        assert keys <= allowed, f"{code}: scoring_rubric has out-of-range keys {keys - allowed}"
        for key in keys:
            level = int(key)
            assert 1 <= level <= 5, f"{code}: rubric level {level} outside 1..5"


def test_seeded_scoring_rubric_is_dict_not_double_encoded(db_session):
    """(d) scoring_rubric must round-trip as a dict. An older seed
    json.dumps'd it into the JSON column (a double-encoded string)."""
    seed_question_bank_v2(db_session)
    db_session.expire_all()  # force reload from the DB, not the identity map

    rows = db_session.query(QuestionV2).all()
    assert rows
    for q in rows:
        assert isinstance(q.scoring_rubric, dict), (
            f"{q.question_code}: scoring_rubric is "
            f"{type(q.scoring_rubric).__name__}, expected dict"
        )
