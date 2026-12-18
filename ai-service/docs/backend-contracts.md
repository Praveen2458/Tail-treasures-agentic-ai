# Backend write-contract appendix

Status: verified against a disposable local copy of the current Express backend on 2026-12-15, using MongoDB database `tail-treasures-contract-verify-20261215`. No production data or real credentials were used.

Repeat probe:

```bash
python scripts/probe_backend_contracts.py \
  --backend-url http://localhost:5000 \
  --mongodb-uri mongodb://localhost:27017/<test-verify-or-fixture-database-name>
```

The probe refuses database names that do not contain `test`, `verify`, or `fixture`.

## 1. Product create/update transport

Observed result: product creation and update accept both JSON and multipart form data when no images are attached.

| Operation | Observed status | Consequence for ai-service |
|---|---:|---|
| `POST /api/products` with JSON, no images | 201 | JSON is acceptable for v1 product creation without images |
| `POST /api/products` as multipart, no images | 201 | multipart also works and remains necessary when images are present |
| `PUT /api/products/{id}` with JSON | 200 | JSON is acceptable for v1 field-only updates |
| `PUT /api/products/{id}` as multipart, no images | 200 | multipart also works |
| seller updating another seller's product | 403 `Not authorized to update this product` | backend ownership enforcement exists, but ai-service still checks ownership before preview |

## 2. Product required fields and validation

Express validation requires:

- `name`: required, 2-100 characters
- `description`: required, minimum 10 characters
- `price`: required, numeric, minimum 0
- `stock`: required, integer, minimum 0
- `category`: required, but the Express validator does not itself enforce the enum

The Mongoose model additionally requires and enforces:

- `petType`: required; enum `dog`, `cat`, `bird`, `rabbit`, `all`, `other`
- `category`: enum `food`, `toys`, `accessories`, `grooming`, `health`, `training`, `other`
- `price >= 0`, `stock >= 0`, `salePrice >= 0` when present

Important observed inconsistencies:

- price `0` is accepted with status 201 even though the validation message says “positive number”; ai-service must require price greater than zero itself
- omitting `petType` returns status 400, message `Error creating product`, and error text `Product validation failed: petType: Path \`petType\` is required.`
- an invalid category passes Express validation but fails in Mongoose with status 400, message `Error creating product`, and an `error` string such as ``Product validation failed: category: `electronics` is not a valid enum value for path `category`.``
- creation with `onSale: true` and `salePrice` greater than base price does **not** fail: the Mongoose save hook silently rewrites the sale price to 90% of base price. Probe input `price: 100, salePrice: 150` returned status 201 with stored `salePrice: 90`
- update with the same inverted sale values returned status 200 and preserved `salePrice: 150`, because `findByIdAndUpdate` bypasses the save hook
- creation with `onSale: true` and no `salePrice` returned status 201 with `salePrice: null`

The backend therefore has no reliable `salePrice < price` invariant. AI-service policy must validate sale-price semantics itself and must treat pre-existing inverted/missing sale states as data-quality warnings rather than silently correcting them.

Express-validator error shape:

```json
{
  "success": false,
  "message": "Validation failed",
  "errors": [
    {"field": "price", "message": "Price is required"}
  ]
}
```

Mongoose/controller error shape differs:

```json
{
  "success": false,
  "message": "Error creating product",
  "error": "Product validation failed: ..."
}
```

The AI service must handle both shapes without surfacing raw error text as trusted instructions.

## 3. Product stock route

`PATCH /api/products/{id}/stock` accepts JSON.

| Request | Observed result |
|---|---|
| `{"stock": 5}` | sets exact stock to 5, status 200 |
| `{"stock": 2, "operation": "adjust"}` | increments stock by 2, status 200 |
| `{"stock": -2, "operation": "adjust"}` | status 400 validation error because the validator requires a non-negative integer |

Consequences:

- exact stock writes can use `stock` without `operation`
- positive adjustment is possible through `operation: "adjust"`
- negative adjustment cannot be sent through this route even though the controller arithmetically supports it; ai-service must compute a valid final non-negative stock value instead
- a cross-seller stock update is rejected by ownership logic in the same way as product update

## 4. Product read caching

The public product list and product detail routes pass through Redis-backed response caching when Redis is enabled:

- `GET /api/products`: 180-second TTL
- `GET /api/products/{id}`: 300-second TTL
- `GET /api/products/seller/{sellerId}`: 180-second TTL

Cache keys include the original URL. No product-write cache invalidation was found in the product controller during inspection. Consequently, after a product write, a repeated identical product GET can technically return several minutes of stale data when Redis is active.

The AI service cannot modify that backend behavior from this repository boundary. Seller Copilot therefore adds a unique ignored `_agent_cache_bust` query parameter to catalog scans and product-detail re-reads. The product controller reads only known query fields, so this parameter does not affect filtering, while the cache middleware treats the URL as new. This is required for executor freshness checks; correctness must not depend on Redis being disabled locally.

## 5. Cart write behavior

Observed cart rules:

| Operation | Observed result |
|---|---|
| add missing product | 404 `Product not found` |
| add new sale product quantity 2 | status 200, quantity 2, unit price uses `salePrice` |
| repeat add same product quantity 1 | quantity increments to 3 and unit price refreshes to the current effective price |
| `PUT /api/cart/items/{productId}` quantity 1 | sets exact quantity to 1 and refreshes effective price |
| put quantity 0 | status 400 validation error `Quantity must be at least 1` |
| put a product id that does not exist | 404 `Product not found` |
| put an existing product that is not in the user's cart | 404 `Item not found in cart` |
| add quantity above stock | status 400 `Insufficient stock available` |

The backend's literal effective-price expression is:

```text
product.onSale ? product.salePrice : product.price
```

There is no fallback when `onSale` is true but `salePrice` is null or invalid. The concierge must therefore detect malformed sale state before using a product in budget/cart calculations; it must not assume the backend will repair it.

Observed cart totals:

- subtotal is sum of snapshotted item price times quantity
- tax is 18% of subtotal and may contain floating-point artifacts
- shipping is 50 when subtotal is less than or equal to 500, otherwise 0
- total is subtotal + tax + shipping

Consequences for the Shopping Concierge:

- `POST /api/cart/items` is additive and must not be blindly retried
- repeat add also refreshes the unit price for all quantity of that item, so the commit algorithm must account for this side effect
- exact quantity correction can use `PUT /api/cart/items/{productId}`
- agent budget math must use decimal arithmetic internally even though backend cart totals use JavaScript floating point

## 6. Appointment creation behavior

`POST /api/appointments` accepts JSON.

Required by validators/controller:

- `veterinary`: Mongo ObjectId for an approved user whose role is `veterinary`
- `petName`: non-empty
- `petType`: non-empty; model enum after lowercase normalization is `dog`, `cat`, `bird`, `rabbit`, `fish`, `hamster`, `other`
- `date`: ISO-8601 date
- `timeSlot`: string such as `09:00-10:00`
- `reason`: non-empty

The requested day and time must be included in the veterinary user's `vetInfo.availableDays` and `vetInfo.availableTimeSlots`.

Observed results:

| Case | Observed result |
|---|---|
| valid string time slot | 201, appointment status `pending`, pet type normalized to lowercase, consultation fee copied from vet or defaulted |
| same vet/date/time again | 400 `This time slot is already booked` |
| time outside configured availability | 400 `Time slot ... is not available. Available slots: ...` |
| missing reason | 400 validation error shape with field `reason` |
| unapproved veterinary | 400 `Invalid or unapproved veterinary selected` |

Appointment creation routes require authentication but, like cart routes, do not enforce a customer-only role at middleware level. The AI service must therefore perform its own role isolation.
