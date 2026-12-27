# Tail Treasures

A full-stack Pet Care, Adoption, Veterinary, and E-commerce platform enhanced with two role-aware, human-in-the-loop agentic AI assistants: **Shopping Concierge** (for customers) and **Seller Copilot** (for approved sellers).

## Project Structure

```
tail-treasures-agentic-ai/
├── backend/            # Node.js / Express REST API (MongoDB Atlas, JWT auth)
│   ├── config/         # Database, Passport, Swagger, and JWT secret config
│   ├── controllers/    # Business logic (auth, products, pets, cart, orders, etc.)
│   ├── middleware/     # Auth, role guards, validation, uploads, Cloudinary
│   ├── models/         # Mongoose schemas
│   ├── routes/         # API endpoints
│   ├── tests/          # Jest + Supertest integration tests
│   └── Dockerfile      # Production Node 20 container
├── frontend/           # React application (Redux Toolkit, React-Bootstrap)
│   ├── src/api/        # Axios API clients
│   ├── src/components/ # Shared UI including embedded AiChatWidget
│   ├── src/pages/      # Storefront, adoption, vet, dashboards, orders
│   ├── src/redux/      # Redux Toolkit slices
│   ├── nginx.conf      # Production SPA nginx config
│   ├── vercel.json     # Vercel SPA rewrite rules
│   └── Dockerfile      # Multi-stage Node 20 → Nginx production build
├── ai-service/         # Python / FastAPI + LangGraph agentic AI microservice
│   ├── app/
│   │   ├── llm/        # Provider-neutral OpenAI-compatible LLM wrapper
│   │   ├── policies/   # Role routing, action schemas, validation, safety checks
│   │   ├── schemas/    # Pydantic contracts for auth, chat, products, orders, seller
│   │   ├── tools/      # Scoped backend tools (customer & seller products/cart/orders)
│   │   ├── *_interpreter.py  # Rule-first + constrained structured LLM fallback
│   │   ├── *_workflow.py     # Checkpointed LangGraph StateGraphs
│   │   ├── *_executor.py     # Conflict-checked execution of approved operations
│   │   ├── storage.py        # SQLite threads & operation ledger
│   │   └── main.py           # FastAPI endpoints, CORS, rate limit, prod demo gate
│   ├── tests/          # Pytest suite (unit, policy, executor, API, restart safety)
│   ├── README.md       # Detailed AI service architecture & API guide
│   └── Dockerfile      # Production Python 3.11 container
└── docker-compose.yml  # Full local stack (Mongo, Redis, Solr, backend, ai-service, frontend)
```

## Team Members & Roles

- **SOMAROUTHU NAGA SAI PRAVEEN**: Products page, Seller features, reverse feedback control, Agentic AI features (`ai-service` + embedded AI chat widget), and deployment
- **PEDDINENI BHASWANTH**: Database schemas, dashboard for all users, authentication files
- **AVULA LAKSHMI NARASIMHA REDDY**: Pets, adoption pages and admin side acceptance
- **SOMESWARKUMAR BALAM**: Veterinary pages, appointments, Doctor side acceptance
- **RAYAPU NISHANTH**: Login, Registration, Home, About pages and relevant CSS

## Core Platform Features

- **Authentication & Role-Based Access:** JWT auth (with optional Google OAuth), role guards for `customer`, `seller`, `veterinary`, `organization`, `co-admin`, and `admin`. Unapproved partner signups do not receive session tokens until approved by an admin.
- **E-commerce & Per-Item Order Splitting:** Product catalog with filters, search, pagination, reviews, sale pricing, cart management, and checkout. Multi-item carts automatically split into **one independent order per item** (each with a unique `ORD-...` ID, single seller ownership, live product pricing, atomic stock reservation with rollback, and fair flat shipping).
- **Pet Adoption & Veterinary Services:** Adoption listings with pagination and application workflow, plus vet appointment booking and approval dashboards.
- **Dashboards & Order Management:** Role-specific dashboards with paginated customer and seller order lists, plus stock restoration and accurate refund handling on cancellation.
- **Embedded AI Assistant Widget:** Role-aware floating chat panel (`AiChatWidget`) with streaming NDJSON responses, interactive choice buttons, and approval cards that auto-refresh Redux state on commit.

## Agentic AI Features

Both assistants run in `ai-service/` using **FastAPI + LangGraph** (`StateGraph` + `AsyncSqliteSaver`), a **rule-first interpreter with constrained OpenAI-compatible LLM fallback** (Groq, `openai/gpt-oss-20b`), and **human-in-the-loop approval**. Every write generates a server-side preview card and executes **only** when the user clicks **Approve** (`POST /v1/operations/{id}/approve`)—typing *"approve"* in chat never executes anything.

### 1. Shopping Concierge (`customer`)
- **What it does:**
  - Searches products and builds allergy- and budget-aware multi-item cart merge previews (e.g., *"add dog food, bowl, and toy under ₹3000 to my cart"*, *"chicken-free dog food under ₹2000"*).
  - Tracks multi-turn preferences (pet type, budget, allergens, life stage) while avoiding duplicate items already in the cart and flagging unknown ingredients unless explicitly accepted.
  - Provides read-only cart inspection and live order status help, including status filters (*"show my shipped orders"*) and exact `ORD-...` lookups with PII stripped.
  - Refuses unsupported actions (checkout/payment, cart removal/clearing, order cancellation, seller catalog edits).
- **Workflow & tools:** LangGraph nodes (`interpret`, `product_search`, `view_cart`, `view_orders`, `prepare_proposal`, `finish`) backed by `customer_products.py`, `customer_cart.py`, and `customer_orders.py`, plus `POST /api/cart/items` after approval.
- **Safety & fallbacks:** Category-safe retry when filler/typo search strings return zero results; strict Pydantic schema validation (`ShoppingLLMOutput`) with 1 repair retry; fail-closed clarifications on provider/schema failure; general-chat anti-hallucination filter blocking fake *"added to cart"* claims.

### 2. Seller Copilot (approved `seller`)
- **What it does:**
  - **Inventory & catalog reads:** Lists all own products (up to 100 displayed, never leaks other sellers' data), out-of-stock/low-stock/on-sale/invalid-sale-data filters, exact numeric stock bounds (`<`, `<=`, `>`, `>=`, `between`), extremum queries (`lowest stock`, `highest stock`, `cheapest`, `most expensive`), and single-product lookups (including all-token fallback for titles with mismatched category words).
  - **Read-only pricing advice:** Compares effective prices against other sellers' comparable products (median, range, and outlier flags).
  - **Previewed catalog writes (up to 25 products/batch):** Set or adjust stock, base price, or sale price (exact ₹ or %), put products on sale with a validated sale price (`enable_sale`, asks for price if omitted), and remove products from sale restoring the original base price (`disable_sale`).
  - **Multi-turn product creation:** Accumulates `name`, `description`, `category`, `pet_type`, `price`, and `stock` across messages (echoing *"Got so far / Still need"*) until ready for preview (text-only, no images).
  - **Order reads & guided status updates:** Lists received orders (PII stripped, competitor items excluded). Saying *"i want to update the order status"* displays clickable active-order buttons → valid next-status buttons (`Processing`, `Shipped`, `Delivered`, `Cancel order`) → approval preview card.
- **Workflow & tools:** LangGraph nodes (`interpret`, `read_inventory`, `read_orders`, `update_order`, `price_advice`, `prepare_write`, `finish`) backed by `seller_products.py` and `seller_orders.py`, plus allowlisted stock, field, product-create, and order-status writes after approval.
- **Safety & fallbacks:** Live conflict detection before every write (`applied` / `conflicted` / `failed` / `skipped` without blind retries); empty-selector LLM guard preventing accidental bulk edits; real DB lookup fallback for bare product names; newline-safe multi-turn pronoun resolution (stopped at completed/rejected ops); general-chat anti-hallucination filter blocking fake preview tables or *"Stock updated"* messages; per-user rate limiting (`CHAT_RATE_LIMIT_PER_MINUTE`, default `30`, HTTP `429`).

> **Note:** Vet Scheduler (for `veterinary` and `organization` accounts) is not yet implemented—those roles, along with `admin`, `co-admin`, and unapproved sellers, intentionally receive a polite unavailable message.

For full AI service contracts, security design, and API details, see [ai-service/README.md](ai-service/README.md).

## Technology Stack

- **Backend:** Node.js, Express.js, MongoDB Atlas (Mongoose), JWT & Passport.js (optional Google OAuth), Helmet (CSP), Express Rate Limit, Multer (optional Cloudinary), Swagger UI, Jest & Supertest
- **Frontend:** React 18, Redux Toolkit, React Router, React-Bootstrap, Axios, Leaflet, Recharts, Nginx (Docker) / Vercel
- **AI Service:** Python 3.10+ (Docker: 3.11-slim), FastAPI, LangGraph, `langgraph-checkpoint-sqlite`, Pydantic v2, `httpx`, OpenAI-compatible LLM provider (Groq), SQLite, Pytest

## Local Setup

### Prerequisites
- **Node.js** 20+ (16+ minimum) and **npm**
- **Python** 3.10+
- **MongoDB** (local instance or MongoDB Atlas URI)
- Optional: OpenAI-compatible API key (e.g., Groq) for live LLM responses (`LLM_PROVIDER=fake` works for tests)

### 1. Backend (`http://localhost:5000`)
```bash
cd backend
npm install
# Copy .env.example to .env and fill in MONGODB_URI, JWT_SECRET, SESSION_SECRET, etc.
npm start
```

### 2. AI Service (`http://127.0.0.1:8000`)
```bash
cd ai-service
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
# Copy .env.example to .env and set BACKEND_BASE_URL, ALLOWED_ORIGINS, LLM_* vars
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 3. Frontend (`http://localhost:3000`)
```bash
cd frontend
npm install
# Create .env with:
#   REACT_APP_API_URL=http://localhost:5000
#   REACT_APP_AI_SERVICE_URL=http://127.0.0.1:8000
npm start
```

### Alternative: Docker Compose
```bash
docker compose up --build
```
Starts `mongo`, `redis`, `solr`, `backend` (`:5000`), `ai-service` (`:8000`, with persistent `ai_data` volume), and `frontend` (`:3000` via Nginx).

## Environment Variables (Summary)

Never commit `.env` files. Key variables per service:

- **`backend/.env`:** `MONGODB_URI`, `JWT_SECRET` (required, no insecure fallback), `SESSION_SECRET`, `PARTNER_API_KEY`, `PORT`, `NODE_ENV`, `TRUST_PROXY`, `CLIENT_URL`, `PUBLIC_API_URL`, `REDIS_ENABLED`, `SOLR_ENABLED`, optional `CLOUDINARY_*` and `GOOGLE_CLIENT_*`
- **`ai-service/.env`:** `BACKEND_BASE_URL`, `ALLOWED_ORIGINS`, `SQLITE_PATH`, `ENVIRONMENT`, `BACKEND_TIMEOUT_SECONDS`, `CHAT_RATE_LIMIT_PER_MINUTE`, `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`
- **`frontend/.env`:** `REACT_APP_API_URL`, `REACT_APP_AI_SERVICE_URL` *(baked at build time)*

## Verification & Testing

- **AI Service tests:**
  ```bash
  cd ai-service && pytest
  ```
  Latest run: **275 passed, 0 failed** (covers auth bridge, role routing, policies, conflict detection, restart recovery, rate limiting, production demo gate, Shopping Concierge, Seller Copilot, customer & seller orders).
- **Backend tests:**
  ```bash
  cd backend && npm test
  ```
  Latest run: **10 / 10 suites, 27 / 27 tests passed** (includes per-item order splitting, live pricing, and atomic stock reservation).
- **Frontend build:**
  ```bash
  cd frontend && npm run build
  ```
  Latest run: **Compiled cleanly**.
- **Live scenario checks:** Verified against MongoDB Atlas + live Groq (`openai/gpt-oss-20b`), covering multi-item cart proposals, allergy filtering, 26-product seller catalog lookups, multi-turn product creation, on-sale/off-sale toggles, guided order status button updates, and `ORD-...` customer lookups.

## Deployment

The project is deployed with automatic deploys from `main`:
- **Frontend:** Vercel (`frontend/` root directory; `vercel.json` handles SPA rewrites)
- **Backend:** Render Web Service (`backend/` root directory, `NODE_ENV=production`, `TRUST_PROXY=true`)
- **AI Service:** Render Docker Web Service (`ai-service/` root directory, `ENVIRONMENT=production`, disables `/demo`)
- **Database:** MongoDB Atlas

> **Free-tier note:** On Render's free tier, `ai-service` uses ephemeral local storage—so chat threads and unapproved preview cards reset on restarts/redeploys, while all committed data (users, products, carts, orders, pets) persists permanently in MongoDB Atlas. Attach a persistent disk (setting `SQLITE_PATH` to the mount path) if you want durable chat threads across restarts.

## License

This project is developed as part of academic coursework.
