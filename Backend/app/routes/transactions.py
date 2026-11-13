from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from psycopg import Connection, errors

from app.dependencies import TenantConnection, UserContext, require_permission
from app.domain import PAYMENT_METHODS, calculate_sale_totals, money, normalize_payments, quantity, round_money

router = APIRouter()


class ApiModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class SaleItem(ApiModel):
    product_id: int = Field(alias="productId", gt=0)
    variant_id: int | None = Field(default=None, alias="variantId", gt=0)
    product_name: str | None = Field(default=None, alias="productName", max_length=200)
    quantity: Decimal = Field(gt=0)
    unit_price: Decimal = Field(alias="unitPrice", ge=0)
    discount: Decimal = Field(default=Decimal(0), ge=0)
    unit_name: str | None = Field(default=None, alias="unitName", max_length=80)
    base_qty_per_unit: Decimal | None = Field(default=None, alias="baseQtyPerUnit", gt=0)


class SaleCreate(ApiModel):
    customer_id: int | None = Field(default=None, alias="customerId", gt=0)
    customer_name: str | None = Field(default=None, alias="customerName", max_length=160)
    customer_phone: str | None = Field(default=None, alias="customerPhone", max_length=80)
    customer_address: str | None = Field(default=None, alias="customerAddress", max_length=500)
    amount_paid: Decimal = Field(default=Decimal(0), alias="amountPaid", ge=0)
    payments: list[dict[str, Any]] | None = None
    payment_method: str = Field(default="Cash", alias="paymentMethod")
    notes: str | None = Field(default=None, max_length=2000)
    items: list[SaleItem] = Field(min_length=1, max_length=500)


class PaymentRequest(ApiModel):
    amount_paid: Decimal = Field(alias="amountPaid", gt=0)
    payment_method: str = Field(default="Cash", alias="paymentMethod")
    notes: str | None = Field(default=None, max_length=1000)
    reversal_of_payment_id: int | None = Field(default=None, alias="reversalOfPaymentId", gt=0)


class CustomerBody(ApiModel):
    name: str = Field(min_length=1, max_length=160)
    phone: str | None = Field(default=None, max_length=80)
    address: str | None = Field(default=None, max_length=500)


class ReturnItem(ApiModel):
    item_id: int = Field(alias="itemId", gt=0)
    return_qty: Decimal = Field(alias="returnQty", gt=0)


class ReturnRequest(ApiModel):
    items: list[ReturnItem] = Field(min_length=1, max_length=500)
    reason: str | None = Field(default=None, max_length=500)


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _sale_payload(connection: Connection[Any], sale_id: int) -> dict[str, Any] | None:
    sale = connection.execute(
        "SELECT * FROM public.sales WHERE id = %s",
        (sale_id,),
    ).fetchone()
    if not sale:
        return None
    items = connection.execute(
        "SELECT * FROM public.sale_items WHERE sale_id = %s ORDER BY id",
        (sale_id,),
    ).fetchall()
    payments = connection.execute(
        """
        SELECT id, sale_id, amount, payment_method, notes, transaction_type,
               reverses_payment_id, actor_user_id, actor_login_id, created_at
        FROM public.sale_payments
        WHERE sale_id = %s
        ORDER BY created_at DESC, id DESC
        """,
        (sale_id,),
    ).fetchall()
    return {
        "id": int(sale["id"]),
        "receiptNumber": sale["receipt_number"],
        "customerId": sale["customer_id"],
        "customerName": sale["customer_name"],
        "customerPhone": sale["customer_phone"],
        "customerAddress": sale["customer_address"],
        "totalAmount": float(sale["total_amount"]),
        "discountAmount": float(sale["discount_amount"]),
        "taxAmount": float(sale["tax_amount"]),
        "netAmount": float(sale["net_amount"]),
        "amountPaid": float(sale["amount_paid"]),
        "balance": float(sale["balance"]),
        "status": sale["status"],
        "notes": sale["notes"],
        "actorUserId": sale["actor_user_id"],
        "actorLoginId": sale["actor_login_id"],
        "createdAt": sale["created_at"],
        "updatedAt": sale["updated_at"],
        "items": [
            {
                "id": int(item["id"]),
                "productId": int(item["product_id"]),
                "variantId": int(item["variant_id"]) if item["variant_id"] is not None else None,
                "productName": item["product_name"],
                "quantity": float(item["quantity"]),
                "unitPrice": float(item["unit_price"]),
                "originalUnitPrice": float(item["original_unit_price"]),
                "priceAdjustment": float(item["price_adjustment"]),
                "discount": float(item["discount"]),
                "taxPercent": float(item["tax_percent"]),
                "taxAmount": float(item["tax_amount"]),
                "total": float(item["total"]),
                "unitCost": float(item["unit_cost"]) if item["unit_cost"] is not None else None,
                "returnedQty": float(item["returned_qty"]),
                "unitName": item["unit_name"],
                "baseQtyPerUnit": float(item["base_qty_per_unit"]),
                "baseUnitName": item["base_unit_name"],
            }
            for item in items
        ],
        "paymentHistory": [
            {
                "id": int(payment["id"]),
                "saleId": int(payment["sale_id"]),
                "amount": float(payment["amount"]),
                "paymentMethod": payment["payment_method"],
                "notes": payment["notes"],
                "transactionType": payment["transaction_type"],
                "reversesPaymentId": payment["reverses_payment_id"],
                "receivedByUserId": payment["actor_user_id"],
                "receivedBy": payment["actor_login_id"],
                "createdAt": payment["created_at"],
            }
            for payment in payments
        ],
    }


def _configured_sale_unit(
    connection: Connection[Any],
    product: dict[str, Any],
    requested_name: str | None,
    requested_quantity: Decimal | None,
) -> tuple[str, Decimal, Decimal]:
    unit_name = (requested_name or str(product["sale_unit_name"])).strip()
    unit = connection.execute(
        """
        SELECT unit_name, qty_per_unit, sale_price_override
        FROM public.product_units
        WHERE product_id = %s AND lower(unit_name) = lower(%s)
        """,
        (product["id"], unit_name),
    ).fetchone()
    if unit:
        name = str(unit["unit_name"])
        base_quantity = _decimal(unit["qty_per_unit"])
        price = (
            _decimal(unit["sale_price_override"])
            if unit["sale_price_override"] is not None
            else _decimal(product["sale_price_per_unit"]) * base_quantity
        )
    elif unit_name.casefold() == str(product["base_unit_name"]).casefold():
        name, base_quantity, price = str(product["base_unit_name"]), Decimal(1), _decimal(product["sale_price_per_unit"])
    elif unit_name.casefold() == str(product["sale_unit_name"]).casefold():
        name = str(product["sale_unit_name"])
        base_quantity = _decimal(product["sale_unit_qty"])
        price = _decimal(product["sale_price_per_unit"]) * base_quantity
    else:
        raise ValueError("Selected sale unit is not configured for this product")
    if requested_quantity is not None and _decimal(requested_quantity) != base_quantity:
        raise ValueError("Sale unit quantity does not match the configured product unit")
    return name, base_quantity, money(price)


def _status(amount_paid: Decimal, balance: Decimal) -> str:
    if amount_paid <= 0:
        return "pending"
    return "paid" if balance <= 0 else "partial"


@router.post("/sales", status_code=201)
def create_sale(
    body: SaleCreate,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("sales")),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    if idempotency_key is not None and (
        len(idempotency_key) < 8
        or len(idempotency_key) > 128
        or not all(char.isalnum() or char in "-_." for char in idempotency_key)
    ):
        raise HTTPException(status_code=400, detail="Idempotency-Key must be 8-128 safe characters")

    canonical_body = body.model_dump(mode="json", by_alias=True)
    request_hash = hashlib.sha256(
        json.dumps(canonical_body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if idempotency_key:
        connection.execute(
            """
            INSERT INTO public.idempotency_keys (
              business_id, actor_user_id, idempotency_key, operation, request_hash
            )
            VALUES (%s, %s, %s, 'sale.create', %s)
            ON CONFLICT DO NOTHING
            """,
            (user.business_id, user.membership_id, idempotency_key, request_hash),
        )
        prior = connection.execute(
            """
            SELECT request_hash, response_body
            FROM public.idempotency_keys
            WHERE actor_user_id = %s AND idempotency_key = %s AND operation = 'sale.create'
            FOR UPDATE
            """,
            (user.membership_id, idempotency_key),
        ).fetchone()
        if prior["request_hash"] != request_hash:
            raise HTTPException(status_code=409, detail="This Idempotency-Key was already used with a different request")
        if prior["response_body"] is not None:
            return prior["response_body"]

    customer_name = body.customer_name
    customer_phone = body.customer_phone
    customer_address = body.customer_address
    if body.customer_id is not None:
        customer = connection.execute(
            "SELECT name, phone, address FROM public.customers WHERE id = %s",
            (body.customer_id,),
        ).fetchone()
        if not customer:
            raise HTTPException(status_code=400, detail="Selected customer was not found")
        customer_name, customer_phone, customer_address = customer["name"], customer["phone"], customer["address"]

    prepared_items: list[dict[str, Any]] = []
    for submitted in body.items:
        qty = quantity(submitted.quantity)
        product = connection.execute(
            "SELECT * FROM public.products WHERE id = %s AND is_active = TRUE FOR UPDATE",
            (submitted.product_id,),
        ).fetchone()
        if not product:
            raise HTTPException(status_code=400, detail=f"Product {submitted.product_id} was not found")
        unit_name, base_qty, configured_price = _configured_sale_unit(
            connection, product, submitted.unit_name, submitted.base_qty_per_unit
        )
        variant = None
        if submitted.variant_id is not None:
            variant = connection.execute(
                """
                SELECT id, sale_price_per_unit, purchase_price_per_unit, current_stock
                FROM public.product_variants
                WHERE id = %s AND product_id = %s AND is_active = TRUE
                FOR UPDATE
                """,
                (submitted.variant_id, submitted.product_id),
            ).fetchone()
            if not variant:
                raise HTTPException(status_code=400, detail="Selected product variant was not found")
            variant_price = variant["sale_price_per_unit"]
            if variant_price is not None:
                configured_price = money(_decimal(variant_price) * base_qty)
        submitted_price = money(submitted.unit_price)
        if submitted_price != configured_price and user.role != "admin":
            raise HTTPException(status_code=403, detail="Administrator approval is required to adjust a selling price")
        if submitted.discount > 0 and user.role != "admin":
            raise HTTPException(status_code=403, detail="Administrator approval is required to apply a discount")
        discount = money(submitted.discount)
        if discount > submitted_price:
            raise HTTPException(status_code=400, detail="Discount cannot exceed the final selling price")
        prepared_items.append({
            "product": product,
            "variant": variant,
            "variant_id": submitted.variant_id,
            "product_id": submitted.product_id,
            "product_name": submitted.product_name or product["name"],
            "quantity": qty,
            "unit_price": submitted_price,
            "original_unit_price": configured_price,
            "price_adjustment": round_money(submitted_price - configured_price),
            "discount": discount,
            "tax_percent": _decimal(product["tax_percent"]),
            "unit_name": unit_name,
            "base_qty_per_unit": base_qty,
        })

    paid = money(body.amount_paid)
    totals = calculate_sale_totals(prepared_items, paid)
    try:
        payment_parts = normalize_payments(body.payments, paid, body.payment_method)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    counter = connection.execute(
        """
        INSERT INTO public.receipt_counters (business_id, counter)
        VALUES (%s, 1)
        ON CONFLICT (business_id) DO UPDATE
          SET counter = public.receipt_counters.counter + 1
        RETURNING counter
        """,
        (user.business_id,),
    ).fetchone()["counter"]
    receipt_number = f"RCP-{int(counter):04d}"
    sale = connection.execute(
        """
        INSERT INTO public.sales (
          business_id, receipt_number, customer_id, customer_name, customer_phone,
          customer_address, total_amount, discount_amount, tax_amount, net_amount,
          amount_paid, balance, status, notes, actor_user_id, actor_login_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            user.business_id,
            receipt_number,
            body.customer_id,
            customer_name,
            customer_phone,
            customer_address,
            totals["total_amount"],
            totals["discount_amount"],
            totals["tax_amount"],
            totals["net_amount"],
            totals["amount_paid"],
            totals["balance"],
            totals["status"],
            body.notes,
            user.membership_id,
            user.login_id,
        ),
    ).fetchone()
    sale_id = int(sale["id"])

    for item in prepared_items:
        product = item["product"]
        stock_delta = item["quantity"] * item["base_qty_per_unit"]
        if item["variant_id"] is not None:
            stock = connection.execute(
                """
                UPDATE public.product_variants
                SET current_stock = current_stock - %s, updated_at = now()
                WHERE id = %s AND product_id = %s AND current_stock >= %s
                RETURNING id
                """,
                (stock_delta, item["variant_id"], item["product_id"], stock_delta),
            ).fetchone()
            if stock:
                total_stock = connection.execute(
                    """
                    UPDATE public.products
                    SET current_stock = current_stock - %s, updated_at = now()
                    WHERE id = %s AND current_stock >= %s
                    RETURNING id
                    """,
                    (stock_delta, item["product_id"], stock_delta),
                ).fetchone()
                if not total_stock:
                    raise HTTPException(status_code=409, detail=f"Insufficient stock for {item['product_name']}")
        else:
            stock = connection.execute(
                """
                UPDATE public.products
                SET current_stock = current_stock - %s, updated_at = now()
                WHERE id = %s AND current_stock >= %s
                RETURNING id
                """,
                (stock_delta, item["product_id"], stock_delta),
            ).fetchone()
        if not stock:
            raise HTTPException(status_code=409, detail=f"Insufficient stock for {item['product_name']}")
        line_gross = item["quantity"] * item["unit_price"]
        line_discount = item["quantity"] * item["discount"]
        line_tax = round_money((line_gross - line_discount) * item["tax_percent"] / Decimal(100))
        line_total = round_money(line_gross - line_discount + line_tax)
        variant_cost = item["variant"]["purchase_price_per_unit"] if item["variant"] else None
        unit_cost = _decimal(variant_cost if variant_cost is not None else product["purchase_price_per_unit"]) * item["base_qty_per_unit"]
        connection.execute(
            """
            INSERT INTO public.sale_items (
              business_id, sale_id, product_id, variant_id, product_name, quantity, unit_price,
              original_unit_price, price_adjustment, discount, tax_percent, tax_amount,
              total, unit_cost, unit_name, base_qty_per_unit, base_unit_name
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                user.business_id,
                sale_id,
                item["product_id"],
                item["variant_id"],
                item["product_name"],
                item["quantity"],
                item["unit_price"],
                item["original_unit_price"],
                item["price_adjustment"],
                item["discount"],
                item["tax_percent"],
                line_tax,
                line_total,
                unit_cost,
                item["unit_name"],
                item["base_qty_per_unit"],
                product["base_unit_name"],
            ),
        )
        connection.execute(
            """
            INSERT INTO public.inventory_movements (
              business_id, product_id, variant_id, movement_type, quantity, reference_type,
              reference_id, reason, actor_user_id, actor_login_id
            ) VALUES (%s, %s, %s, 'sale', %s, 'sale', %s, %s, %s, %s)
            """,
            (
                user.business_id,
                item["product_id"],
                item["variant_id"],
                -stock_delta,
                sale_id,
                receipt_number,
                user.membership_id,
                user.login_id,
            ),
        )
    for payment in payment_parts:
        connection.execute(
            """
            INSERT INTO public.sale_payments (
              business_id, sale_id, actor_user_id, actor_login_id,
              amount, payment_method, notes
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                user.business_id,
                sale_id,
                user.membership_id,
                user.login_id,
                payment["amount"],
                payment["method"],
                body.notes,
            ),
        )
    result = _sale_payload(connection, sale_id)
    if result is None:
        raise RuntimeError("New sale could not be read after insert")
    if idempotency_key:
        connection.execute(
            """
            UPDATE public.idempotency_keys SET response_body = %s
            WHERE actor_user_id = %s AND idempotency_key = %s AND operation = 'sale.create'
            """,
            (json.dumps(result), user.membership_id, idempotency_key),
        )
    return result


@router.get("/sales/{sale_id}")
def get_sale(
    sale_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("sales", "history", "ledger")),
) -> dict[str, Any]:
    result = _sale_payload(connection, sale_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Sale not found")
    return result


@router.get("/history")
def get_history(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("history", "ledger")),
    sale_id: int | None = Query(default=None, alias="saleId", gt=0),
    receipt_number: str | None = Query(default=None, alias="receiptNumber", max_length=80),
    customer_name: str | None = Query(default=None, alias="customerName", max_length=160),
    customer_id: int | None = Query(default=None, alias="customerId", gt=0),
    from_date: str | None = Query(default=None, alias="from", max_length=10),
    to_date: str | None = Query(default=None, alias="to", max_length=10),
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[dict[str, Any]]:
    conditions = ["(%s IS NULL OR s.id = %s)", "(%s IS NULL OR s.receipt_number ILIKE %s)", "(%s IS NULL OR s.customer_name ILIKE %s)", "(%s IS NULL OR s.customer_id = %s)", "(%s IS NULL OR s.created_at::date >= %s::date)", "(%s IS NULL OR s.created_at::date <= %s::date)"]
    parameters: list[Any] = [
        sale_id, sale_id,
        receipt_number, f"%{receipt_number}%" if receipt_number else None,
        customer_name, f"%{customer_name}%" if customer_name else None,
        customer_id, customer_id,
        from_date, from_date,
        to_date, to_date,
        limit,
    ]
    rows = connection.execute(
        f"""
        SELECT s.id
        FROM public.sales AS s
        WHERE {" AND ".join(conditions)}
        ORDER BY s.created_at DESC, s.id DESC
        LIMIT %s
        """,
        parameters,
    ).fetchall()
    return [result for row in rows if (result := _sale_payload(connection, int(row["id"]))) is not None]


@router.post("/history/{sale_id}/payment")
def add_sale_payment(
    sale_id: int,
    body: PaymentRequest,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("history", "ledger")),
) -> dict[str, Any]:
    amount = money(body.amount_paid, allow_zero=False)
    if body.payment_method not in PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="Select a supported payment method")
    sale = connection.execute(
        "SELECT * FROM public.sales WHERE id = %s FOR UPDATE",
        (sale_id,),
    ).fetchone()
    if not sale:
        raise HTTPException(status_code=404, detail="Sale not found")
    if body.reversal_of_payment_id is not None:
        payment = connection.execute(
            """
            SELECT id, amount, payment_method
            FROM public.sale_payments
            WHERE id = %s AND sale_id = %s AND transaction_type = 'payment'
            FOR UPDATE
            """,
            (body.reversal_of_payment_id, sale_id),
        ).fetchone()
        if not payment:
            raise HTTPException(status_code=404, detail="Payment not found for this sale")
        reversed_amount = connection.execute(
            """
            SELECT coalesce(sum(amount), 0) AS amount
            FROM public.sale_payments
            WHERE reverses_payment_id = %s AND transaction_type = 'reversal'
            """,
            (body.reversal_of_payment_id,),
        ).fetchone()["amount"]
        available = _decimal(payment["amount"]) - _decimal(reversed_amount)
        if amount > available or amount > _decimal(sale["amount_paid"]):
            raise HTTPException(status_code=400, detail="Reversal cannot exceed the remaining payment amount")
        updated_paid = _decimal(sale["amount_paid"]) - amount
        updated_balance = round_money(_decimal(sale["net_amount"]) - updated_paid)
        updated_status = "partial_return" if sale["status"] == "partial_return" else _status(updated_paid, updated_balance)
        connection.execute(
            """
            UPDATE public.sales
            SET amount_paid = %s, balance = %s, status = %s, updated_at = now()
            WHERE id = %s
            """,
            (updated_paid, updated_balance, updated_status, sale_id),
        )
        connection.execute(
            """
            INSERT INTO public.sale_payments (
              business_id, sale_id, actor_user_id, actor_login_id, amount,
              payment_method, notes, transaction_type, reverses_payment_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'reversal', %s)
            """,
            (
                user.business_id, sale_id, user.membership_id, user.login_id,
                amount, payment["payment_method"], body.notes, payment["id"],
            ),
        )
        return _sale_payload(connection, sale_id) or {}
    if sale["status"] == "returned":
        raise HTTPException(status_code=400, detail="Cannot update payment for returned sale")
    updated_paid = _decimal(sale["amount_paid"]) + amount
    if updated_paid > _decimal(sale["net_amount"]):
        raise HTTPException(status_code=400, detail="Payment cannot exceed the sale balance")
    updated_balance = round_money(_decimal(sale["net_amount"]) - updated_paid)
    updated_status = "partial_return" if sale["status"] == "partial_return" else _status(updated_paid, updated_balance)
    connection.execute(
        """
        UPDATE public.sales
        SET amount_paid = %s, balance = %s, status = %s, notes = COALESCE(%s, notes), updated_at = now()
        WHERE id = %s
        """,
        (updated_paid, updated_balance, updated_status, body.notes, sale_id),
    )
    connection.execute(
        """
        INSERT INTO public.sale_payments (
          business_id, sale_id, actor_user_id, actor_login_id, amount, payment_method, notes
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (user.business_id, sale_id, user.membership_id, user.login_id, amount, body.payment_method, body.notes),
    )
    return _sale_payload(connection, sale_id) or {}


@router.post("/sales/{sale_id}/return")
def return_sale(
    sale_id: int,
    body: ReturnRequest,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("history")),
) -> dict[str, Any]:
    sale = connection.execute(
        "SELECT * FROM public.sales WHERE id = %s FOR UPDATE",
        (sale_id,),
    ).fetchone()
    if not sale:
        raise HTTPException(status_code=404, detail="Sale not found")
    if sale["status"] == "returned":
        raise HTTPException(status_code=400, detail="Sale already fully returned")
    items = connection.execute(
        "SELECT * FROM public.sale_items WHERE sale_id = %s ORDER BY id FOR UPDATE",
        (sale_id,),
    ).fetchall()
    item_by_id = {int(item["id"]): item for item in items}
    return_total = Decimal(0)
    to_return: list[tuple[dict[str, Any], Decimal, Decimal]] = []
    for requested in body.items:
        item = item_by_id.get(requested.item_id)
        if not item:
            raise HTTPException(status_code=400, detail=f"Item {requested.item_id} not found in this sale")
        return_qty = quantity(requested.return_qty)
        remaining = _decimal(item["quantity"]) - _decimal(item["returned_qty"])
        if return_qty > remaining:
            raise HTTPException(status_code=400, detail=f"Invalid return quantity for {item['product_name']}. Max returnable: {remaining}")
        unit_net = _decimal(item["unit_price"]) - _decimal(item["discount"])
        tax_per_unit = _decimal(item["tax_amount"]) / _decimal(item["quantity"])
        amount = round_money((unit_net + tax_per_unit) * return_qty)
        return_total += amount
        to_return.append((item, return_qty, amount))

    new_net = max(Decimal(0), _decimal(sale["net_amount"]) - round_money(return_total))
    old_paid = _decimal(sale["amount_paid"])
    new_paid = min(old_paid, new_net)
    refund_amount = round_money(old_paid - new_paid)
    for item, return_qty, amount in to_return:
        connection.execute(
            "UPDATE public.sale_items SET returned_qty = returned_qty + %s WHERE id = %s",
            (return_qty, item["id"]),
        )
        base_qty = _decimal(item["base_qty_per_unit"])
        restored = return_qty * base_qty
        if item["variant_id"] is not None:
            connection.execute(
                """
                UPDATE public.product_variants SET current_stock = current_stock + %s, updated_at = now()
                WHERE id = %s AND product_id = %s
                """,
                (restored, item["variant_id"], item["product_id"]),
            )
            connection.execute(
                "UPDATE public.products SET current_stock = current_stock + %s, updated_at = now() WHERE id = %s",
                (restored, item["product_id"]),
            )
        else:
            connection.execute(
                """
                UPDATE public.products SET current_stock = current_stock + %s, updated_at = now()
                WHERE id = %s
                """,
                (restored, item["product_id"]),
            )
        connection.execute(
            """
            INSERT INTO public.inventory_movements (
              business_id, product_id, variant_id, movement_type, quantity, reference_type,
              reference_id, reason, actor_user_id, actor_login_id
            ) VALUES (%s, %s, %s, 'sale_return', %s, 'sale', %s, %s, %s, %s)
            """,
            (
                user.business_id,
                item["product_id"],
                item["variant_id"],
                restored,
                sale_id,
                body.reason or "Sale return",
                user.membership_id,
                user.login_id,
            ),
        )
    if refund_amount > 0:
        payments = connection.execute(
            """
            SELECT p.id, p.amount, p.payment_method,
              COALESCE(sum(r.amount), 0) AS reversed_amount
            FROM public.sale_payments AS p
            LEFT JOIN public.sale_payments AS r
              ON r.reverses_payment_id = p.id AND r.transaction_type = 'reversal'
            WHERE p.sale_id = %s AND p.transaction_type = 'payment'
            GROUP BY p.id
            ORDER BY p.id DESC
            """,
            (sale_id,),
        ).fetchall()
        remaining_refund = refund_amount
        for payment in payments:
            available = _decimal(payment["amount"]) - _decimal(payment["reversed_amount"])
            reversal = min(available, remaining_refund)
            if reversal <= 0:
                continue
            connection.execute(
                """
                INSERT INTO public.sale_payments (
                  business_id, sale_id, actor_user_id, actor_login_id, amount,
                  payment_method, notes, transaction_type, reverses_payment_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'reversal', %s)
                """,
                (
                    user.business_id,
                    sale_id,
                    user.membership_id,
                    user.login_id,
                    reversal,
                    payment["payment_method"],
                    body.reason or "Sale return",
                    payment["id"],
                ),
            )
            remaining_refund -= reversal
            if remaining_refund == 0:
                break
        if remaining_refund > 0:
            raise HTTPException(status_code=409, detail="Could not reconcile the sale balance with its payment history")

    returned_rows = connection.execute(
        "SELECT quantity, returned_qty FROM public.sale_items WHERE sale_id = %s",
        (sale_id,),
    ).fetchall()
    all_returned = bool(returned_rows) and all(_decimal(row["returned_qty"]) >= _decimal(row["quantity"]) for row in returned_rows)
    any_returned = any(_decimal(row["returned_qty"]) > 0 for row in returned_rows)
    balance = round_money(max(Decimal(0), new_net - new_paid))
    status = "returned" if all_returned else "partial_return" if any_returned else _status(new_paid, balance)
    connection.execute(
        """
        UPDATE public.sales
        SET net_amount = %s, amount_paid = %s, balance = %s, status = %s, updated_at = now()
        WHERE id = %s
        """,
        (new_net, new_paid, balance, status, sale_id),
    )
    return _sale_payload(connection, sale_id) or {}


@router.get("/customers")
def get_customers(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("sales", "ledger")),
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT c.id, c.name, c.phone, c.address,
          count(s.id) FILTER (WHERE s.status <> 'returned') AS sales_count,
          coalesce(sum(s.net_amount) FILTER (WHERE s.status <> 'returned'), 0) AS total_purchases,
          coalesce(sum(s.amount_paid) FILTER (WHERE s.status <> 'returned'), 0) AS total_paid,
          coalesce(sum(s.balance) FILTER (WHERE s.status <> 'returned'), 0) AS balance,
          max(s.created_at) AS last_purchase_date
        FROM public.customers AS c
        LEFT JOIN public.sales AS s ON s.customer_id = c.id
        GROUP BY c.id
        ORDER BY balance DESC, total_purchases DESC
        """
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "customerName": row["name"],
            "customerPhone": row["phone"],
            "customerAddress": row["address"],
            "salesCount": int(row["sales_count"]),
            "totalPurchases": float(row["total_purchases"]),
            "totalPaid": float(row["total_paid"]),
            "balance": float(row["balance"]),
            "lastPurchaseDate": row["last_purchase_date"],
        }
        for row in rows
    ]


@router.post("/customers", status_code=201)
def create_customer(
    body: CustomerBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("sales", "ledger")),
) -> dict[str, Any]:
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Customer name is required")
    row = connection.execute(
        """
        INSERT INTO public.customers (business_id, name, phone, address)
        VALUES (%s, %s, %s, %s)
        RETURNING id, name, phone, address, created_at, updated_at
        """,
        (user.business_id, name, body.phone, body.address),
    ).fetchone()
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "customerName": row["name"],
        "phone": row["phone"],
        "customerPhone": row["phone"],
        "address": row["address"],
        "customerAddress": row["address"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


@router.put("/customers/{customer_id}")
def update_customer(
    customer_id: int,
    body: CustomerBody,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("sales", "ledger")),
) -> dict[str, Any]:
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Customer name is required")
    row = connection.execute(
        """
        UPDATE public.customers
        SET name = %s, phone = %s, address = %s, updated_at = now()
        WHERE id = %s
        RETURNING id, name, phone, address, created_at, updated_at
        """,
        (name, body.phone, body.address, customer_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Customer not found")
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "customerName": row["name"],
        "phone": row["phone"],
        "customerPhone": row["phone"],
        "address": row["address"],
        "customerAddress": row["address"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


@router.get("/customers/purchase-history")
def customer_purchase_history(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("sales", "ledger")),
    customer_id: int = Query(alias="customerId", gt=0),
    product_id: int = Query(alias="productId", gt=0),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    total = int(connection.execute(
        """
        SELECT count(*) AS count
        FROM public.sale_items AS si
        JOIN public.sales AS s ON s.id = si.sale_id
        WHERE s.customer_id = %s AND si.product_id = %s
        """,
        (customer_id, product_id),
    ).fetchone()["count"])
    rows = connection.execute(
        """
        SELECT s.id AS sale_id, si.id AS sale_item_id, s.receipt_number,
               s.created_at, si.product_name, si.quantity, si.unit_price,
               si.original_unit_price, si.discount, si.total
        FROM public.sale_items AS si
        JOIN public.sales AS s ON s.id = si.sale_id
        WHERE s.customer_id = %s AND si.product_id = %s
        ORDER BY s.created_at DESC, s.id DESC, si.id DESC
        LIMIT %s OFFSET %s
        """,
        (customer_id, product_id, limit, offset),
    ).fetchall()
    return {
        "items": [
            {
                "saleId": int(row["sale_id"]),
                "saleItemId": int(row["sale_item_id"]),
                "receiptNumber": row["receipt_number"],
                "createdAt": row["created_at"],
                "productName": row["product_name"],
                "quantity": float(row["quantity"]),
                "unitPrice": float(row["unit_price"]),
                "originalUnitPrice": float(row["original_unit_price"]),
                "discount": float(row["discount"]),
                "total": float(row["total"]),
            }
            for row in rows
        ],
        "total": total,
        "hasMore": offset + len(rows) < total,
    }
