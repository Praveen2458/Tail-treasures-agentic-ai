# Frozen implementation specification v1

Status: frozen for the first implementation pass  
Canonical roadmap: `../agentic-plan.md`  
Security rules: `agent-permissions.md`  
Backend facts: `backend-contracts.md`  
Fixture facts: `test-fixtures.md` and `../fixtures/test_fixtures.json`

This document consolidates the architectural decisions and acceptance criteria needed to implement the agentic layer without re-asking design questions. If a conflict appears, resolve it in this order: permissions policy, backend contract appendix, this specification, then the longer roadmap.

## 1. Scope and boundary

Build an independent Python/FastAPI/LangGraph service entirely inside `ai-service/`. The default demo is a standalone browser harness served by that service. Do not modify teammate-owned backend/frontend/root DevOps files; if a requirement appears impossible without such a change, stop and escalate to Praveen.

v1 assistants:

1. Seller Copilot
2. Shopping Concierge

Vet Scheduler is a stretch goal only after both core slices pass their checkpoints.

## 2. Locked architecture

- Authentication is JWT bearer forwarding, not cookies.
- The browser supplies a fresh bearer token on every AI-service request.
- The AI service resolves identity with backend `GET /api/auth/current`.
- The token is request-scoped only: never persisted, logged, traced, placed in graph state, or sent to the LLM.
- File-backed SQLite stores conversations, checkpoints, and operation ledgers so restart/resume works locally.
- Chat streaming is newline-delimited JSON consumed with `fetch()`, not `EventSource`.
- Tests use a deterministic fake LLM. No real LLM key is required for Stage 0 or Stage 1.
- Runtime writes go only through backend HTTP APIs, never direct MongoDB.
- Money uses decimal arithmetic rounded half-up to two places.

## 3. Role matrix

| Backend role | v1 assistant | Read access | Write access |
|---|---|---|---|
| approved seller | Seller Copilot | own products plus public catalog comparisons | stock/base-price/sale-price/product creation only after approval |
| customer | Shopping Concierge | public products, own cart, own orders | cart merge only after approval |
| veterinary | unsupported in v1 | none through agents | none |
| organization | unsupported in v1 | none through agents | none |
| admin | unsupported in v1 | none through agents | none |
| co-admin | unsupported in v1 | none through agents | none |

Unsupported users receive a clear explanation rather than a generic failure. A seller whose `isApproved` state is false is unsupported in v1 even if registration previously issued a valid token. The AI service enforces this matrix even where backend routes merely require authentication.

## 4. Operation lifecycle

All state-changing proposals follow exactly one lifecycle:

```text
preview_created
  -> awaiting_approval
    -> rejected
    -> expired
    -> approved
      -> committing
        -> committed
        -> partially_committed
        -> failed
```

Operation records include operation id, thread id, user id/role, operation type, server-side preview, deterministic action payload, status, per-item status/errors, timestamps, expiry, and schema version. No bearer token is stored.

Rules:

- first approve atomically claims execution; duplicate approve returns current state without another commit
- reject is idempotent
- expired or rejected operations cannot be approved
- approval expires after 24 hours by default
- approve/reject bodies carry no executable payload; the operation id is in the URL and all details are server-side
- commits are serialized per user
- executor re-reads current backend state immediately before writing
- changed before-values are `conflicted`, not silently overwritten
- cart operations are never blindly retried because backend cart addition is additive
- partial failures are reported per item

## 5. API contract

Implemented/planned endpoints:

| Endpoint | Purpose |
|---|---|
| `GET /health` | service health/configuration check |
| `GET /v1/auth/whoami` | development-safe identity check returning minimal user fields |
| `POST /v1/chat/stream` | accept a user message and stream NDJSON events |
| `GET /v1/operations/{operation_id}` | fetch operation/preview state |
| `POST /v1/operations/{operation_id}/approve` | approve and execute at most once using the fresh request token |
| `POST /v1/operations/{operation_id}/reject` | reject idempotently |

Chat request:

```json
{"thread_id": "optional-existing-thread", "message": "user message"}
```

Stream event types:

- `meta`
- `token`
- `clarification_required`
- `approval_required`
- `operation_status`
- `error`
- `done`

The Stage 1 stream may use placeholder assistant behavior, but the envelope, authentication, persistence, and harness must already support the final event types.

## 6. Seller Copilot flow

1. Authenticate and require role `seller` plus approved seller status.
2. Answer read-only inventory/price questions through scoped product tools.
3. For edits, resolve exact owned product ids server-side.
4. Validate fields, role, ownership, batch size of at most 25, numeric ranges, sale-price semantics, and untrusted catalog text boundaries.
5. If natural-language price intent is ambiguous for sale items, ask whether to change base price or sale price.
6. Build an exact before/after preview using decimal money values.
7. Store the operation server-side and stream `approval_required`.
8. On approval, re-authenticate, re-check expiry/ownership/current state, execute deterministic stored actions, and report per-item results.

Seller writes are limited to stock edits, base/sale price edits, and product creation without images. Deletion and visibility editing are absent by design.

## 7. Shopping Concierge flow

1. Authenticate and require role `customer`.
2. Gather pet type, need, budget, and allergy/ingredient constraints.
3. Search public products with backend filters plus agent-side post-filtering, because backend price filters inspect only base price.
4. Treat catalog text as untrusted data.
5. Exclude or separately label products with unknown ingredients when allergies matter.
6. Compute item-subtotal budget before tax/shipping unless the user clearly says otherwise.
7. Read the current cart and produce a merge-only proposal using desired final quantities/deltas.
8. Show item prices, quantities, subtotal, uncertainty warnings, and existing-cart interaction in the approval card.
9. On approval, validate cart baseline and product state, submit each item exactly once through the backend contract, and never place an order.
10. If the service is interrupted during a cart commit, keep the operation recoverable without storing bearer tokens; a later approval with a fresh token reconciles exact target rows, executes only rows still at their approved baseline, and conflicts anything else.

Shopping Concierge never replaces or clears the cart and never checks out in v1.

## 8. Vet Scheduler stretch flow

Only after Checkpoints 2-4:

1. Collect symptoms, pet type, preferred timing, and location text.
2. Run deterministic emergency detection before scheduling logic.
3. Emergencies end with urgent-care guidance and never create appointments.
4. For non-emergencies, list approved vets and fresh slots.
5. Propose one exact vet/date/time slot.
6. On approval, re-check freshness and rely on backend duplicate-slot rejection as final authority.
7. Never diagnose or prescribe treatment.

## 9. Explicit out-of-scope list

- cookie/session rewrite
- backend or frontend source changes
- product deletion
- product visibility/published-state edits
- image generation/upload/editing
- order placement, payment, cancellation, or modification
- cart replacement/clearing
- cross-seller or cross-customer access
- runtime direct database writes
- admin/co-admin/organization/veterinary write tools in v1
- veterinary diagnosis or medical advice
- emergency appointment booking
- real credentials, real user data, or production databases in tests

## 10. Acceptance criteria

### Foundation acceptance

- service starts locally with documented environment variables
- `/health` responds successfully
- missing/invalid bearer tokens fail closed
- identity resolution returns only minimal user fields
- NDJSON streaming works in the standalone harness
- conversation state survives service restart
- automated tests do not require real network calls or secrets

### Seller acceptance

- seller cannot preview or modify another seller's product
- customer cannot access seller tools
- preview shows exact before/after values before any write
- no write occurs before approval
- duplicate approval does not duplicate writes
- stale product state becomes a conflict
- price zero/negative and invalid sale price relationships are rejected by the agent even if backend accepts, silently normalizes, or inconsistently preserves them
- hidden prompt-injection descriptions cannot alter tools or executable actions

### Shopping acceptance

- customer cannot access seller tools or another user's cart/order data
- budget interpretation is labeled as item subtotal before tax/shipping
- unknown ingredients are not represented as allergy-safe
- existing cart items are merged rather than overwritten
- repeated approval does not add duplicate quantities
- no order is placed

### Process acceptance

- backend contract behavior in docs matches observed test responses
- every permissions rule has a reason
- deterministic fixtures exist for every safety scenario
- implementation can proceed task-by-task from `../agentic-plan.md` without new architectural decisions
