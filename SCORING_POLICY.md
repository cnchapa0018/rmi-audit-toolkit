# RMI Scoring Policy

Authoritative reference for how scores, caps, and evidence rules are applied.
The code in `backend/scoring_engine_v2.py` implements this policy. If they
disagree, **this document wins** — file a bug.

---

## 1. Framework

Five domains, three subdomains each. Overall RMI is a weighted mean of domain
scores; domain scores are unweighted means of their subdomains.

| Domain | Name | Default weight |
|---|---|---|
| WC | Workforce Capability | 0.20 |
| LC | Leadership & Culture | 0.20 |
| WM | Work Management | 0.20 |
| AI | Asset Information | 0.20 |
| SG | Strategy & Governance | 0.20 |

Industry modules override these (see `INDUSTRY_WEIGHTS` in `scoring_engine_v2.py`).

## 2. Score scale

Bands are contiguous half-open intervals `[low, high)` so every score in
`[1.00, 5.00]` maps to exactly one level (the top band is closed at 5.00).

| Range | Level | Label |
|---|---|---|
| 1.00 ≤ s < 2.00 | 1 | Reactive |
| 2.00 ≤ s < 3.00 | 2 | Emerging |
| 3.00 ≤ s < 3.60 | 3 | Systematic |
| 3.60 ≤ s < 4.30 | 4 | Proactive |
| 4.30 ≤ s ≤ 5.00 | 5 | Prescriptive |

## 3. Role weighting

Responses are weighted by the respondent's role.

| Role | Weight |
|---|---|
| Technician | 0.35 |
| Supervisor | 0.20 |
| Manager | 0.15 |
| Planner | 0.15 |
| Reliability Engineer | 0.15 |
| Operations | 0.20 |

Role weights are **relative** — each subdomain score is normalized by the
weighted denominator, so adding a role does not dilute the others. The five
core roles' weights sum to 1.00 and Operations enters at 0.20 (the neutral
weight); a respondent role not listed above falls back to 0.20 with a logged
warning.

Question weight (`question.weight`, default 1.0) multiplies the role weight.

## 4. Evidence policy

A response with `numeric_score >= 4` on a question where `evidence_required`
is true contributes its score to the subdomain only if `evidence_status` is
`ACCEPTED`. Otherwise the score is **soft-capped at 3.0** for the purpose of
that response's contribution.

| `evidence_status` | High score (>=4) effect |
|---|---|
| `accepted` | Score counts as-is |
| `pending_verification` | Capped at 3.0 |
| `pending_evidence` | Capped at 3.0 |
| `rejected` | Capped at 3.0 |
| `not_required` | Should not appear when `evidence_required=True`; treated as cap |

Low scores (< 4) are unaffected by the evidence cap.

### Verification flow

When a file is uploaded, the AI relevance gate reviews it: a confident
`relevant` verdict marks the response `pending_verification`, `irrelevant`
marks it `rejected`, and `unclear` (or an AI outage) leaves it
`pending_evidence` — never credited (fail-closed). Any assessment member may
then **Accept** the evidence (assigning a grade A–D, default A) or **Reject**
it via `PATCH .../responses/{question_id}/evidence-status`; this human
acceptance is the only way a response reaches `accepted` and lifts the 3.0
cap. Acceptance requires a file on record; overriding a prior rejection
requires an explanatory note; revoking an acceptance clears the grade. Every
transition is written to the audit log (`response.evidence.verify`) with the
actor and from/to statuses.

### Evidence grade multiplier

If an `evidence_grade` (A–D) is set, the response's score is multiplied by a
confidence factor before it is weighted into the subdomain mean:

| Grade | Multiplier |
|---|---|
| A | 1.00 |
| B | 0.95 |
| C | 0.85 |
| D | 0.75 |

This is a deliberate confidence discount (weaker evidence contributes a slightly
lower effective score) and stacks with the evidence-status cap above.

## 5. Weakest-link caps

A single critical failure can cap an entire domain. Defined in
`CRITICAL_CAPS`. Triggers:

| Question | Trigger | Domain cap | Reason |
|---|---|---|---|
| LC.2-01 | score == 1 | LC ≤ 2.0 | No stop-work authority |
| WM.3-03 | score ≤ 2 | WM ≤ 3.0 | LOTO compliance failure |
| AI.1-01 | score == 1 | AI ≤ 1.5 | No CMMS |
| SG.1-01 | score == 1 | SG ≤ 2.0 | No written AM policy |
| WC.1-01 | score == 1 | WC ≤ 2.5 | No equipment training |

With multiple respondents to a critical question, the **minimum** non-draft,
non-N/A numeric score decides the trigger (weakest link) and is recorded as
the trigger score.

## 6. Cross-domain caps

| If… | Then cap… | Cap | Reason |
|---|---|---|---|
| AI < 2.0 | WC, LC, WM, SG | 4.0 | Cannot verify maturity without data systems |
| LC < 2.0 | WM, WC | 3.5 | Poor leadership undermines work management & training |
| SG < 2.0 | Overall RMI | 3.5 | No strategy means no sustained improvement |

## 7. Confidence band

Confidence starts at 1.0 and is reduced by:

| Factor | Penalty |
|---|---|
| QuickScan mode | -0.25 |
| Evidence gaps (fraction of responses whose `evidence_status` is `pending_evidence` **or** `rejected`) | up to -0.30 |
| Cultural blind spot (variance ≥ 2.0) | -0.30 per |
| Cultural blind spot (variance ≥ 1.5) | -0.15 per |

The evidence-gap penalty is `(blocked / total non-N/A responses) × 0.30`.
`pending_verification` does **not** dock confidence — deliberate: the AI gate
already judged that evidence relevant and it is merely awaiting human review.

Floor at 0.30. The confidence band shown in reports is
`overall ± (1 - confidence)`.

## 8. Cultural blind spot detection

For each subdomain with responses from at least two distinct roles, compare
role-mean scores. A spread of ≥1.5 is logged as a warning blind spot; ≥2.0 is
critical. All responding roles — including Operations — participate in the
role-mean comparison.

## 9. Maturity velocity

Compares this assessment's overall RMI to the most recent prior assessment
for the same site (matched by `site_name`; no prior assessment → status
`baseline`). Velocity is annualized:

```
months   = max(days_between / 30.44, 1)
velocity_per_year = (current_rmi - previous_rmi) / (months / 12)
```

| `velocity_per_year` | Interpretation |
|---|---|
| > 1.0 | Suspicious — verify evidence |
| > 0.7 | Rapid improvement |
| > 0.3 | Healthy improvement |
| > 0 | Slow improvement |
| > -0.5 | Stagnation |
| ≤ -0.5 | Regression |

## 10. Hard caps not in this document

If you find a magic number in the code that is not documented here, **that is
a bug** — open a PR that either removes it or adds it to this doc. (The CMMS
evidence caps and ISO 55001 readiness metric are documented in §11 and §12.)

## 11. CMMS evidence caps

CMMS data snapshots (`CMMSUploadV2` rows with status `processed`) gate what
the AI.* and WM.* subdomains can claim.

**No-snapshot caps** — if no processed snapshot of the required kind exists,
the subdomain is capped:

| Subdomain | Requires snapshot kind | Cap without it | Reason |
|---|---|---|---|
| AI.1 | `work_orders` | ≤ 2.0 | No CMMS work-order export — cannot verify CMMS effectiveness |
| AI.2 | `work_orders` | ≤ 2.5 | No CMMS data export — data quality unverified |
| WM.2 | `pm` | ≤ 3.0 | No PM compliance export — PM/PdM maturity unverified |

**Metrics-derived caps** — when snapshots exist, their computed metrics cap
claims:

| Snapshot kind | Metric | Cap |
|---|---|---|
| `work_orders` | `data_quality.score` (1–5) | AI.2 ≤ score + 0.5 |
| `work_orders` | `reactive_ratio` > 0.5 | WM.1 ≤ 3.0 |
| `pm` | `pm_compliance_rate` (fraction 0–1, clamped) | WM.2 ≤ 1.0 + rate × 4.0 + 0.3 |

Note (current rule, as designed): a present `work_orders` snapshot lifts
AI.1's no-snapshot cap, and **no metrics-derived formula tightens AI.1
afterward** — only AI.2 receives the data-quality cap. A present-but-poor
snapshot therefore leaves AI.1 uncapped by this mechanism.

## 12. ISO 55001 readiness

Reported as the fraction of scored subdomains whose `final_score` is ≥ 3.0
(Systematic). No scored subdomains → not reported.
