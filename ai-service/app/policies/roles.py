from typing import Optional

from app.schemas.auth import Role

SELLER_AGENT = "seller_copilot"
CUSTOMER_AGENT = "shopping_concierge"

SUPPORTED_AGENT_ROLES = {"seller", "customer"}


def is_supported_agent_role(role: Role) -> bool:
    return role in SUPPORTED_AGENT_ROLES


def assistant_type_for_role(role: Role) -> Optional[str]:
    if role == "seller":
        return SELLER_AGENT
    if role == "customer":
        return CUSTOMER_AGENT
    return None


def assistant_type_for_identity(role: Role, *, is_approved: bool) -> Optional[str]:
    if role == "seller" and not is_approved:
        return None
    return assistant_type_for_role(role)


def unsupported_role_message(role: Role, *, is_approved: bool = True) -> str:
    if role == "seller" and not is_approved:
        return (
            "Your seller account is pending approval. The Seller Copilot becomes "
            "available after the marketplace approves the seller account."
        )
    return (
        f"You are signed in as {role}. The Tail Treasures assistant is currently "
        "available only for seller and customer accounts."
    )
