# RMI Audit Toolkit

NextBelt LLC's internal Reliability Maturity Index (RMI) audit platform.
Used by NextBelt consultants to run scored, evidence-backed reliability
assessments on client sites and produce executive PDF reports.

> **Treat this as a client-facing tool even though it is internal.** It holds
> assessment data tied to named clients. Follow the [security
> policy](#security-policy) below when touching auth, secrets, or uploads.

## Stack

- **Backend:** FastAPI · SQLAlchemy 2 · Pydantic 2 · Supabase Auth (JWT) + legacy bcrypt fallback
- **Frontend:** React 18 · TypeScript · Vite · Zustand · Recharts
- **Database:** PostgreSQL (Railway) · SQLite (local)
- **Hosting:** Railway — backend is a **Dockerfile** service (Playwright/Chromium
  base image) reached over IPv6-only private networking; frontend is NIXPACKS,
  served with `serve`. See [Deployment](#deployment).
- **Reports:** primary renderer is HTML→PDF via headless Chromium
  (`report_renderer.py`); falls back to ReportLab + matplotlib
  (`report_generator_v2.py`) if Chromium is unavailable.

## Architecture

```
┌────────────┐    HTTPS    ┌──────────────────┐    SQL    ┌──────────┐
│  Browser   │ ──────────► │ FastAPI backend  │ ────────► │ Postgres │
│  (React)   │ ◄────────── │  /api/v2/* + auth│ ◄──────── │          │
└────────────┘             └──────────────────┘           └──────────┘
                                  │
                                  ▼
                          ./uploads/assessments/<id>/cmms/...
                          (authenticated downloads only)
```

The product API lives under **`/api/v2/`** (5-domain × 15-subdomain
framework). Finalize and report generation/download
(`/assessments/{id}/finalize`, `/generate-report`, `/report/download`) stay
at root rather than under `/api/v2/` for frontend-compatibility reasons, but
they operate on the same v2 assessment IDs and models.

## Local setup

### Backend

```powershell
cd backend
pip install -r requirements.txt

# REQUIRED — refuses to boot without a strong key in production
$env:SECRET_KEY = "$(python -c "import secrets; print(secrets.token_urlsafe(48))")"
$env:ENVIRONMENT = "development"

# Optional: seed the first admin user (skip to add users via /register later)
$env:INITIAL_ADMIN_EMAIL = "you@example.com"
$env:INITIAL_ADMIN_PASSWORD = "ALongStrongPassword!2026"

python init_db.py
python -m uvicorn main:app --reload --port 8000
```

API → http://localhost:8000 · Swagger UI → http://localhost:8000/docs ·
Health → http://localhost:8000/healthz

### Frontend

```powershell
cd frontend
npm install
npm run dev
```

UI → http://localhost:3000 (proxies API calls to `http://localhost:8000`).

## Authentication

Primary auth is **Supabase**: the frontend signs users in via Supabase and
sends the Supabase access token (ES256, signed by the project's current JWT
key) to the backend, which verifies it against the project's public JWKS —
no shared secret needed. A first-time Supabase user is auto-provisioned a
`User` row (role=auditor); access is restricted to `ALLOWED_EMAIL_DOMAIN`
(defense-in-depth alongside a Supabase signup trigger). Password reset is
handled entirely by Supabase — the backend no longer exposes
`/password-reset/*`.

- `POST /token` — legacy OAuth2 password flow, kept **test-only**; no
  frontend caller. Still rate-limited per IP+email (`LOGIN_RATE_LIMIT_PER_MIN`,
  default 10) and bcrypt-backed.
- `GET /users/me` — returns the bearer's user record (works with either a
  Supabase token or a legacy `/token` JWT).

See `backend/auth.py`'s module docstring for the full verification flow.

## Security policy

- **`SECRET_KEY` must be set** in any environment with `ENVIRONMENT=production`.
  The app refuses to boot if the key is the default or shorter than 32 chars.
- **No public uploads.** Evidence files are served only via authenticated
  `GET /uploads/{path}`; files under `uploads/assessments/<id>/` are scoped
  by per-assessment membership.
- **Uploads are sanitized.** Filenames are stripped, randomized, and validated
  against an extension allowlist (`csv, xls, xlsx, pdf, png, jpg, jpeg`).
  `MAX_UPLOAD_SIZE` is enforced server-side.
- **Per-assessment RBAC.** A user can read or modify an assessment iff they
  are an admin, the creator, or an explicit member (`assessment_members`).
- **Audit log.** Every login, user mutation, finalize, and scoring call
  writes to the `audit_log` table.
- **No committed secrets.** `supa_vars.json` was removed; `.gitignore`
  excludes any `*vars*.json`, `*secrets*.json`, `*credentials*.json`, and `.env*`.

If you suspect a secret was committed, rotate it immediately:
1. Railway → Postgres → reset password
2. Railway → backend service → regenerate `SECRET_KEY`
3. Supabase → Project Settings → API → rotate `service_role` and `anon` keys

## Scoring policy

See [SCORING_POLICY.md](SCORING_POLICY.md) — every cap, threshold, and weight
is documented there. The implementation is in
`backend/scoring_engine_v2.py`. Evidence only lifts the scoring cap after
**both** a confident `relevant` verdict from the AI relevance gate
(`backend/ai_scoring.py`) **and** human acceptance (`PATCH
.../evidence-status`) — this is deliberately fail-closed: an `unclear`
verdict or an AI-provider outage docks confidence rather than crediting it.

## Testing

```powershell
cd backend
pytest
```

The suite covers:
- Login / wrong-password / unknown-user paths (`tests/test_auth_routes.py`)
- Security helpers — rate limiting, filename sanitization (`tests/test_security_utils.py`)
- Per-assessment RBAC (`tests/test_rbac.py`)
- SECRET_KEY hardening (`tests/test_secret_check.py`)
- Upload sanitization, size, extension allowlist (`tests/test_upload_safety.py`)
- Local storage backend put/stream/parse (`tests/test_storage_local.py`)
- Alembic migration forward/rollback + `create_all` parity (`tests/test_migrations.py`)
- Question bank load parity between the seeder and `backend/04-question-bank.json`
  (`tests/test_question_bank_parity.py`)
- Mode-based question routing (QuickScan/Standard/DeepDive) (`tests/test_routing_modes.py`)
- Maintenance–Operations perception-gap alignment (`tests/test_ops_alignment.py`)
- Scoring engine unit/characterization tests + maturity-band math
  (`tests/test_scoring_engine_units.py`, `tests/test_scoring_v2_math.py`)
- Evidence cap regression (`tests/test_scoring_evidence_cap.py`)
- CMMS metric calculators — percent-vs-fraction regression (`tests/test_cmms_metrics.py`)
- AI evidence relevance gate: verdict parsing, fail-closed confidence impact
  (`tests/test_evidence_gate.py`, `tests/test_ai_analyze_evidence.py`)
- Human evidence-verification endpoint (accept/reject, grading, fail-closed
  guarantees) (`tests/test_evidence_verification.py`)
- Report generation smoke test — real non-empty PDF, read-only w.r.t. scores
  (`tests/test_report_smoke.py`)

CI runs the same set on every push/PR (`.github/workflows/ci.yml`) plus
`pip-audit`, `npm audit`, and a secret-name scan that fails the build if
files matching `supa_vars*.json` / `*credentials*.json` are ever tracked.

## Deployment

- **Backend:** `backend/railway.json` builds a **Dockerfile** service
  (`builder: "DOCKERFILE"`, `startCommand: "python serve.py"`) FROM the
  official Playwright Python image, so headless Chromium (the premium
  HTML→PDF renderer) works reliably in production — Nixpacks' Chromium
  install doesn't expose the shared libraries Chromium needs. Railway
  reaches Dockerfile services over **IPv6-only** private networking, so
  `backend/serve.py` (not plain `uvicorn`) is the entrypoint: it (1) polls
  the DB with a bounded timeout until reachable, since a naive connect at
  t=0 can hang past the healthcheck window, (2) runs Alembic migrations
  synchronously once the DB is confirmed up, and (3) binds a single
  **dual-stack** socket (`IPV6_V6ONLY` disabled) so the app answers on both
  IPv6 and IPv4 — `uvicorn --host 0.0.0.0` alone binds only one stack and
  silently fails Railway's healthcheck with no container logs. **Never
  revert to a plain `uvicorn main:app --host 0.0.0.0` start command or an
  unguarded synchronous migrate-then-serve.**
- **Frontend:** `frontend/railway.json` — NIXPACKS, builds with
  `tsc && vite build`, serves the static `dist/` with `serve` (NOT `vite preview`).

See [DEPLOYMENT.md](DEPLOYMENT.md) for the full Railway + Supabase setup.

## Maintenance

- `scripts/cleanup_dead_files.sh` — removes dead one-off backend scripts.
- `scripts/rotate_secrets.sh` — rotates `SECRET_KEY` + Supabase keys + Railway
  Postgres password; pushes new values to Railway and redeploys.
- `scripts/setup_supabase_storage.sh` — creates the private `evidence`
  bucket and switches the backend to `STORAGE_BACKEND=supabase`.

### Migrations (Alembic)

Schema is owned by Alembic; see [backend/alembic/README.md](backend/alembic/README.md).
On deploy, `backend/serve.py` runs `migrate.py` (a self-healing wrapper
around `alembic upgrade head` — see its docstring) once the database is
confirmed reachable, before it starts serving (see
[Deployment](#deployment)).

```bash
cd backend
alembic revision --autogenerate -m "describe change"   # after editing a model
alembic upgrade head
alembic downgrade -1
```

To switch the existing Railway DB to Alembic without re-applying DDL:

```bash
railway run --service rmi-audit-toolkit-backend alembic stamp ac8ed3c6f884
```

### Storage

`STORAGE_BACKEND=local` (default, dev) or `supabase` (production). See
`backend/storage.py`. Files live under
`assessments/<id>/<kind>/<uuid_filename>` so the per-assessment RBAC in
`GET /uploads/{path}` can enforce ownership at download time.

## Module index

| Module | Purpose |
|---|---|
| `backend/main.py` | App entry, legacy `/token` auth, upload download, finalize/report routes |
| `backend/api_v2.py` | v2 product API (`/api/v2/*`) |
| `backend/auth.py` | Supabase JWT (JWKS) verification + legacy `/token` HS256 fallback |
| `backend/config.py` | Settings + production secret check |
| `backend/security_utils.py` | Upload sanitization, rate limiter |
| `backend/rbac.py` | Per-assessment ownership checks |
| `backend/audit.py` | Audit log helper |
| `backend/storage.py` | Local vs Supabase Storage adapter for evidence/CMMS uploads |
| `backend/serve.py` | Production entrypoint — DB wait, migrate, dual-stack (IPv6+IPv4) uvicorn bind |
| `backend/models.py` | `User` + `Report` (shared identity + PDF registry) |
| `backend/models_v2.py` | v2 models (domains, subdomains, assessments, scores, etc.) |
| `backend/models_extra.py` | `audit_log` + `assessment_members` |
| `backend/scoring_engine_v2.py` | Maturity scoring — evidence caps, weakest-link rules, confidence bands |
| `backend/report_generator_v2.py` | ReportLab/matplotlib PDF generator (fallback renderer) |
| `backend/report_renderer.py` | Primary HTML→PDF renderer (Playwright/Chromium); falls back to `report_generator_v2` on render failure |
| `backend/routing_engine.py` | Question routing by assessment mode (QuickScan/Standard/DeepDive) + role |
| `backend/question_bank_v2.py` | Seeds the DB from `backend/04-question-bank.json` |
| `backend/benchmarking_engine.py` | Percentile ranking + peer-group benchmarking |
| `backend/practice_engine.py` | Practice library + prioritized improvement recommendations |
| `backend/cmms_metrics.py` | CMMS metric calculators (reactive ratio, PM compliance, etc.) |
| `backend/data_analysis_module.py` | CMMS work-order import + analysis |
| `backend/iso_55001.py` | ISO 55001 clause taxonomy + certification-readiness gap report |
| `backend/ai_scoring.py` | AI evidence relevance gate (fail-closed) via `reliability_expert.py` persona |
| `backend/reliability_expert.py` | Senior-CMRP/CRL persona + RMI framework grounding for the AI layer |
| `frontend/src/App.tsx` | Route table + auth header |
| `frontend/src/api/client.ts` | Auth + shared HTTP client |
| `frontend/src/api/clientV2.ts` | v2 API client |
| `frontend/src/api/store.ts` | Auth store (Zustand) |
| `frontend/src/api/storeV2.ts` | Assessment store (Zustand) |
| `frontend/src/views/Login.tsx` | Sign-in + password reset flow |
| `frontend/src/views/DashboardV2.tsx` | Assessment list + create |
| `frontend/src/views/AssessmentV2Detail.tsx` | Interview, scoring, benchmark, practices |
| `frontend/src/views/UserManagement.tsx` | Admin user list |

## Built by

NextBelt LLC · https://next-belt.com · nextbelt@next-belt.com
