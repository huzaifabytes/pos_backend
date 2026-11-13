from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

ACCESS_AREAS = (
    "dashboard",
    "sales",
    "categories",
    "purchase",
    "stock",
    "pendings",
    "history",
    "ledger",
    "settings",
    "suppliers",
    "rtv",
    "rtv_approve",
    "rtv_dispatch",
    "rtv_settle",
    "rtv_replacement",
    "rtv_cancel",
    "rtv_reports",
    "expenses",
    "shifts",
    "reports",
)

PAYMENT_METHODS = ("Cash", "Card", "Bank Transfer", "Mobile Wallet")
CENT = Decimal("0.01")


def money(value: Any, *, allow_zero: bool = True) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Amount must be a valid number") from None
    if not amount.is_finite() or amount < 0 or (not allow_zero and amount == 0):
        raise ValueError("Amount must be greater than zero" if not allow_zero else "Amount cannot be negative")
    rounded = amount.quantize(CENT, rounding=ROUND_HALF_UP)
    if amount != rounded:
        raise ValueError("Amount cannot have more than two decimal places")
    return rounded


def quantity(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Quantity must be a valid number") from None
    if not number.is_finite() or number <= 0 or number.as_tuple().exponent < -3:
        raise ValueError("Quantity must be positive and have at most three decimal places")
    return number


def round_money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def normalize_permissions(role: str, value: Any) -> dict[str, bool]:
    if role == "admin":
        return {area: True for area in ACCESS_AREAS}
    if not isinstance(value, dict):
        value = {}
    return {area: value.get(area) is True for area in ACCESS_AREAS}


def calculate_sale_totals(items: list[dict[str, Any]], amount_paid: Any) -> dict[str, Decimal | str]:
    if not items:
        raise ValueError("No items provided")
    total = Decimal(0)
    discount_total = Decimal(0)
    tax_total = Decimal(0)
    for item in items:
        qty = quantity(item["quantity"])
        price = money(item["unit_price"])
        discount = money(item.get("discount", 0))
        if discount > price:
            raise ValueError("Discount cannot exceed the unit price")
        tax_percent = Decimal(str(item.get("tax_percent", 0)))
        if not tax_percent.is_finite() or tax_percent < 0 or tax_percent > 100:
            raise ValueError("Tax percentage must be between 0 and 100")
        line_gross = qty * price
        line_discount = qty * discount
        total += line_gross
        discount_total += line_discount
        tax_total += round_money((line_gross - line_discount) * tax_percent / Decimal(100))
    total = round_money(total)
    discount_total = round_money(discount_total)
    tax_total = round_money(tax_total)
    net = round_money(total - discount_total + tax_total)
    paid = money(amount_paid)
    if paid > net:
        raise ValueError("Payment cannot exceed the sale total")
    balance = round_money(net - paid)
    status = "pending" if paid == 0 else "paid" if balance == 0 else "partial"
    return {
        "total_amount": total,
        "discount_amount": discount_total,
        "tax_amount": tax_total,
        "net_amount": net,
        "amount_paid": paid,
        "balance": balance,
        "status": status,
    }


def normalize_payments(value: Any, amount_paid: Decimal, fallback_method: str) -> list[dict[str, Any]]:
    if value is None:
        if amount_paid == 0:
            return []
        value = [{"amount": amount_paid, "method": fallback_method}]
    if not isinstance(value, list):
        raise ValueError("Payments must be an array")
    components: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Each payment must include a valid amount and method")
        method = item.get("method")
        if method not in PAYMENT_METHODS:
            raise ValueError("Select a supported payment method")
        components.append({"amount": money(item.get("amount"), allow_zero=False), "method": method})
    if sum((entry["amount"] for entry in components), Decimal(0)) != amount_paid:
        raise ValueError("Payment components must equal the amount paid")
    return components
