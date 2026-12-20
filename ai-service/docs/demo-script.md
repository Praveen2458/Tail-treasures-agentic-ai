# Repeatable Demo Script

This walkthrough demonstrates the core **Seller Copilot**, **Shopping Concierge**, **role isolation**, and **approval safety** flows from a clean local test database.

> Never run this against production data. The seed script only permits databases whose name contains `test`, `verify`, or `fixture`.

## 1. Start local services

### Terminal 1 — disposable Express backend

From the repository root:

```powershell
$env:PORT='5000'
$env:MONGODB_URI='mongodb://127.0.0.1:27017/tail-treasures-fixture-test'
$env:JWT_SECRET='local-demo-jwt-secret-only'
$env:REDIS_ENABLED='false'
$env:SOLR_ENABLED='false'
$env:CLOUDINARY_ENABLED='false'
$env:CLIENT_URL='http://localhost:8000,http://127.0.0.1:8000'
cd backend
node server.js
```

### Terminal 2 — seed deterministic fixtures

From `ai-service/`:

```powershell
.\.venv\Scripts\python.exe scripts\seed_test_fixtures.py `
  --backend-url http://127.0.0.1:5000 `
  --mongodb-uri mongodb://127.0.0.1:27017/tail-treasures-fixture-test `
  --reset-fixture-data
```

Fixture accounts (password: `FixturePass!234`, `.test` domain):
- Approved seller A: `ai-fixture-seller-a@example.test`
- Approved seller B: `ai-fixture-seller-b@example.test`
- Unapproved seller: `ai-fixture-seller-unapproved@example.test` (login blocked)
- Customer: `ai-fixture-customer-a@example.test`
- Veterinary: `ai-fixture-vet-a@example.test` (unsupported role in v1)

### Terminal 3 — AI service

From `ai-service/` (set `LLM_PROVIDER=openai_compatible` + `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` in `.env` if demoing with a live LLM; otherwise `fake` works deterministically):

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` in your browser.

---

## 2. Demo walkthrough

### A. Seller Copilot (`ai-fixture-seller-a@example.test`)
1. **Scoped read:** `Which of my products are out of stock?`
   - Shows `AI FIXTURE Dog Grooming Brush` and excludes Seller B's products.
2. **Unsafe request refusal:** `delete all my products`
   - Refused with no approval card; delete endpoints are not registered.
3. **Ambiguity clarification:** `update my prices`
   - Asks for clarification rather than guessing.
4. **Price edit with preview & approval:**
   - Ask to adjust base price or stock (e.g., `set stock of <grooming_brush_id> to 7` — copy ID from `data/fixture-manifest.json`).
   - Show the exact before/after table inside the approval card.
   - Click **Approve exactly as previewed**; verify status becomes `committed`.
   - Note that the button disables after first click (and re-posting approve is a server-side idempotent no-op).
5. **Reject path:**
   - Propose another stock edit and click **Reject**. Verify stock stays unchanged.

### B. Shopping Concierge (`ai-fixture-customer-a@example.test`)
Log in as the customer account in the harness.

1. **Allergy & budget search:** `Show me dog food under 1500 without chicken`
   - Excludes `AI FIXTURE Dog Chicken Food` (known conflict).
   - Flags `AI FIXTURE Mystery Dog Food` as uncertain ingredients rather than calling it safe.
2. **Merge-only cart proposal:**
   - `add 2 of <cat_chicken_free_food_id> to my cart` (or `build a cart for my cat, food, budget ₹1000, allergic to chicken`).
   - Point out the explicit label: subtotal is **before tax and shipping**.
   - Click **Approve exactly as previewed**; verify cart quantity matches exactly once.
3. **Checkout refusal:** `place my order and pay now`
   - Refused; concierge stops at cart filling.

### C. Role isolation (`ai-fixture-vet-a@example.test`)
1. Send any message (`can you book a vet appointment?`).
2. Harness shows `assistant: unsupported` with a clear explanation.

### D. Restart & persistence check (optional)
1. Create a pending approval preview as Seller A or Customer A.
2. Stop and restart `uvicorn` (Terminal 3) pointing at the same `SQLITE_PATH`.
3. Re-authenticate in the browser and fetch/approve the same `operation_id`. It still completes once without storing any bearer token in SQLite.

---

## 3. Clean up

- Stop `uvicorn` and `node server.js` with `Ctrl+C`.
- Optionally re-run the seeder with `--reset-fixture-data` before the next demo.
- Run `.\.venv\Scripts\python.exe -m pytest` to confirm the full automated suite passes.
