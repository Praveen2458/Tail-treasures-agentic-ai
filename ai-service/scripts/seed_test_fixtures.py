import argparse
import json
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
from pymongo import MongoClient

SAFE_DATABASE_MARKERS = ("test", "verify", "fixture")
FIXTURE_PRODUCT_PREFIX = "AI FIXTURE "


def response_body(response: httpx.Response) -> Dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {"message": response.text[:200]}
    return body if isinstance(body, dict) else {"value": body}


class FixtureSeeder:
    def __init__(self, backend_url: str, mongodb_uri: str, fixture_path: Path) -> None:
        self.backend_url = backend_url.rstrip("/")
        self.client = httpx.Client(timeout=15.0)
        self.mongo = MongoClient(mongodb_uri, serverSelectionTimeoutMS=5000)
        self.db = self.mongo.get_default_database()
        database_name = self.db.name.lower()
        if not any(marker in database_name for marker in SAFE_DATABASE_MARKERS):
            raise RuntimeError(
                "Refusing to seed fixtures in a database whose name does not contain test, verify, or fixture"
            )
        self.fixtures = json.loads(fixture_path.read_text(encoding="utf-8"))
        self.password = self.fixtures["password"]
        self.manifest: Dict[str, Any] = {
            "database": self.db.name,
            "users": {},
            "products": {},
        }

    def close(self) -> None:
        self.client.close()
        self.mongo.close()

    def headers(self, token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def reset_fixture_data(self) -> None:
        emails = [user["email"] for user in self.fixtures["users"].values()]
        user_ids = list(self.db.users.find({"email": {"$in": emails}}, {"_id": 1}))
        ids = [user["_id"] for user in user_ids]
        if ids:
            self.db.appointments.delete_many({"$or": [{"customer": {"$in": ids}}, {"veterinary": {"$in": ids}}]})
            self.db.carts.delete_many({"customer": {"$in": ids}})
        self.db.products.delete_many({"name": {"$regex": f"^{FIXTURE_PRODUCT_PREFIX}"}})
        self.db.users.delete_many({"email": {"$in": emails}})

    def ensure_user(self, key: str, spec: Dict[str, Any]) -> Dict[str, Any]:
        email = spec["email"]
        existing = self.db.users.find_one({"email": email})
        if existing is None:
            payload: Dict[str, Any] = {
                "name": spec["name"],
                "email": email,
                "password": self.password,
                "password2": self.password,
                "role": spec["role"],
            }
            if "sellerInfo" in spec:
                payload["sellerInfo"] = spec["sellerInfo"]
            if "vetInfo" in spec:
                payload["vetInfo"] = spec["vetInfo"]
            response = self.client.post(f"{self.backend_url}/api/auth/register", json=payload)
            body = response_body(response)
            if response.status_code != 201:
                raise RuntimeError(f"Could not register fixture user {email}: {body.get('message')}")
            user_id = body["user"]["_id"]
        else:
            user_id = str(existing["_id"])

        update: Dict[str, Any] = {"isApproved": bool(spec.get("approved"))}
        if "vetInfo" in spec:
            update["vetInfo"] = spec["vetInfo"]
        if "sellerInfo" in spec:
            update["sellerInfo"] = spec["sellerInfo"]
        self.db.users.update_one({"email": email}, {"$set": update})

        self.manifest["users"][key] = {
            "id": str(user_id),
            "email": email,
            "role": spec["role"],
            "approved": bool(spec.get("approved")),
        }
        return self.manifest["users"][key]

    def login(self, email: str) -> str:
        response = self.client.post(
            f"{self.backend_url}/api/auth/login",
            json={"email": email, "password": self.password},
        )
        body = response_body(response)
        if response.status_code != 200:
            raise RuntimeError(f"Could not log in fixture user {email}: {body.get('message')}")
        return body["token"]

    def seller_products(self, seller_id: str) -> Dict[str, Dict[str, Any]]:
        response = self.client.get(
            f"{self.backend_url}/api/products/seller/{seller_id}",
            params={"page": 1, "limit": 100},
        )
        body = response_body(response)
        if response.status_code != 200:
            raise RuntimeError(f"Could not list fixture seller products: {body.get('message')}")
        products = body.get("data") if isinstance(body.get("data"), list) else []
        return {product["name"]: product for product in products}

    def ensure_product(
        self,
        spec: Dict[str, Any],
        *,
        seller_token: str,
        existing_by_name: Dict[str, Dict[str, Any]],
    ) -> str:
        payload = {
            key: value
            for key, value in spec.items()
            if key not in {"key", "seller"}
        }
        existing = existing_by_name.get(spec["name"])
        created = existing is None
        if created:
            response = self.client.post(
                f"{self.backend_url}/api/products",
                json=payload,
                headers=self.headers(seller_token),
            )
        else:
            response = self.client.put(
                f"{self.backend_url}/api/products/{existing['_id']}",
                json=payload,
                headers=self.headers(seller_token),
            )

        body = response_body(response)
        if response.status_code not in {200, 201}:
            raise RuntimeError(f"Could not seed fixture product {spec['name']}: {body.get('message')} {body.get('error')}")

        product = body.get("data") if isinstance(body.get("data"), dict) else {}
        product_id = str(product.get("_id") or (existing or {}).get("_id"))
        sale_price = spec.get("salePrice")
        if (
            created
            and spec.get("onSale") is True
            and isinstance(sale_price, (int, float))
            and sale_price > spec["price"]
        ):
            response = self.client.put(
                f"{self.backend_url}/api/products/{product_id}",
                json=payload,
                headers=self.headers(seller_token),
            )
            body = response_body(response)

        if response.status_code not in {200, 201}:
            raise RuntimeError(f"Could not finalize fixture product {spec['name']}: {body.get('message')} {body.get('error')}")
        return product_id

    def run(self, reset: bool = False) -> Dict[str, Any]:
        if reset:
            self.reset_fixture_data()

        users = {
            key: self.ensure_user(key, spec)
            for key, spec in self.fixtures["users"].items()
        }

        seller_tokens: Dict[str, str] = {}
        for seller_key in ("seller_a", "seller_b"):
            seller_tokens[seller_key] = self.login(users[seller_key]["email"])

        product_keys_by_seller: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for seller_key in ("seller_a", "seller_b"):
            product_keys_by_seller[seller_key] = self.seller_products(users[seller_key]["id"])

        for product_spec in self.fixtures["products"]:
            seller_key = product_spec["seller"]
            product_id = self.ensure_product(
                product_spec,
                seller_token=seller_tokens[seller_key],
                existing_by_name=product_keys_by_seller[seller_key],
            )
            self.manifest["products"][product_spec["key"]] = {
                "id": product_id,
                "seller": seller_key,
                "name": product_spec["name"],
            }

        return self.manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed deterministic Tail Treasures AI test fixtures")
    parser.add_argument("--backend-url", default="http://localhost:5000")
    parser.add_argument("--mongodb-uri", required=True)
    parser.add_argument("--fixtures", default="fixtures/test_fixtures.json")
    parser.add_argument("--manifest", default="data/fixture-manifest.json")
    parser.add_argument("--reset-fixture-data", action="store_true")
    args = parser.parse_args()

    seeder = FixtureSeeder(args.backend_url, args.mongodb_uri, Path(args.fixtures))
    try:
        manifest = seeder.run(reset=args.reset_fixture_data)
    finally:
        seeder.close()

    manifest_path = Path(args.manifest)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
