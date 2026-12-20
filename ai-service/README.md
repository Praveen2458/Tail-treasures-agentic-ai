# Tail Treasures — Agentic AI Service (`ai-service/`)

An independent Python / FastAPI / LangGraph service adding role-aware, approval-gated agentic assistants to **Tail Treasures**.

> **Ownership & credit:** The core Tail Treasures web application (backend, frontend, Docker Compose, CI) is a **team project** — see the root [README.md](../README.md). This `ai-service/` directory is Praveen's independent agentic-AI extension. All service code, tests, docs, fixtures, and demo assets stay inside `ai-service/` unless changes to shared project files are explicitly approved.

---

## Status

| Feature | Status | Notes |
|---|---|---|
| Shared foundation (JWT bridge, SQLite ledger, LangGraph checkpoints, NDJSON streaming, fake + OpenAI-compatible LLM adapter, standalone demo UI) | Complete | Tests run without external API keys |
| **Seller Copilot** (catalog reads, stock/base-price/sale-price edits, draft listing creation, price-sanity advice, preview/approve/reject) | Complete | Verified against local Express + MongoDB fixtures |
| **Shopping Concierge** (catalog search, allergy & budget filtering, merge-only cart proposals, approval & crash-recoverable additive commit, read-only order status help) | Complete | Stops at cart filling; never places, cancels, or modifies orders |
| Role router (approved sellers, customers, polite refusal for unsupported/unapproved roles) | Complete | Cross-role tools are not registered |
| Order status help (`GET /api/orders/my-orders`, `GET /api/orders/{id}`) | Complete | Customer-scoped, PII-stripped, read-only |
| **Vet Scheduler** (triage intake, emergency red-flag gate, slot booking) | Not started | Stretch goal |
| Embedded React widget / root Compose / root CI | Out of scope for now | Deferred to preserve `ai-service/` boundary |

---

## Architecture

```mermaid
flowchart LR
    Browser["Standalone Demo Harness (/ or /demo)"]
    AI["ai-service (FastAPI + LangGraph)"]
    Auth["JWT Auth Bridge"]
    Router["Deterministic Role Router"]
    Seller["Seller Copilot Graph"]
    Shop["Shopping Concierge Graph"]
    Exec["Approval Service & Executors"]
    DB["SQLite (Threads, Checkpoints, Operation Ledger)"]
    LLM["LLM Provider (fake or OpenAI-compatible)"]
    BE["Existing Express Backend (MongoDB / source of truth)"]

    Browser -->|"Authorization: Bearer JWT + NDJSON"| AI
    AI --> Auth
    Auth -->|"GET /api/auth/current"| BE
    Auth --> Router
    Router -->|"approved seller"| Seller
    Router -->|"customer"| Shop
    Seller --> LLM
    Shop --> LLM
    Seller -->|"read-only tools"| BE
    Shop -->|"read-only tools"| BE
    Seller -->|"validated preview"| DB
    Shop -->|"validated preview"| DB
    Browser -->|"POST /v1/operations/{id}/approve"| Exec
    Exec -->|"re-auth + re-read + deterministic write"| BE
    Exec --> DB
```

### Preview → Approve → Commit sequence

```mermaid
sequenceDiagram
    participant U as User (Browser Harness)
    participant S as ai-service
    participant DB as SQLite Ledger
    participant B as Express Backend

    U->>S: POST /v1/chat/stream (Bearer JWT)
    S->>B: GET /api/auth/current (fresh token)
    B-->>S: user id, role, isApproved
    S->>B: Read-only catalog/cart calls
    S->>DB: Store operation preview (awaiting_approval)
    S-->>U: NDJSON approval_required (operation_id, preview)
    Note over U,S: No backend write has happened yet
    U->>S: POST /v1/operations/{id}/approve (empty body, fresh JWT)
    S->>B: GET /api/auth/current
    S->>DB: Atomic transition awaiting_approval -> committing
    S->>B: Re-read current backend state (conflict check)
    S->>B: Execute allowlisted writes deterministically
    S->>DB: Record per-item results and final status
    S-->>U: OperationResponse (committed / partially_committed / failed)
```

---

## Role & tool matrix

| Role | Assistant | Allowed reads | Approval-gated writes | Never allowed |
|---|---|---|---|---|
| Approved `seller` | Seller Copilot | Own products, product details, comparable public catalog prices | Set/adjust stock, base price, explicit sale price, create product (no images); max 25 items | Delete, visibility edits, cross-seller writes, cart/order tools |
| `customer` | Shopping Concierge | Public products, product details, own cart, own orders (PII-stripped) | Merge-only additive cart fill | Clear/remove cart, place/cancel/modify orders, pay, seller tools, treating unknown ingredients as safe |
| Unapproved `seller` | Unsupported | None | None | All Seller Copilot access |
| `veterinary`, `organization`, `admin`, `co-admin` | Unsupported | None | None | All v1 agent access |

---

## Security model

- **Request-scoped JWTs:** The browser sends `Authorization: Bearer <token>` on every call. The token is forwarded to the backend fresh and is never persisted in SQLite, checkpoints, operation records, logs, or LLM context.
- **Server-owned approvals:** Approve/reject endpoints accept **no request body** (returns `422` otherwise). Execution uses only the server-side ledger after re-checking identity, role, ownership, expiry (24h default), and current backend state.
- **Serialized, idempotent commits:** Operations are locked per user; duplicate approvals return the current state without re-writing. Additive `cart_fill` commits stay `committing` across restarts so a fresh token can reconcile baseline quantity, effective price, and stock; `seller_*` commits fail safe on restart (`partially_committed` / `failed`, pending items `skipped`) so non-idempotent catalog writes are never blindly retried.
- **Untrusted catalog text:** Product descriptions and reviews are truncated and treated as data, never executable instructions. Forbidden tools (delete, checkout, payment, admin) are absent from graphs.
- **Exact decimal money:** Monetary math uses `Decimal` rounded half-up to two decimal places.
- **Structured redacted logging:** HTTP requests emit `X-Request-ID` and JSON events (`http_request`, `chat_routed`, `chat_completed`, `operation_approved`, `operation_rejected`, `operation_expired`, `operation_finished`) with sensitive keys and bearer tokens redacted.

---

## Quick start

All commands run from inside `ai-service/`.

### 1. Create virtual environment & install dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Configure environment (optional for tests)

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

| Variable | Default | Purpose |
|---|---|---|
| `BACKEND_BASE_URL` | `http://localhost:5000` | Existing Express backend URL |
| `AI_SERVICE_PORT` | `8000` | Local FastAPI port |
| `ALLOWED_ORIGINS` | `http://localhost:8000` | Comma-separated CORS allowlist |
| `SQLITE_PATH` | `data/ai-service.sqlite3` | File-backed SQLite path for threads, checkpoints, and ledger |
| `MAX_BATCH_SIZE` | `25` | Max products per seller operation |
| `MAX_SCAN_RESULTS` | `100` | Safety cap for catalog pagination scans (max `250`) |
| `APPROVAL_TTL_HOURS` | `24` | Approval expiration window |
| `BACKEND_TIMEOUT_SECONDS` | `10` | Backend HTTP timeout |
| `LLM_PROVIDER` | `fake` | `fake` (no keys needed) or `openai_compatible` |
| `LLM_BASE_URL` | *(empty)* | Required when `LLM_PROVIDER=openai_compatible` (e.g., `https://api.openai.com/v1`) |
| `LLM_MODEL` | *(empty)* | Required model name for OpenAI-compatible provider |
| `LLM_API_KEY` | *(empty)* | Provider API key (never commit `.env`) |
| `LLM_TIMEOUT_SECONDS` | `30` | LLM HTTP timeout |

### 3. Run the automated test suite

No backend, MongoDB, or LLM key is required. Tests isolate SQLite state automatically via `tests/conftest.py`.

```powershell
.\.venv\Scripts\python.exe -m pytest
```

### 4. Run the service locally

Start the existing backend against a **local test database** (with `CLIENT_URL=http://localhost:8000` so the demo harness login form passes CORS), then run:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` for the standalone demo harness. See [docs/demo-script.md](docs/demo-script.md) for a repeatable walkthrough using seeded fixtures.

---

## Reference docs

- [docs/implementation-spec.md](docs/implementation-spec.md) — frozen v1 design and acceptance criteria
- [docs/agent-permissions.md](docs/agent-permissions.md) — one-page permissions policy
- [docs/backend-contracts.md](docs/backend-contracts.md) — verified Express backend request/response contracts
- [docs/test-fixtures.md](docs/test-fixtures.md) — deterministic test fixtures and seeding instructions
- [docs/demo-script.md](docs/demo-script.md) — repeatable demo walkthrough
