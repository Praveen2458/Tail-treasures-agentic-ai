import pytest

from app.schemas.auth import CurrentUser
from app.schemas.products import SellerProductFilter
from app.schemas.seller import SellerReadFocus
from app.seller_advice import build_price_sanity_advice, format_inventory_response
from app.tools.seller_products import SellerProductReadTools


def oid(number: int) -> str:
    return f"65f{number:021x}"


SELLER_ID = oid(1)
OTHER_SELLER_ID = oid(2)


def raw_product(product_id, seller_id, name, price, **overrides):
    product = {
        "_id": product_id,
        "seller": {"_id": seller_id},
        "name": name,
        "description": "Fixture product description.",
        "category": "toys",
        "petType": "cat",
        "price": price,
        "salePrice": None,
        "onSale": False,
        "stock": 5,
    }
    product.update(overrides)
    return product


class AdviceBackend:
    def __init__(self, rows):
        self.rows = list(rows)

    async def list_products(self, token, params):
        rows = list(self.rows)
        seller = params.get("seller")
        if seller is not None:
            rows = [row for row in rows if row["seller"]["_id"] == seller]
        limit = int(params.get("limit", 50))
        return {
            "success": True,
            "data": rows[:limit],
            "pagination": {"totalProducts": len(rows)},
        }

    async def get_product(self, token, product_id):
        return None


async def scan_products(backend, user):
    tools = SellerProductReadTools(backend)
    return await tools.list_seller_products("token", user, SellerProductFilter())


async def test_inventory_response_marks_inconsistent_sale_data() -> None:
    user = CurrentUser(id=SELLER_ID, role="seller", isApproved=True)
    rows = [
        raw_product(
            oid(10),
            SELLER_ID,
            "Inverted Sale Toy",
            100,
            salePrice=150,
            onSale=True,
        )
    ]
    scan = await scan_products(AdviceBackend(rows), user)

    text = format_inventory_response(
        scan.products,
        focus=SellerReadFocus.INVALID_SALE_DATA,
        scanned_count=scan.scanned_count,
        truncated=False,
        scan_cap=100,
    )

    assert "inconsistent sale data" in text
    assert "Inverted Sale Toy" in text
    assert "inverted_sale_price" in text


async def test_price_advice_flags_far_outlier_using_competitor_distribution() -> None:
    user = CurrentUser(id=SELLER_ID, role="seller", isApproved=True)
    rows = [
        raw_product(oid(10), SELLER_ID, "Very Expensive Cat Toy", 1000),
        raw_product(oid(20), OTHER_SELLER_ID, "Competitor Toy A", 200),
        raw_product(oid(21), OTHER_SELLER_ID, "Competitor Toy B", 220),
        raw_product(oid(22), OTHER_SELLER_ID, "Competitor Toy C", 210),
    ]
    tools = SellerProductReadTools(AdviceBackend(rows))

    text = await build_price_sanity_advice(
        tools,
        token="seller-token",
        user=user,
        filters=SellerProductFilter(category="toys", pet_type="cat"),
        scan_cap=100,
    )

    assert text.startswith("Price advice (read-only")
    assert "Very Expensive Cat Toy" in text
    assert "appears high" in text
    assert "median ₹210.00" in text
    assert "seller-token" not in text
    assert "seller@example.com" not in text
