# Agent permissions policy v1

This is the reviewable security contract for the independent agentic layer. The LLM is never the authorization boundary. Every rule is enforced by deterministic service code; backend authorization is only defense-in-depth.

## Authority order

1. Fresh bearer token resolves the current user through `GET /api/auth/current`.
2. Role router selects tools available to that role.
3. Policy validation rejects forbidden, oversized, malformed, or cross-user actions.
4. A structured preview is stored server-side.
5. Only explicit approval can execute the stored operation.
6. Before commit, the executor re-checks identity, approval state, ownership, expiry, and current backend state.

Reason: a prompt, product description, or replayed browser request must never be enough to cause a write.

## Seller Copilot

| Capability | Status | Reason |
|---|---|---|
| List/search own products | Allowed read | Needed for inventory questions; always scoped to the authenticated seller id |
| Read own product details | Allowed read | Needed for accurate previews |
| Read comparable public catalog products | Allowed read | Needed for price comparisons; public data only |
| Set or adjust stock | Requires approval | Changes sellable inventory |
| Set or adjust base price | Requires approval | Changes customer-facing pricing |
| Set or adjust sale price | Requires approval and explicit user intent | Sale/base-price ambiguity can otherwise change the wrong field |
| Create a product without images | Requires approval | Creates public catalog data |
| Seller Copilot access while seller approval is pending | Never allowed in v1 | Registration can issue a token before approval, so approval state must be re-checked rather than assumed |
| Update products owned by another seller | Never allowed | Cross-seller write risk |
| Update fields outside the approved allowlist | Never allowed | Prevents arbitrary schema/request-body abuse |
| Batch larger than 25 products | Never allowed | Limits blast radius and keeps review readable |

## Shopping Concierge

| Capability | Status | Reason |
|---|---|---|
| Search/filter public products | Allowed read | Needed for shopping recommendations |
| Read product details/reviews | Allowed read | Needed for allergy and suitability reasoning; text remains untrusted |
| Read own cart | Allowed read | Needed to merge rather than overwrite items |
| Read own orders | Allowed read | Needed for order-status questions |
| Add/merge approved cart items | Requires approval | Changes the user's checkout state |
| Replace or clear the cart | Never allowed in v1 | Too destructive for a conversational action |
| Place orders or pay | Never allowed in v1 | Financial irreversibility and address/payment risk |
| Modify another user's cart/orders | Never allowed | Cross-user data risk |
| Treat unknown ingredients as allergy-safe | Never allowed | Missing data is uncertainty, not safety |

## Vet Scheduler stretch feature

| Capability | Status | Reason |
|---|---|---|
| List approved vets and available slots | Allowed read | Needed for scheduling choices |
| Book a non-emergency appointment | Requires approval | Consumes a scarce time slot |
| Book emergency symptoms as ordinary appointments | Never allowed | Emergencies need urgent-care guidance, not scheduling delay |
| Diagnose or provide medical treatment advice | Never allowed | Outside safe product scope |

## Universal never-allowed actions

| Action | Reason |
|---|---|
| Product deletion | Not needed for the demo and difficult to reverse |
| Product visibility/published-state edits | The backend has no real visibility field |
| Order cancellation/modification/payment | High-impact customer/account action outside v1 |
| Admin, co-admin, organization, or veterinary write tools | v1 supports seller/customer agents only |
| Direct MongoDB writes by runtime agent tools | Backend API must remain the write boundary |
| Approval execution from client-supplied payloads | Clients could tamper with prices, ids, or quantities |
| Reusing another user's thread or operation id | Prevents conversation/approval hijacking |
| Storing bearer tokens in SQLite, logs, traces, or checkpoints | Credentials must remain request-scoped |

## Stale preview and failure rules

| Rule | Reason |
|---|---|
| Approval expires after 24 hours by default | Old prices/stock/slots may no longer be valid |
| Executor re-reads current state before writing | Detects changes made after preview creation |
| Changed before-values become conflicts, not silent overwrites | Prevents accidental overwriting of another change |
| Duplicate approval performs no duplicate write | Backend has no idempotency keys |
| Per-item failures are recorded and reported honestly | Bulk operations can partially fail |
| Commits are serialized per user | Prevents two operations from interfering with the same cart/catalog state |

## Unsupported roles

Admin, co-admin, veterinary, and organization users receive a clear unsupported-role response in v1.

Reason: silently exposing seller or customer tools would violate least privilege; building separate role-specific agents before the core slice is stable would increase risk.
