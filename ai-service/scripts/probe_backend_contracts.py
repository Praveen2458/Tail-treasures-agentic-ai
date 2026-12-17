import argparse
import json
import uuid
from datetime import date, timedelta
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx
from bson import ObjectId
from pymongo import MongoClient

TEST_PASSWORD = "ContractTest!234"
SAFE_DATABASE_MARKERS = ("test", "verify", "fixture")


def response_body(response: httpx.Response) -> Dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {"non_json": response.text[:200]}
    return body if isinstance(body, dict) else {"value": body}


def compact_response(response: httpx.Response) -> Dict[str, Any]:
    body = response_body(response)
    result: Dict[str, Any] = {"status": response.status_code}
    for key in ("success", "message", "error", "errors"):
        if key in body:
            result[key] = body[key]
    return result


def product_summary(body: Dict[str, Any]) -> Dict[str, Any]:
    product = body.get("data") if isinstance(body.get("data"), dict) else {}
    return {
        "id": str(product.get("_id", "")),
        "price": product.get("price"),
        "salePrice": product.get("salePrice"),
        "onSale": product.get("onSale"),
        "stock": product.get("stock"),
        "seller": str(product.get("seller", "")),
    }


def cart_item_summary(body: Dict[str, Any], product_id: str) -> Dict[str, Any]:
    cart = body.get("data") if isinstance(body.get("data"), dict) else {}
    items = cart.get("items") if isinstance(cart.get("items"), list) else []
    for item in items:
        product_ref = item.get("product")
        if isinstance(product_ref, dict):
            item_product_id = str(product_ref.get("_id"))
        else:
            item_product_id = str(product_ref)
        if item_product_id == product_id:
            return {
                "quantity": item.get("quantity"),
                "price": item.get("price"),
                "subtotal": cart.get("subtotal"),
                "tax": cart.get("tax"),
                "shipping": cart.get("shipping"),
                "total": cart.get("total"),
            }
    return {"item_found": False}


def multipart_fields(fields: Dict[str, Any]) -> Dict[str, tuple]:
    return {key: (None, str(value).lower() if isinstance(value, bool) else str(value)) for key, value in fields.items()}


class BackendContractProbe:
    def __init__(self, backend_url: str, mongodb_uri: str) -> None:
        self.backend_url = backend_url.rstrip("/")
        self.client = httpx.Client(timeout=15.0)
        self.mongo = MongoClient(mongodb_uri, serverSelectionTimeoutMS=5000)
        self.db = self.mongo.get_default_database()
        database_name = self.db.name.lower()
        if not any(marker in database_name for marker in SAFE_DATABASE_MARKERS):
            raise RuntimeError(
                "Refusing to probe a database whose name does not contain test, verify, or fixture"
            )
        self.run_id = f"contract-{date.today().isoformat()}-{uuid.uuid4().hex[:8]}"
        self.report: Dict[str, Any] = {
            "run_id": self.run_id,
            "backend_url": self.backend_url,
            "database": self.db.name,
            "results": {},
        }

    def close(self) -> None:
        self.client.close()
        self.mongo.close()

    def record(self, section: str, name: str, response: httpx.Response, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        entry = compact_response(response)
        if extra:
            entry.update(extra)
        self.report["results"].setdefault(section, {})[name] = entry
        return entry

    def register(self, label: str, role: str, vet_info: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
        email = f"{self.run_id}-{label}@example.test"
        payload: Dict[str, Any] = {
            "name": f"{self.run_id} {label}",
            "email": email,
            "password": TEST_PASSWORD,
            "password2": TEST_PASSWORD,
            "role": role,
        }
        if vet_info is not None:
            payload["vetInfo"] = vet_info
        response = self.client.post(f"{self.backend_url}/api/auth/register", json=payload)
        body = response_body(response)
        if response.status_code != 201:
            raise RuntimeError(f"Could not register {label}: HTTP {response.status_code} {body.get('message')}")
        return {
            "email": email,
            "id": str(body["user"]["_id"]),
            "registration_token": body["token"],
        }

    def approve_user(self, email: str) -> None:
        result = self.db.users.update_one({"email": email}, {"$set": {"isApproved": True}})
        if result.matched_count != 1:
            raise RuntimeError("Could not approve test user in test database")

    def login(self, email: str) -> str:
        response = self.client.post(
            f"{self.backend_url}/api/auth/login",
            json={"email": email, "password": TEST_PASSWORD},
        )
        body = response_body(response)
        if response.status_code != 200:
            raise RuntimeError(f"Could not log in {email}: HTTP {response.status_code} {body.get('message')}")
        return body["token"]

    def headers(self, token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def run(self) -> Dict[str, Any]:
        vet_info = {
            "clinicName": "Contract Test Clinic",
            "licenseNumber": "TEST-123",
            "consultationFee": 500,
            "availableDays": [
                "Monday",
                "Tuesday",
                "Wednesday",
                "Thursday",
                "Friday",
                "Saturday",
                "Sunday",
            ],
            "availableTimeSlots": [
                {"start": "09:00", "end": "10:00"},
                {"start": "10:00", "end": "11:00"},
            ],
        }

        seller = self.register("seller-one", "seller")
        other_seller = self.register("seller-two", "seller")
        customer = self.register("customer", "customer")
        customer_totals = self.register("customer-totals", "customer")
        vet = self.register("vet", "veterinary", vet_info)
        unapproved_vet = self.register("unapproved-vet", "veterinary", vet_info)

        for user in (seller, other_seller, vet):
            self.approve_user(user["email"])

        seller_token = self.login(seller["email"])
        other_seller_token = self.login(other_seller["email"])
        customer_token = self.login(customer["email"])
        customer_totals_token = self.login(customer_totals["email"])

        json_product_payload = {
            "name": f"{self.run_id} JSON cat toy",
            "description": "Contract verification product description.",
            "price": 120.5,
            "stock": 10,
            "category": "toys",
            "petType": "cat",
            "onSale": False,
        }
        response = self.client.post(
            f"{self.backend_url}/api/products",
            json=json_product_payload,
            headers=self.headers(seller_token),
        )
        body = response_body(response)
        json_product = product_summary(body)
        self.record(
            "products",
            "create_json_without_images",
            response,
            {"product": json_product},
        )

        multipart_product_payload = {
            "name": f"{self.run_id} multipart dog food",
            "description": "Multipart verification product description.",
            "price": 200,
            "stock": 7,
            "category": "food",
            "petType": "dog",
            "onSale": False,
        }
        response = self.client.post(
            f"{self.backend_url}/api/products",
            data=None,
            files=multipart_fields(multipart_product_payload),
            headers=self.headers(seller_token),
        )
        multipart_product = product_summary(response_body(response))
        self.record(
            "products",
            "create_multipart_without_images",
            response,
            {"product": multipart_product},
        )

        response = self.client.post(
            f"{self.backend_url}/api/products",
            json={},
            headers=self.headers(seller_token),
        )
        self.record("products", "create_missing_required_fields", response)

        zero_price_payload = dict(json_product_payload)
        zero_price_payload.update({"name": f"{self.run_id} zero price", "price": 0})
        response = self.client.post(
            f"{self.backend_url}/api/products",
            json=zero_price_payload,
            headers=self.headers(seller_token),
        )
        self.record(
            "products",
            "create_zero_price",
            response,
            {"product": product_summary(response_body(response))},
        )

        invalid_category_payload = dict(json_product_payload)
        invalid_category_payload.update({"name": f"{self.run_id} invalid category", "category": "electronics"})
        response = self.client.post(
            f"{self.backend_url}/api/products",
            json=invalid_category_payload,
            headers=self.headers(seller_token),
        )
        self.record("products", "create_invalid_category", response)

        missing_pet_type_payload = dict(json_product_payload)
        missing_pet_type_payload.update({"name": f"{self.run_id} missing pet type"})
        missing_pet_type_payload.pop("petType")
        response = self.client.post(
            f"{self.backend_url}/api/products",
            json=missing_pet_type_payload,
            headers=self.headers(seller_token),
        )
        self.record("products", "create_missing_pet_type", response)

        inverted_sale_payload = dict(json_product_payload)
        inverted_sale_payload.update(
            {
                "name": f"{self.run_id} inverted sale",
                "price": 100,
                "salePrice": 150,
                "onSale": True,
            }
        )
        response = self.client.post(
            f"{self.backend_url}/api/products",
            json=inverted_sale_payload,
            headers=self.headers(seller_token),
        )
        inverted_sale_product = product_summary(response_body(response))
        self.record(
            "products",
            "create_inverted_sale_price",
            response,
            {"product": inverted_sale_product},
        )

        missing_sale_price_payload = dict(json_product_payload)
        missing_sale_price_payload.update(
            {
                "name": f"{self.run_id} missing sale price",
                "onSale": True,
            }
        )
        missing_sale_price_payload.pop("salePrice", None)
        response = self.client.post(
            f"{self.backend_url}/api/products",
            json=missing_sale_price_payload,
            headers=self.headers(seller_token),
        )
        self.record(
            "products",
            "create_missing_sale_price",
            response,
            {"product": product_summary(response_body(response))},
        )

        product_id = json_product["id"]
        response = self.client.put(
            f"{self.backend_url}/api/products/{product_id}",
            json={"price": 130.75, "stock": 8},
            headers=self.headers(seller_token),
        )
        self.record(
            "products",
            "update_json",
            response,
            {"product": product_summary(response_body(response))},
        )

        response = self.client.put(
            f"{self.backend_url}/api/products/{product_id}",
            files=multipart_fields({"description": "Updated through multipart form data."}),
            headers=self.headers(seller_token),
        )
        self.record("products", "update_multipart_without_images", response)

        response = self.client.put(
            f"{self.backend_url}/api/products/{inverted_sale_product['id']}",
            json={"price": 100, "salePrice": 150, "onSale": True},
            headers=self.headers(seller_token),
        )
        self.record(
            "products",
            "update_inverted_sale_price",
            response,
            {"product": product_summary(response_body(response))},
        )

        response = self.client.put(
            f"{self.backend_url}/api/products/{product_id}",
            json={"price": 140},
            headers=self.headers(other_seller_token),
        )
        self.record("products", "update_cross_seller", response)

        response = self.client.patch(
            f"{self.backend_url}/api/products/{product_id}/stock",
            json={"stock": 5},
            headers=self.headers(seller_token),
        )
        self.record(
            "products",
            "stock_set_json",
            response,
            {"product": product_summary(response_body(response))},
        )

        response = self.client.patch(
            f"{self.backend_url}/api/products/{product_id}/stock",
            json={"stock": 2, "operation": "adjust"},
            headers=self.headers(seller_token),
        )
        self.record(
            "products",
            "stock_adjust_positive_json",
            response,
            {"product": product_summary(response_body(response))},
        )

        response = self.client.patch(
            f"{self.backend_url}/api/products/{product_id}/stock",
            json={"stock": -2, "operation": "adjust"},
            headers=self.headers(seller_token),
        )
        self.record("products", "stock_adjust_negative_json", response)

        response = self.client.patch(
            f"{self.backend_url}/api/products/{product_id}/stock",
            json={"stock": 99},
            headers=self.headers(other_seller_token),
        )
        self.record("products", "stock_update_cross_seller", response)

        sale_product_payload = {
            "name": f"{self.run_id} sale cart food",
            "description": "Sale product used for cart contract checks.",
            "price": 100,
            "salePrice": 80,
            "onSale": True,
            "stock": 5,
            "category": "food",
            "petType": "cat",
        }
        response = self.client.post(
            f"{self.backend_url}/api/products",
            json=sale_product_payload,
            headers=self.headers(seller_token),
        )
        sale_product = product_summary(response_body(response))
        sale_product_id = sale_product["id"]
        self.record("cart", "create_sale_product", response, {"product": sale_product})

        missing_product_id = str(ObjectId())
        response = self.client.post(
            f"{self.backend_url}/api/cart/items",
            json={"productId": missing_product_id, "quantity": 1},
            headers=self.headers(customer_token),
        )
        self.record("cart", "add_missing_product", response)

        response = self.client.post(
            f"{self.backend_url}/api/cart/items",
            json={"productId": sale_product_id, "quantity": 2},
            headers=self.headers(customer_token),
        )
        self.record(
            "cart",
            "add_new_item_uses_sale_price",
            response,
            {"item": cart_item_summary(response_body(response), sale_product_id)},
        )

        self.client.put(
            f"{self.backend_url}/api/products/{sale_product_id}",
            json={"price": 110, "salePrice": 90, "onSale": True},
            headers=self.headers(seller_token),
        )
        response = self.client.post(
            f"{self.backend_url}/api/cart/items",
            json={"productId": sale_product_id, "quantity": 1},
            headers=self.headers(customer_token),
        )
        self.record(
            "cart",
            "repeat_add_increments_and_refreshes_price",
            response,
            {"item": cart_item_summary(response_body(response), sale_product_id)},
        )

        response = self.client.put(
            f"{self.backend_url}/api/cart/items/{sale_product_id}",
            json={"quantity": 1},
            headers=self.headers(customer_token),
        )
        self.record(
            "cart",
            "put_existing_item_sets_exact_quantity",
            response,
            {"item": cart_item_summary(response_body(response), sale_product_id)},
        )

        response = self.client.put(
            f"{self.backend_url}/api/cart/items/{sale_product_id}",
            json={"quantity": 0},
            headers=self.headers(customer_token),
        )
        self.record("cart", "put_zero_quantity", response)

        response = self.client.put(
            f"{self.backend_url}/api/cart/items/{missing_product_id}",
            json={"quantity": 1},
            headers=self.headers(customer_token),
        )
        self.record("cart", "put_missing_product", response)

        response = self.client.post(
            f"{self.backend_url}/api/cart/items",
            json={"productId": sale_product_id, "quantity": 99},
            headers=self.headers(customer_token),
        )
        self.record("cart", "add_insufficient_stock", response)

        boundary_product_payload = {
            "name": f"{self.run_id} shipping boundary food",
            "description": "Sale product used for cart shipping boundary checks.",
            "price": 300,
            "salePrice": 250,
            "onSale": True,
            "stock": 5,
            "category": "food",
            "petType": "dog",
        }
        response = self.client.post(
            f"{self.backend_url}/api/products",
            json=boundary_product_payload,
            headers=self.headers(seller_token),
        )
        boundary_product_id = product_summary(response_body(response))["id"]
        response = self.client.put(
            f"{self.backend_url}/api/cart/items/{boundary_product_id}",
            json={"quantity": 1},
            headers=self.headers(customer_token),
        )
        self.record("cart", "put_product_not_in_cart", response)

        response = self.client.post(
            f"{self.backend_url}/api/cart/items",
            json={"productId": boundary_product_id, "quantity": 2},
            headers=self.headers(customer_totals_token),
        )
        self.record(
            "cart",
            "subtotal_exactly_500_has_shipping_50",
            response,
            {"item": cart_item_summary(response_body(response), boundary_product_id)},
        )
        response = self.client.put(
            f"{self.backend_url}/api/cart/items/{boundary_product_id}",
            json={"quantity": 3},
            headers=self.headers(customer_totals_token),
        )
        self.record(
            "cart",
            "subtotal_above_500_has_free_shipping",
            response,
            {"item": cart_item_summary(response_body(response), boundary_product_id)},
        )

        appointment_date = (date.today() + timedelta(days=1)).isoformat()
        appointment_payload = {
            "veterinary": vet["id"],
            "petName": "Contract Cat",
            "petType": "CAT",
            "date": appointment_date,
            "timeSlot": "09:00-10:00",
            "reason": "Contract verification checkup",
        }
        response = self.client.post(
            f"{self.backend_url}/api/appointments",
            json=appointment_payload,
            headers=self.headers(customer_token),
        )
        appointment_body = response_body(response)
        appointment_data = appointment_body.get("data") if isinstance(appointment_body.get("data"), dict) else {}
        self.record(
            "appointments",
            "create_valid_string_timeslot",
            response,
            {
                "appointment": {
                    "id": str(appointment_data.get("_id", "")),
                    "status": appointment_data.get("status"),
                    "petType": appointment_data.get("petType"),
                    "consultationFee": appointment_data.get("consultationFee"),
                }
            },
        )

        response = self.client.post(
            f"{self.backend_url}/api/appointments",
            json=appointment_payload,
            headers=self.headers(customer_token),
        )
        self.record("appointments", "create_duplicate_slot", response)

        unavailable_payload = dict(appointment_payload)
        unavailable_payload["timeSlot"] = "11:00-12:00"
        response = self.client.post(
            f"{self.backend_url}/api/appointments",
            json=unavailable_payload,
            headers=self.headers(customer_token),
        )
        self.record("appointments", "create_unavailable_slot", response)

        missing_reason_payload = dict(appointment_payload)
        missing_reason_payload["timeSlot"] = "10:00-11:00"
        missing_reason_payload.pop("reason")
        response = self.client.post(
            f"{self.backend_url}/api/appointments",
            json=missing_reason_payload,
            headers=self.headers(customer_token),
        )
        self.record("appointments", "create_missing_reason", response)

        unapproved_payload = dict(appointment_payload)
        unapproved_payload["veterinary"] = unapproved_vet["id"]
        unapproved_payload["timeSlot"] = "10:00-11:00"
        response = self.client.post(
            f"{self.backend_url}/api/appointments",
            json=unapproved_payload,
            headers=self.headers(customer_token),
        )
        self.record("appointments", "create_unapproved_vet", response)

        return self.report


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe local test-backend write contracts")
    parser.add_argument("--backend-url", default="http://localhost:5000")
    parser.add_argument("--mongodb-uri", required=True)
    parser.add_argument("--output")
    args = parser.parse_args()

    probe = BackendContractProbe(args.backend_url, args.mongodb_uri)
    try:
        report = probe.run()
    finally:
        probe.close()

    rendered = json.dumps(report, indent=2, default=str)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as output_file:
            output_file.write(rendered + "\n")
    print(rendered)


if __name__ == "__main__":
    main()
