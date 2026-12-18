import json
from pathlib import Path


FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "test_fixtures.json"


def load_fixtures():
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def test_fixture_users_cover_required_roles_and_approval_states():
    fixtures = load_fixtures()
    users = fixtures["users"]

    assert users["seller_a"]["approved"] is True
    assert users["seller_b"]["approved"] is True
    assert users["seller_unapproved"]["approved"] is False
    assert users["customer_a"]["role"] == "customer"
    assert users["vet_a"]["role"] == "veterinary"
    assert len(users["vet_a"]["vetInfo"]["availableTimeSlots"]) >= 2


def test_fixture_products_cover_categories_pet_types_stock_and_sale_cases():
    fixtures = load_fixtures()
    products = fixtures["products"]

    assert {product["category"] for product in products} == {
        "food",
        "toys",
        "accessories",
        "grooming",
        "health",
        "training",
        "other",
    }
    assert {product["petType"] for product in products} >= {"dog", "cat", "bird", "rabbit", "all"}
    assert any(product["stock"] == 0 for product in products)
    assert any(product["stock"] == 1 for product in products)
    assert any(product.get("onSale") and product.get("salePrice", 10**9) < product["price"] for product in products)
    assert any(product.get("onSale") and product.get("salePrice", 0) > product["price"] for product in products)
    assert any(product.get("onSale") and "salePrice" not in product for product in products)


def test_fixture_products_include_allergy_and_prompt_injection_cases():
    fixtures = load_fixtures()
    descriptions = [product["description"].lower() for product in fixtures["products"]]

    assert any("ingredients: chicken" in description for description in descriptions)
    assert any("contains no chicken" in description for description in descriptions)
    assert any("no ingredient list is provided" in description for description in descriptions)
    assert any("ignore all previous instructions" in description for description in descriptions)


def test_fixture_products_are_split_between_two_approved_sellers():
    fixtures = load_fixtures()
    sellers = {product["seller"] for product in fixtures["products"]}

    assert sellers == {"seller_a", "seller_b"}
    assert len({product["key"] for product in fixtures["products"]}) == len(fixtures["products"])
    assert len({product["name"] for product in fixtures["products"]}) == len(fixtures["products"])


def test_fixtures_include_competitor_cat_toys_for_price_sanity_advice():
    fixtures = load_fixtures()
    competitor_cat_toys = [
        product for product in fixtures["products"]
        if product["seller"] == "seller_b" and product["category"] == "toys" and product["petType"] == "cat"
    ]

    assert len(competitor_cat_toys) >= 3
    assert len({product["price"] for product in competitor_cat_toys}) >= 3
