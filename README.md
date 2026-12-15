# Django Wallet-Based Per-Minute Session Billing

Backend API for a paid 1:1 consultation platform built with **Django**, **Django REST Framework**, **SimpleJWT**, and **SQLite/PostgreSQL**. Supports prepaid wallets, idempotent mock recharges, a strict consultation session state machine, and per-minute billing with automatic termination on insufficient balance.

---

## Tech Stack

- **Backend**: Python 3.12, Django 6.1, Django REST Framework, `djangorestframework-simplejwt`
- **Auth**: Email + password registration with signed email verification links, plus Google OAuth2 ID token login (`google-auth`)
- **Database**: SQLite (local dev) / PostgreSQL-ready via `DATABASE_URL` (`django-environ`)
- **Quality & Security**: `pytest` + `pytest-django`, `ruff`, `pre-commit`, `detect-secrets`

---

## Setup Instructions

1. **Clone the repository and activate the virtual environment**:
   ```powershell
   git clone https://github.com/shramarajnishkumar/wallet-billing-Assisment.git
   cd wallet-billing-Assisment
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. **Install dependencies**:
   ```powershell
   pip install -r requirements.txt
   ```

3. **Configure environment variables**:
   ```powershell
   Copy-Item .env.example .env
   ```
   Update `.env` with your values (never commit `.env`):
   - `SECRET_KEY` (required): Django secret key
   - `DEBUG` (default `False`): set `True` only for local dev
   - `ALLOWED_HOSTS` (default `localhost,127.0.0.1`)
   - `DATABASE_URL` (default `sqlite:///db.sqlite3`): PostgreSQL connection string in production
   - `WEBHOOK_SECRET` (required): HMAC-SHA256 secret for `/api/wallet/recharge/callback/`
   - `GOOGLE_CLIENT_ID` (optional): Google OAuth2 client ID
   - `DEFAULT_FROM_EMAIL`, `EMAIL_BACKEND` (optional): email sender & backend

4. **Apply database migrations**:
   ```powershell
   python manage.py migrate
   ```

5. **Install pre-commit hooks** (runs `ruff` lint/format, `detect-secrets`, and `.env` commit guard):
   ```powershell
   pre-commit install
   ```

6. **Run the development server**:
   ```powershell
   python manage.py runserver
   ```

---

## Running Tests & Code Quality Checks

```powershell
# Run the full automated test suite (49 tests; 1 PostgreSQL concurrency test skipped on SQLite)
pytest -v

# Run linting and formatting checks
ruff check .
ruff format --check .
```

All 6 required assignment scenarios are covered:
1. **Insufficient balance on start** (`< 5 × per_minute_cost` blocked with HTTP 400)
2. **Happy path** (recharge → create → assign → accept → start → 2-minute billing → end)
3. **Balance runs out mid-session** (auto-completes with `ended_by="system"`, `end_reason="Insufficient Balance"`, non-negative wallet)
4. **Invalid state transitions** (rejected with HTTP 400)
5. **Duplicate recharge callbacks** (wallet credited only once)
6. **Duplicate billing triggers** (same billable minute charged only once)

---

## State Diagram (`ConsultationSession`)

```mermaid
stateDiagram-v2
    [*] --> unassigned: User creates session
    unassigned --> assigned: User assigns provider
    assigned --> accepted_by_provider: Provider accepts
    accepted_by_provider --> in_progress: User starts (balance >= 5x cost)
    in_progress --> completed: User / Provider / System (Insufficient Balance) ends

    unassigned --> cancelled: Participant cancels
    assigned --> cancelled: Participant cancels
    accepted_by_provider --> cancelled: Participant cancels
    completed --> [*]
    cancelled --> [*]
```

---

## Entity-Relationship Diagram

```mermaid
erDiagram
    USER ||--|| WALLET : owns
    WALLET ||--o{ WALLET_TRANSACTION : records
    USER ||--o{ RECHARGE_TRANSACTION : initiates
    USER ||--o{ CONSULTATION_SESSION : books
    USER ||--o{ CONSULTATION_SESSION : provides
    CONSULTATION_SESSION ||--o{ BILLING_RECORD : generates

    USER {
        int id PK
        string email UK
        string role "USER | PROVIDER"
        bool is_email_verified
        string auth_provider "email | google"
    }
    WALLET {
        int id PK
        int user_id FK
        decimal balance "CHECK >= 0"
    }
    WALLET_TRANSACTION {
        int id PK
        int wallet_id FK
        string tx_type "credit | debit"
        decimal amount "CHECK > 0"
        decimal balance_after "CHECK >= 0"
        string reference
    }
    RECHARGE_TRANSACTION {
        int id PK
        int user_id FK
        decimal amount "CHECK > 0"
        string reference UK
        string status "pending | success | failed"
    }
    CONSULTATION_SESSION {
        int id PK
        int user_id FK
        int provider_id FK
        string status
        decimal per_minute_cost "CHECK > 0"
        datetime started_at
        datetime ended_at
        int billed_minutes
        decimal total_billed
        string ended_by
        string end_reason
    }
    BILLING_RECORD {
        int id PK
        int session_id FK
        int minute_number "UNIQUE(session, minute_number)"
        decimal amount
    }
```

---

## Key Implementation Decisions

- **Billing Rule (Ceiling & Prepaid Pay-As-You-Go)**: Elapsed session time is converted to billable minutes using ceiling rounding `(elapsed_seconds + 59) // 60` (any partial minute > 0s counts as 1 full minute; `0s` bills `0`). Users prepay into their wallet, must hold `>= 5 × per_minute_cost` to start a session, and are billed per minute as time elapses (rather than reserving the full session upfront).
- **Why `select_for_update()` & Lock Ordering**: All wallet mutations, recharge callbacks, and billing steps run inside `@transaction.atomic` with `select_for_update()` to prevent lost updates and concurrent double-spending/double-crediting. Endpoints that touch both models always lock `ConsultationSession` before `Wallet` to prevent deadlocks.
- **Exact Money Arithmetic & DB Constraints**: All monetary fields use `DecimalField` (never `float`). Database `CheckConstraint`s enforce `wallet.balance >= 0.00`, `wallet_tx.amount > 0.00`, `wallet_tx.balance_after >= 0.00`, `recharge.amount > 0.00`, and `session.per_minute_cost > 0.00`.
- **Idempotency Guarantees**:
  - **Recharges**: `RechargeTransaction.reference` is `unique=True`; `process_recharge_callback()` locks the row and atomically claims `PENDING -> status` so repeated `success` webhooks return `200` without double-crediting.
  - **Per-Minute Billing**: `BillingRecord` enforces `UniqueConstraint(fields=["session", "minute_number"])` alongside `session.billed_minutes` tracking so triggering `/bill/` multiple times for the same minute never double-charges.
- **Single Active Session Rule**: Enforced both in `start_session()` and at the database level via a partial `UniqueConstraint` on `ConsultationSession(user)` where `status="in_progress"`.
- **Known Limitations**:
  - **Synchronous Billing Trigger**: Billing is triggered synchronously via `POST /api/sessions/<id>/bill/` (and on `/end/`) rather than by a background Celery/Beat scheduler.
  - **SQLite vs. PostgreSQL Concurrency**: SQLite uses database-level locking rather than true row-level `SELECT ... FOR UPDATE`; PostgreSQL is required for full concurrent row-lock behavior (`test_concurrent_start_session_allows_only_one_in_progress` is skipped on SQLite).
  - **Rate Limiting**: DRF throttling is not yet configured on login/recharge endpoints.

---

## API Endpoints

| Method | Endpoint | Auth / Role | Description |
| --- | --- | --- | --- |
| `POST` | `/api/auth/register/` | Public | Register with email & password; sends verification link |
| `GET` | `/api/auth/verify-email/<uidb64>/<token>/` | Public | Verify email address |
| `POST` | `/api/auth/resend-verification/` | Public | Re-send verification link |
| `POST` | `/api/auth/login/` | Public | Obtain JWT tokens (requires verified email) |
| `POST` | `/api/auth/google/` | Public | Login/register via Google `id_token` |
| `POST` | `/api/auth/token/refresh/` | Public | Refresh JWT access token |
| `GET` | `/api/auth/me/` | Authenticated | View current user profile & role |
| `GET` | `/api/wallet/` | Authenticated | View wallet balance |
| `POST` | `/api/wallet/recharge/` | `USER` | Initiate pending mock recharge |
| `POST` | `/api/wallet/recharge/callback/` | Public (Webhook) | Idempotent mock recharge callback |
| `GET` | `/api/wallet/recharges/` | Authenticated | List recharge history |
| `GET/POST` | `/api/sessions/` | Authenticated / `USER` | List sessions or create a new session |
| `GET` | `/api/sessions/<id>/` | Participant | Retrieve session details |
| `POST` | `/api/sessions/<id>/assign/` | `USER` (Owner) | Assign a `PROVIDER` to the session |
| `POST` | `/api/sessions/<id>/accept/` | `PROVIDER` (Assigned) | Accept an assigned session |
| `POST` | `/api/sessions/<id>/start/` | `USER` (Owner) | Start session (requires `>= 5 × per_minute_cost`) |
| `POST` | `/api/sessions/<id>/bill/` | Participant | Bill elapsed unbilled minutes; auto-ends if balance insufficient |
| `POST` | `/api/sessions/<id>/end/` | Participant | End an `in_progress` session |
| `POST` | `/api/sessions/<id>/cancel/` | Participant | Cancel a session before it starts |

---

## AI Tool Disclosure

AI coding assistance (Google Antigravity) was used to scaffold the Django project structure, draft service/view/test boilerplate, and configure `pre-commit` / `ruff` / `detect-secrets` tooling. All business logic, state transitions, database constraints, and test scenarios were reviewed and verified against the assignment requirements.
