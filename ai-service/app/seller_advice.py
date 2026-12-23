from decimal import Decimal
from typing import List, Optional, Sequence

from app.schemas.auth import CurrentUser
from app.schemas.products import (
    ProductSaleState,
    SellerProductFilter,
    SellerProductSummary,
)
from app.schemas.seller import SellerReadFocus
from app.tools.seller_products import SellerProductReadTools

_VALID_COMPARISON_STATES = {ProductSaleState.NOT_ON_SALE, ProductSaleState.VALID_SALE}
_INVALID_DATA_STATES = {
    ProductSaleState.MISSING_SALE_PRICE,
    ProductSaleState.NON_POSITIVE_SALE_PRICE,
    ProductSaleState.INVERTED_SALE_PRICE,
    ProductSaleState.INVALID_PRICE_DATA,
}


def format_money(value: Optional[Decimal]) -> str:
    if value is None:
        return "unknown"
    return f"₹{value.quantize(Decimal('0.01'))}"


def product_display_name(product: SellerProductSummary) -> str:
    return product.name.content or f"product {product.id[-6:]}"


def format_inventory_response(
    products: Sequence[SellerProductSummary],
    *,
    focus: SellerReadFocus,
    scanned_count: int,
    truncated: bool,
    scan_cap: int,
    read_filter: Optional[SellerProductFilter] = None,
    max_display: int = 100,
) -> str:
    if focus == SellerReadFocus.INVALID_SALE_DATA:
        products = [product for product in products if product.sale_state in _INVALID_DATA_STATES]
    elif focus == SellerReadFocus.LOWEST_STOCK:
        with_stock = [product for product in products if product.stock is not None]
        if with_stock:
            target = min(product.stock for product in with_stock if product.stock is not None)
            products = [product for product in with_stock if product.stock == target]
        else:
            products = []
    elif focus == SellerReadFocus.HIGHEST_STOCK:
        with_stock = [product for product in products if product.stock is not None]
        if with_stock:
            target = max(product.stock for product in with_stock if product.stock is not None)
            products = [product for product in with_stock if product.stock == target]
        else:
            products = []
    elif focus == SellerReadFocus.LOWEST_PRICE:
        with_price = [product for product in products if product.effective_price is not None]
        if with_price:
            target = min(product.effective_price for product in with_price if product.effective_price is not None)
            products = [product for product in with_price if product.effective_price == target]
        else:
            products = []
    elif focus == SellerReadFocus.HIGHEST_PRICE:
        with_price = [product for product in products if product.effective_price is not None]
        if with_price:
            target = max(product.effective_price for product in with_price if product.effective_price is not None)
            products = [product for product in with_price if product.effective_price == target]
        else:
            products = []

    if not products:
        if read_filter is not None and (read_filter.min_stock is not None or read_filter.max_stock is not None):
            parts = []
            if read_filter.min_stock is not None:
                parts.append(f">= {read_filter.min_stock}")
            if read_filter.max_stock is not None:
                parts.append(f"<= {read_filter.max_stock}")
            return f"I found no products in your seller catalog with stock {' and '.join(parts)}."
        focus_text = {
            SellerReadFocus.OUT_OF_STOCK: "out-of-stock products",
            SellerReadFocus.LOW_STOCK: "low-stock products",
            SellerReadFocus.ON_SALE: "products currently marked on sale",
            SellerReadFocus.INVALID_SALE_DATA: "products with inconsistent sale data",
        }.get(focus, "matching products")
        return f"I found no {focus_text} in your seller catalog."

    headings = {
        SellerReadFocus.OUT_OF_STOCK: "Out-of-stock products",
        SellerReadFocus.LOW_STOCK: "Low-stock products",
        SellerReadFocus.LOWEST_STOCK: "Lowest-stock product(s)",
        SellerReadFocus.HIGHEST_STOCK: "Highest-stock product(s)",
        SellerReadFocus.LOWEST_PRICE: "Lowest-priced product(s)",
        SellerReadFocus.HIGHEST_PRICE: "Highest-priced product(s)",
        SellerReadFocus.ON_SALE: "Products currently marked on sale",
        SellerReadFocus.INVALID_SALE_DATA: "Products with inconsistent sale data",
    }
    heading = headings.get(focus, "Matching seller products")
    if focus == SellerReadFocus.ALL and read_filter is not None:
        bounds = []
        if read_filter.min_stock is not None:
            bounds.append(f">= {read_filter.min_stock}")
        if read_filter.max_stock is not None:
            bounds.append(f"<= {read_filter.max_stock}")
        if bounds:
            heading = f"Products with stock {' and '.join(bounds)}"
    lines = [f"{heading} ({len(products)} found):"]
    for product in list(products)[:max_display]:
        stock = "unknown" if product.stock is None else str(product.stock)
        price_text = f"base {format_money(product.price)}"
        if product.on_sale:
            price_text += f", sale {format_money(product.sale_price)}"
        state_note = ""
        if product.sale_state in _INVALID_DATA_STATES:
            state_note = f" [{product.sale_state.value}]"
        lines.append(f"- {product_display_name(product)}: stock {stock}, {price_text}{state_note}")

    if len(products) > max_display:
        lines.append(f"…and {len(products) - max_display} more. Narrow the question for a complete list.")
    if truncated:
        lines.append(
            f"Catalog scan was capped at {scan_cap} products after scanning {scanned_count}; narrow the filter before relying on this as exhaustive."
        )
    return "\n".join(lines)


async def build_price_sanity_advice(
    read_tools: SellerProductReadTools,
    *,
    token: str,
    user: CurrentUser,
    filters: Optional[SellerProductFilter] = None,
    scan_cap: int,
    max_products: int = 8,
) -> str:
    """Read-only comparison advice. It never selects or modifies write targets."""

    own_scan = await read_tools.list_seller_products(
        token,
        user,
        filters or SellerProductFilter(),
        scan_cap=scan_cap,
    )
    candidates = [
        product
        for product in own_scan.products
        if product.category is not None
        and product.pet_type is not None
        and product.effective_price is not None
        and product.sale_state in _VALID_COMPARISON_STATES
    ]
    if not candidates:
        return (
            "Price advice: I could not find enough well-formed seller products to compare. "
            "Products with missing prices or inconsistent sale data were excluded. This is advice only; nothing was changed."
        )

    lines: List[str] = [
        "Price advice (read-only; nothing was changed):",
    ]
    compared = 0
    outliers = 0
    insufficient = 0
    comparison_truncated = False
    comparison_cache = {}

    for product in candidates[:max_products]:
        comparison_key = (product.category, product.pet_type)
        if comparison_key not in comparison_cache:
            comparison_filter = SellerProductFilter(
                category=product.category,
                pet_type=product.pet_type,
            )
            comparison_cache[comparison_key] = await read_tools.compare_catalog_products(
                token,
                user,
                comparison_filter,
                scan_cap=scan_cap,
                exclude_own_products=True,
            )
        comparison = comparison_cache[comparison_key]
        distribution = comparison.price_distribution
        comparison_truncated = comparison_truncated or comparison.truncated
        if distribution.count < 2 or distribution.median is None or distribution.median <= 0:
            insufficient += 1
            continue

        compared += 1
        price = product.effective_price
        assert price is not None
        ratio = price / distribution.median
        if ratio >= Decimal("1.5"):
            outliers += 1
            verdict = f"appears high at about {ratio.quantize(Decimal('0.1'))}× the comparison median"
        elif ratio <= Decimal("0.5"):
            outliers += 1
            verdict = f"appears low at about {ratio.quantize(Decimal('0.1'))}× the comparison median"
        else:
            verdict = "is within the broad comparison range"

        lines.append(
            f"- {product_display_name(product)}: {format_money(price)} {verdict} "
            f"(median {format_money(distribution.median)}, range {format_money(distribution.minimum)}–{format_money(distribution.maximum)}, "
            f"{distribution.count} comparable products)."
        )

    if compared == 0:
        lines.append("I could not find enough comparable catalog products for a reliable comparison.")
    elif outliers == 0:
        lines.append("No obvious far-outlier prices were found among the compared products.")
    if insufficient:
        lines.append(f"{insufficient} product(s) were skipped because there were too few comparable products.")
    skipped_malformed = len(own_scan.products) - len(candidates)
    if skipped_malformed > 0:
        lines.append(f"{skipped_malformed} product(s) were skipped because price/category/pet-type data was incomplete or inconsistent.")
    if len(candidates) > max_products:
        lines.append(f"Only the first {max_products} eligible products were compared; narrow the request for a more specific review.")
    if comparison_truncated:
        lines.append("The public catalog comparison scan hit the scan cap, so this advice may not be exhaustive.")
    if own_scan.truncated:
        lines.append("Your catalog scan hit the scan cap, so this advice is not exhaustive.")
    return "\n".join(lines)
