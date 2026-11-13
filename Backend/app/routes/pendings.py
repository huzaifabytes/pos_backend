from __future__ import annotations

from datetime import date
from decimal import Decimal
import re
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from psycopg.types.json import Jsonb

from app.dependencies import TenantConnection, UserContext, require_admin, require_permission
from app.domain import PAYMENT_METHODS, money, quantity, round_money
from app.routes.transactions import _configured_sale_unit

router = APIRouter()
ORDER_STATUSES = {
    "pending_confirmation", "confirmed", "processing", "partially_fulfilled",
    "ready_for_delivery", "out_for_delivery", "partially_delivered", "delivered",
    "completed", "cancelled",
}
TRANSITIONS = {
    "pending_confirmation": {"confirmed", "cancelled"},
    "confirmed": {"processing", "cancelled"},
    "processing": {"partially_fulfilled", "ready_for_delivery", "cancelled"},
    "partially_fulfilled": {"processing", "ready_for_delivery", "cancelled"},
    "ready_for_delivery": {"out_for_delivery", "cancelled"},
    "out_for_delivery": {"delivered", "partially_delivered", "ready_for_delivery"},
    "partially_delivered": {"out_for_delivery", "delivered"},
    "delivered": {"completed"},
}
ORDER_PAYMENT_METHODS = (*PAYMENT_METHODS, "Bank transfer", "Mobile payment", "Other")


class ApiModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class OrderItem(ApiModel):
    product_id: int = Field(alias="productId", gt=0)
    variant_id: int | None = Field(default=None, alias="variantId", gt=0)
    product_name: str | None = Field(default=None, alias="productName", max_length=200)
    quantity: Decimal = Field(gt=0)
    unit_price: Decimal = Field(alias="unitPrice", ge=0)
    discount: Decimal = Field(default=Decimal(0), ge=0)
    unit_name: str | None = Field(default=None, alias="unitName", max_length=80)
    base_qty_per_unit: Decimal | None = Field(default=None, alias="baseQtyPerUnit", gt=0)


class OrderBody(ApiModel):
    customer_id: int | None = Field(default=None, alias="customerId", gt=0)
    customer_name: str | None = Field(default=None, alias="customerName", max_length=160)
    customer_phone: str | None = Field(default=None, alias="customerPhone", max_length=80)
    customer_address: str | None = Field(default=None, alias="customerAddress", max_length=500)
    notes: str | None = Field(default=None, max_length=2000)
    expected_delivery_date: str | None = Field(default=None, alias="expectedDeliveryDate", max_length=10)
    assigned_user_id: int | None = Field(default=None, alias="assignedUserId", gt=0)
    delivery_address: str | None = Field(default=None, alias="deliveryAddress", max_length=500)
    delivery_contact: str | None = Field(default=None, alias="deliveryContact", max_length=100)
    items: list[OrderItem] = Field(min_length=1, max_length=500)


class OrderStatusBody(ApiModel):
    status: str
    reason: str | None = Field(default=None, max_length=500)


class PaymentBody(ApiModel):
    amount: Decimal = Field(gt=0)
    payment_method: str = Field(alias="paymentMethod")


class RefundBody(PaymentBody):
    reason: str = Field(min_length=1, max_length=300)


class ReservationSetting(ApiModel):
    enabled: bool


class CancelBody(ApiModel):
    reason: str | None = Field(default=None, max_length=500)


def _validate_date(value: str | None) -> str | None:
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise HTTPException(status_code=400, detail="Expected delivery date must use YYYY-MM-DD format")
    try:
        from datetime import date
        date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Expected delivery date is invalid") from error
    return value


def _validate_assignee(connection: Any, user_id: int | None) -> None:
    if user_id is not None and not connection.execute(
        "SELECT id FROM public.memberships WHERE id = %s AND is_active = TRUE",
        (user_id,),
    ).fetchone():
        raise HTTPException(status_code=400, detail="Assigned employee is unavailable")


def _audit(connection: Any, user: UserContext, action: str, order_id: int, details: dict[str, Any]) -> None:
    connection.execute(
        """
        INSERT INTO public.audit_events (business_id, actor_user_id, actor_login_id, action, entity_type, entity_id, details)
        VALUES (%s, %s, %s, %s, 'pending_order', %s, %s)
        """,
        (user.business_id, user.membership_id, user.login_id, action, order_id, Jsonb(details)),
    )


def _order(connection: Any, order_id: int) -> dict[str, Any] | None:
    order = connection.execute(
        "SELECT * FROM public.pending_orders WHERE id = %s",
        (order_id,),
    ).fetchone()
    if not order:
        return None
    items = connection.execute(
        "SELECT * FROM public.pending_order_items WHERE pending_order_id = %s ORDER BY id",
        (order_id,),
    ).fetchall()
    line_ids = [int(item["id"]) for item in items]
    variants = {}
    if any(item["variant_id"] is not None for item in items):
        variant_ids = [int(item["variant_id"]) for item in items if item["variant_id"] is not None]
        variants = {
            int(row["id"]): row for row in connection.execute(
                "SELECT id, size_label, color, style, sku, barcode FROM public.product_variants WHERE id = ANY(%s)",
                (variant_ids,),
            ).fetchall()
        }
    payment_rows = connection.execute(
        """
        SELECT p.*, coalesce(sum(r.amount), 0) AS refund_total
        FROM public.pending_order_payments AS p
        LEFT JOIN public.pending_order_payment_refunds AS r ON r.order_payment_id = p.id
        WHERE p.pending_order_id = %s
        GROUP BY p.id ORDER BY p.id
        """,
        (order_id,),
    ).fetchall()
    refunds = connection.execute(
        """
        SELECT r.id, r.order_payment_id, r.amount, r.payment_method, r.reason,
               r.actor_login_snapshot, r.created_at
        FROM public.pending_order_payment_refunds AS r
        JOIN public.pending_order_payments AS p ON p.id = r.order_payment_id
        WHERE p.pending_order_id = %s ORDER BY r.id
        """,
        (order_id,),
    ).fetchall()
    fulfilled_rows = connection.execute(
        """
        SELECT pending_order_item_id, sum(quantity) AS quantity
        FROM public.pending_order_fulfillment_items
        WHERE pending_order_item_id = ANY(%s)
        GROUP BY pending_order_item_id
        """,
        (line_ids or [0],),
    ).fetchall()
    fulfilled = {int(row["pending_order_item_id"]): Decimal(str(row["quantity"])) for row in fulfilled_rows}
    sales_paid = connection.execute(
        """
        SELECT coalesce(sum(s.amount_paid), 0) AS amount
        FROM public.pending_order_fulfillments AS f
        JOIN public.sales AS s ON s.id = f.sale_id
        WHERE f.pending_order_id = %s
        """,
        (order_id,),
    ).fetchone()["amount"]
    advance_unapplied = sum(
        (Decimal(str(p["amount"])) - Decimal(str(p["applied_amount"])) - Decimal(str(p["refunded_amount"])) for p in payment_rows),
        Decimal(0),
    )
    paid = Decimal(str(sales_paid)) + advance_unapplied
    fulfillments = connection.execute(
        """
        SELECT f.*, s.receipt_number
        FROM public.pending_order_fulfillments AS f
        JOIN public.sales AS s ON s.id = f.sale_id
        WHERE f.pending_order_id = %s ORDER BY f.id
        """,
        (order_id,),
    ).fetchall()
    fulfillment_ids = [int(f["id"]) for f in fulfillments]
    fulfillment_lines: dict[int, list[dict[str, Any]]] = {}
    if fulfillment_ids:
        lines = connection.execute(
            """
            SELECT fi.fulfillment_id, fi.pending_order_item_id, fi.quantity,
                   poi.product_name, poi.unit_name, poi.base_qty_per_unit
            FROM public.pending_order_fulfillment_items AS fi
            JOIN public.pending_order_items AS poi ON poi.id = fi.pending_order_item_id
            WHERE fi.fulfillment_id = ANY(%s) ORDER BY fi.id
            """,
            (fulfillment_ids,),
        ).fetchall()
        for line in lines:
            fulfillment_lines.setdefault(int(line["fulfillment_id"]), []).append({
                "orderItemId": int(line["pending_order_item_id"]),
                "quantity": float(line["quantity"]),
                "productName": line["product_name"],
                "unitName": line["unit_name"],
                "baseQtyPerUnit": float(line["base_qty_per_unit"]),
            })
    net = Decimal(str(order["net_amount"]))
    return {
        "id": int(order["id"]),
        "orderNumber": order["order_number"] or f"ORD-{int(order['id']):06d}",
        "status": order["status"],
        "expectedDeliveryDate": order["expected_delivery_date"],
        "assignedUserId": order["assigned_user_id"],
        "deliveryAddress": order["delivery_address"],
        "deliveryContact": order["delivery_contact"],
        "createdByUserId": order["created_by_user_id"],
        "customerId": order["customer_id"],
        "customerName": order["customer_name"],
        "customerPhone": order["customer_phone"],
        "customerAddress": order["customer_address"],
        "totalAmount": float(order["total_amount"]),
        "discountAmount": float(order["discount_amount"]),
        "taxAmount": float(order["tax_amount"]),
        "netAmount": float(net),
        "notes": order["notes"],
        "createdAt": order["created_at"],
        "updatedAt": order["updated_at"],
        "items": [
            {
                "id": int(item["id"]),
                "productId": int(item["product_id"]),
                "productName": item["product_name"],
                "variantId": item["variant_id"],
                "variant": (
                    {
                        "size": variants[int(item["variant_id"])]["size_label"],
                        "color": variants[int(item["variant_id"])]["color"],
                        "style": variants[int(item["variant_id"])]["style"],
                        "sku": variants[int(item["variant_id"])]["sku"],
                        "barcode": variants[int(item["variant_id"])]["barcode"],
                    }
                    if item["variant_id"] is not None and int(item["variant_id"]) in variants else None
                ),
                "quantity": float(item["quantity"]),
                "unitPrice": float(item["unit_price"]),
                "discount": float(item["discount"]),
                "taxPercent": float(item["tax_percent"]),
                "taxAmount": float(item["tax_amount"]),
                "total": float(item["total"]),
                "fulfilledQuantity": float(fulfilled.get(int(item["id"]), Decimal(0))),
                "remainingQuantity": float(max(
                    Decimal(0),
                    Decimal(str(item["quantity"])) - fulfilled.get(int(item["id"]), Decimal(0)),
                )),
                "returnedQty": 0,
                "unitName": item["unit_name"],
                "baseQtyPerUnit": float(item["base_qty_per_unit"]),
            }
            for item in items
        ],
        "amountPaid": float(paid),
        "balanceDue": float(max(Decimal(0), net - paid)),
        "paymentStatus": "paid" if net <= paid else "partial" if paid > 0 else "unpaid",
        "advancePayments": [
            {
                "id": int(p["id"]),
                "amount": float(p["amount"]),
                "appliedAmount": float(p["applied_amount"]),
                "refundedAmount": float(p["refunded_amount"]),
                "remainingAmount": float(Decimal(str(p["amount"])) - Decimal(str(p["applied_amount"])) - Decimal(str(p["refunded_amount"]))),
                "paymentMethod": p["payment_method"],
                "receivedByUserId": int(p["actor_user_id"]),
                "receivedBy": p["actor_login_snapshot"],
                "createdAt": p["created_at"],
            }
            for p in payment_rows
        ],
        "paymentRefunds": [
            {
                "id": int(r["id"]), "orderPaymentId": int(r["order_payment_id"]),
                "amount": float(r["amount"]), "paymentMethod": r["payment_method"],
                "reason": r["reason"], "refundedBy": r["actor_login_snapshot"],
                "createdAt": r["created_at"],
            }
            for r in refunds
        ],
        "fulfillments": [
            {
                "id": int(f["id"]), "saleId": int(f["sale_id"]),
                "receiptNumber": f["receipt_number"], "challanNumber": f["challan_number"],
                "deliveryStatus": f["delivery_status"], "deliveryAddress": f["delivery_address"],
                "deliveryContact": f["delivery_contact"], "deliveryPerson": f["delivery_person"],
                "expectedDeliveryDate": f["expected_delivery_date"], "deliveredAt": f["delivered_at"],
                "receivedBy": f["received_by"], "notes": f["notes"], "createdAt": f["created_at"],
                "items": fulfillment_lines.get(int(f["id"]), []),
            }
            for f in fulfillments
        ],
    }


def _prepare_items(connection: Any, items: list[OrderItem], role: str) -> tuple[list[dict[str, Any]], dict[str, Decimal]]:
    prepared = []
    gross = Decimal(0)
    discounts = Decimal(0)
    tax = Decimal(0)
    for submitted in items:
        qty = quantity(submitted.quantity)
        product = connection.execute(
            "SELECT * FROM public.products WHERE id = %s AND is_active = TRUE",
            (submitted.product_id,),
        ).fetchone()
        if not product:
            raise HTTPException(status_code=400, detail=f"Product {submitted.product_id} was not found")
        unit_name, base_qty, price = _configured_sale_unit(
            connection, product, submitted.unit_name, submitted.base_qty_per_unit,
        )
        variant = None
        if submitted.variant_id is not None:
            variant = connection.execute(
                """
                SELECT id, sale_price_per_unit FROM public.product_variants
                WHERE id = %s AND product_id = %s AND is_active = TRUE
                """,
                (submitted.variant_id, submitted.product_id),
            ).fetchone()
            if not variant:
                raise HTTPException(status_code=400, detail="Selected product variant was not found")
            if variant["sale_price_per_unit"] is not None:
                price = money(Decimal(str(variant["sale_price_per_unit"])) * base_qty)
        discount = money(submitted.discount)
        if submitted.unit_price != price:
            raise HTTPException(status_code=409, detail="The configured product price changed; reload the order before saving")
        if discount > price:
            raise HTTPException(status_code=400, detail="Discount cannot exceed the configured selling price")
        if discount > 0 and role != "admin":
            raise HTTPException(status_code=403, detail="Administrator approval is required to apply a discount")
        tax_percent = Decimal(str(product["tax_percent"]))
        line_tax = round_money((price - discount) * qty * tax_percent / Decimal(100))
        line_total = round_money((price - discount) * qty + line_tax)
        gross += price * qty
        discounts += discount * qty
        tax += line_tax
        prepared.append({
            "product_id": submitted.product_id,
            "variant_id": submitted.variant_id,
            "product_name": submitted.product_name or product["name"],
            "quantity": qty,
            "unit_price": price,
            "discount": discount,
            "tax_percent": tax_percent,
            "tax_amount": line_tax,
            "total": line_total,
            "unit_name": unit_name,
            "base_qty_per_unit": base_qty,
        })
    return prepared, {
        "total": round_money(gross),
        "discount": round_money(discounts),
        "tax": round_money(tax),
        "net": round_money(gross - discounts + tax),
    }


def _write_order_items(connection: Any, business_id: str, order_id: int, rows: list[dict[str, Any]]) -> None:
    for item in rows:
        connection.execute(
            """
            INSERT INTO public.pending_order_items (
              business_id, pending_order_id, product_id, variant_id, product_name, quantity,
              unit_price, discount, tax_percent, tax_amount, total, unit_name, base_qty_per_unit
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                business_id, order_id, item["product_id"], item["variant_id"], item["product_name"],
                item["quantity"], item["unit_price"], item["discount"], item["tax_percent"],
                item["tax_amount"], item["total"], item["unit_name"], item["base_qty_per_unit"],
            ),
        )


@router.get("/pendings/dashboard")
def pending_dashboard(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("pendings", "dashboard")),
) -> dict[str, dict[str, float | int]]:
    rows = connection.execute(
        """
        SELECT status, count(*) AS order_count, coalesce(sum(net_amount), 0) AS order_total
        FROM public.pending_orders GROUP BY status
        """
    ).fetchall()
    return {
        str(row["status"]): {"count": int(row["order_count"]), "amount": float(row["order_total"])}
        for row in rows
    }


@router.get("/pendings")
def list_pendings(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("pendings", "ledger", "dashboard")),
    status: str | None = None,
    customer_id: int | None = Query(default=None, alias="customerId", gt=0),
) -> list[dict[str, Any]]:
    if status and status not in ORDER_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid order status")
    filters: list[str] = []
    parameters: list[Any] = []
    if status:
        filters.append("status = %s")
        parameters.append(status)
    else:
        filters.append("status NOT IN ('completed', 'cancelled')")
    if customer_id is not None:
        filters.append("customer_id = %s")
        parameters.append(customer_id)
    rows = connection.execute(
        f"SELECT id FROM public.pending_orders WHERE {' AND '.join(filters)} ORDER BY created_at DESC LIMIT 500",
        parameters,
    ).fetchall()
    return [result for row in rows if (result := _order(connection, int(row["id"]))) is not None]


@router.get("/pendings/history")
def pending_history(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("pendings", "ledger", "dashboard")),
    status: str | None = None,
    customer_id: int | None = Query(default=None, alias="customerId", gt=0),
    from_date: str | None = Query(default=None, alias="from", max_length=10),
    to_date: str | None = Query(default=None, alias="to", max_length=10),
) -> list[dict[str, Any]]:
    if status and status not in ORDER_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid order status")
    parsed_dates = []
    for value in (from_date, to_date):
        if value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise HTTPException(status_code=400, detail="Invalid order date filter")
        try:
            parsed_dates.append(date.fromisoformat(value) if value else None)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid order date filter") from error
    start_date, end_date = parsed_dates
    if start_date and end_date and start_date > end_date:
        raise HTTPException(status_code=400, detail="Start date cannot be later than end date")
    filters: list[str] = []
    parameters: list[Any] = []
    if status:
        filters.append("status = %s")
        parameters.append(status)
    if customer_id is not None:
        filters.append("customer_id = %s")
        parameters.append(customer_id)
    if start_date:
        filters.append("created_at::date >= %s")
        parameters.append(start_date)
    if end_date:
        filters.append("created_at::date <= %s")
        parameters.append(end_date)
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    rows = connection.execute(
        f"SELECT id FROM public.pending_orders {where} ORDER BY created_at DESC LIMIT 500",
        parameters,
    ).fetchall()
    return [result for row in rows if (result := _order(connection, int(row["id"]))) is not None]


@router.patch("/pendings/settings/reservations")
def set_reservations(
    body: ReservationSetting,
    connection: TenantConnection,
    user: UserContext = Depends(require_admin()),
) -> dict[str, bool]:
    connection.execute(
        """
        INSERT INTO public.order_management_settings (business_id, stock_reservations_enabled)
        VALUES (%s, %s)
        ON CONFLICT (business_id) DO UPDATE SET stock_reservations_enabled = EXCLUDED.stock_reservations_enabled
        """,
        (user.business_id, body.enabled),
    )
    return {"enabled": body.enabled}


@router.post("/pendings", status_code=201)
def create_pending(
    body: OrderBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("pendings")),
) -> dict[str, Any]:
    delivery_date = _validate_date(body.expected_delivery_date)
    _validate_assignee(connection, body.assigned_user_id)
    if body.customer_id is not None:
        customer = connection.execute(
            "SELECT name, phone, address FROM public.customers WHERE id = %s",
            (body.customer_id,),
        ).fetchone()
        if not customer:
            raise HTTPException(status_code=400, detail="Selected customer was not found")
        customer_name, phone, address = customer["name"], customer["phone"], customer["address"]
    else:
        customer_name, phone, address = body.customer_name, body.customer_phone, body.customer_address
    rows, totals = _prepare_items(connection, body.items, user.role)
    order = connection.execute(
        """
        INSERT INTO public.pending_orders (
          business_id, customer_id, customer_name, customer_phone, customer_address,
          total_amount, discount_amount, tax_amount, net_amount, notes,
          expected_delivery_date, assigned_user_id, delivery_address, delivery_contact,
          created_by_user_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            user.business_id, body.customer_id, customer_name, phone, address,
            totals["total"], totals["discount"], totals["tax"], totals["net"],
            body.notes, delivery_date, body.assigned_user_id, body.delivery_address,
            body.delivery_contact, user.membership_id,
        ),
    ).fetchone()
    order_id = int(order["id"])
    order_number = f"ORD-{order_id:06d}"
    connection.execute(
        "UPDATE public.pending_orders SET order_number = %s WHERE id = %s",
        (order_number, order_id),
    )
    _write_order_items(connection, user.business_id, order_id, rows)
    _audit(connection, user, "ORDER_CREATED_PENDING", order_id, {"orderNumber": order_number, "itemCount": len(rows)})
    return _order(connection, order_id) or {}


@router.get("/pendings/{order_id}")
def get_pending(
    order_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("pendings", "ledger")),
) -> dict[str, Any]:
    order = _order(connection, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Pending order not found")
    return order


@router.put("/pendings/{order_id}")
def update_pending(
    order_id: int,
    body: OrderBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("pendings")),
) -> dict[str, Any]:
    current = connection.execute(
        "SELECT status FROM public.pending_orders WHERE id = %s FOR UPDATE",
        (order_id,),
    ).fetchone()
    if not current:
        raise HTTPException(status_code=404, detail="Pending order not found")
    if current["status"] != "pending_confirmation":
        raise HTTPException(status_code=409, detail="Only unconfirmed pending orders can be edited")
    fulfillment = connection.execute(
        "SELECT 1 FROM public.pending_order_fulfillments WHERE pending_order_id = %s LIMIT 1",
        (order_id,),
    ).fetchone()
    if fulfillment:
        raise HTTPException(status_code=409, detail="Fulfilled orders cannot be edited")
    delivery_date = _validate_date(body.expected_delivery_date)
    _validate_assignee(connection, body.assigned_user_id)
    if body.customer_id is not None:
        customer = connection.execute(
            "SELECT name, phone, address FROM public.customers WHERE id = %s",
            (body.customer_id,),
        ).fetchone()
        if not customer:
            raise HTTPException(status_code=400, detail="Selected customer was not found")
        customer_name, phone, address = customer["name"], customer["phone"], customer["address"]
    else:
        customer_name, phone, address = body.customer_name, body.customer_phone, body.customer_address
    rows, totals = _prepare_items(connection, body.items, user.role)
    connection.execute("DELETE FROM public.pending_order_items WHERE pending_order_id = %s", (order_id,))
    _write_order_items(connection, user.business_id, order_id, rows)
    connection.execute(
        """
        UPDATE public.pending_orders
        SET customer_id = %s, customer_name = %s, customer_phone = %s, customer_address = %s,
            total_amount = %s, discount_amount = %s, tax_amount = %s, net_amount = %s,
            notes = %s, expected_delivery_date = %s, assigned_user_id = %s,
            delivery_address = %s, delivery_contact = %s, updated_at = now()
        WHERE id = %s
        """,
        (
            body.customer_id, customer_name, phone, address, totals["total"],
            totals["discount"], totals["tax"], totals["net"], body.notes,
            delivery_date, body.assigned_user_id, body.delivery_address,
            body.delivery_contact, order_id,
        ),
    )
    _audit(connection, user, "ORDER_UPDATED_PENDING", order_id, {"itemCount": len(rows)})
    return _order(connection, order_id) or {}


@router.patch("/pendings/{order_id}/status")
def update_pending_status(
    order_id: int,
    body: OrderStatusBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("pendings")),
) -> dict[str, Any]:
    order = connection.execute(
        "SELECT status FROM public.pending_orders WHERE id = %s FOR UPDATE",
        (order_id,),
    ).fetchone()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if body.status not in ORDER_STATUSES or body.status not in TRANSITIONS.get(order["status"], set()):
        raise HTTPException(status_code=409, detail=f"Order cannot transition from {order['status']} to {body.status}")
    if body.status == "cancelled":
        if not body.reason or not body.reason.strip():
            raise HTTPException(status_code=400, detail="A cancellation reason is required")
        refundable = connection.execute(
            """
            SELECT coalesce(sum(amount - applied_amount - refunded_amount), 0) AS amount
            FROM public.pending_order_payments WHERE pending_order_id = %s
            """,
            (order_id,),
        ).fetchone()["amount"]
        if Decimal(str(refundable)) > 0:
            raise HTTPException(status_code=409, detail="Refund unapplied advances before cancelling this order")
        connection.execute("DELETE FROM public.pending_order_reservations WHERE pending_order_id = %s", (order_id,))
    connection.execute(
        "UPDATE public.pending_orders SET status = %s, updated_at = now() WHERE id = %s",
        (body.status, order_id),
    )
    _audit(connection, user, "ORDER_STATUS_CHANGED", order_id, {
        "previousStatus": order["status"], "newStatus": body.status, "reason": body.reason,
    })
    return _order(connection, order_id) or {}


@router.delete("/pendings/{order_id}")
def cancel_pending(
    order_id: int,
    body: CancelBody | None,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("pendings")),
) -> dict[str, Any]:
    order = connection.execute(
        "SELECT status FROM public.pending_orders WHERE id = %s FOR UPDATE",
        (order_id,),
    ).fetchone()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order["status"] in ("completed", "cancelled"):
        raise HTTPException(status_code=409, detail=f"A {order['status']} order cannot be cancelled")
    refundable = connection.execute(
        """
        SELECT coalesce(sum(amount - applied_amount - refunded_amount), 0) AS amount
        FROM public.pending_order_payments WHERE pending_order_id = %s
        """,
        (order_id,),
    ).fetchone()["amount"]
    if Decimal(str(refundable)) > 0:
        raise HTTPException(status_code=409, detail="Refund unapplied advances before cancelling this order")
    reason = body.reason.strip() if body and body.reason and body.reason.strip() else "Cancelled from the order management screen"
    connection.execute("DELETE FROM public.pending_order_reservations WHERE pending_order_id = %s", (order_id,))
    connection.execute(
        "UPDATE public.pending_orders SET status = 'cancelled', updated_at = now() WHERE id = %s",
        (order_id,),
    )
    _audit(connection, user, "ORDER_CANCELLED", order_id, {"previousStatus": order["status"], "reason": reason})
    return {"message": "Order cancelled", "order": _order(connection, order_id)}


@router.post("/pendings/{order_id}/payments", status_code=201)
def add_pending_payment(
    order_id: int,
    body: PaymentBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("pendings")),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    if not idempotency_key or not re.fullmatch(r"[\w-]{8,120}", idempotency_key):
        raise HTTPException(status_code=400, detail="A valid idempotency key is required")
    if body.payment_method not in ORDER_PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="Select a valid payment method")
    amount = money(body.amount, allow_zero=False)
    order = connection.execute(
        "SELECT net_amount, status FROM public.pending_orders WHERE id = %s FOR UPDATE",
        (order_id,),
    ).fetchone()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order["status"] in ("cancelled", "completed"):
        raise HTTPException(status_code=409, detail=f"A {order['status']} order cannot receive a payment")
    prior = connection.execute(
        "SELECT id, pending_order_id FROM public.pending_order_payments WHERE idempotency_key = %s",
        (idempotency_key,),
    ).fetchone()
    if prior:
        if int(prior["pending_order_id"]) != order_id:
            raise HTTPException(status_code=409, detail="This Idempotency-Key was already used for another order")
        return _order(connection, order_id) or {}
    paid = connection.execute(
        """
        SELECT
          coalesce((SELECT sum(s.amount_paid) FROM public.pending_order_fulfillments f
                    JOIN public.sales s ON s.id = f.sale_id WHERE f.pending_order_id = %s), 0)
          + coalesce((SELECT sum(p.amount - p.applied_amount - p.refunded_amount)
                      FROM public.pending_order_payments p WHERE p.pending_order_id = %s), 0) AS amount
        """,
        (order_id, order_id),
    ).fetchone()["amount"]
    if amount > Decimal(str(order["net_amount"])) - Decimal(str(paid)):
        raise HTTPException(status_code=400, detail="Advance payment cannot exceed the order's remaining balance")
    connection.execute(
        """
        INSERT INTO public.pending_order_payments (
          business_id, pending_order_id, amount, payment_method, actor_user_id,
          actor_login_snapshot, idempotency_key
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (user.business_id, order_id, amount, body.payment_method, user.membership_id, user.login_id, idempotency_key),
    )
    _audit(connection, user, "ORDER_ADVANCE_PAYMENT_RECORDED", order_id, {"amount": str(amount), "method": body.payment_method})
    return _order(connection, order_id) or {}


@router.post("/pendings/{order_id}/payments/{payment_id}/refund", status_code=201)
def refund_pending_payment(
    order_id: int,
    payment_id: int,
    body: RefundBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("pendings")),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    if not idempotency_key or not re.fullmatch(r"[\w-]{8,120}", idempotency_key):
        raise HTTPException(status_code=400, detail="A valid idempotency key is required")
    if body.payment_method not in ORDER_PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="Select a valid payment method")
    payment = connection.execute(
        """
        SELECT id, amount, applied_amount, refunded_amount
        FROM public.pending_order_payments
        WHERE id = %s AND pending_order_id = %s FOR UPDATE
        """,
        (payment_id, order_id),
    ).fetchone()
    if not payment:
        raise HTTPException(status_code=404, detail="Order advance payment not found")
    prior_refund = connection.execute(
        """
        SELECT r.id, p.pending_order_id
        FROM public.pending_order_payment_refunds AS r
        JOIN public.pending_order_payments AS p ON p.id = r.order_payment_id
        WHERE r.idempotency_key = %s
        """,
        (idempotency_key,),
    ).fetchone()
    if prior_refund:
        if int(prior_refund["pending_order_id"]) != order_id:
            raise HTTPException(status_code=409, detail="This Idempotency-Key was already used for another order")
        return _order(connection, order_id) or {}
    amount = money(body.amount, allow_zero=False)
    refundable = Decimal(str(payment["amount"])) - Decimal(str(payment["applied_amount"])) - Decimal(str(payment["refunded_amount"]))
    if amount > refundable:
        raise HTTPException(status_code=400, detail="Refund amount exceeds this advance's unapplied balance")
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=400, detail="A refund reason is required")
    connection.execute(
        """
        INSERT INTO public.pending_order_payment_refunds (
          business_id, order_payment_id, amount, payment_method, reason,
          actor_user_id, actor_login_snapshot, idempotency_key
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (user.business_id, payment_id, amount, body.payment_method, reason, user.membership_id, user.login_id, idempotency_key),
    )
    connection.execute(
        "UPDATE public.pending_order_payments SET refunded_amount = refunded_amount + %s WHERE id = %s",
        (amount, payment_id),
    )
    _audit(connection, user, "ORDER_ADVANCE_REFUNDED", order_id, {"paymentId": payment_id, "amount": str(amount), "reason": reason})
    return _order(connection, order_id) or {}


@router.post("/pendings/{order_id}/reserve")
def reserve_pending_stock(
    order_id: int,
    connection: TenantConnection,
    user: UserContext = Depends(require_admin()),
) -> dict[str, Any]:
    config = connection.execute(
        "SELECT stock_reservations_enabled FROM public.order_management_settings",
    ).fetchone()
    if not config or not config["stock_reservations_enabled"]:
        raise HTTPException(status_code=409, detail="Stock reservations are disabled")
    order = connection.execute(
        "SELECT status FROM public.pending_orders WHERE id = %s FOR UPDATE",
        (order_id,),
    ).fetchone()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order["status"] not in ("confirmed", "processing", "partially_fulfilled"):
        raise HTTPException(status_code=409, detail="Confirm or start processing the order before reserving stock")
    lines = connection.execute(
        """
        SELECT id, product_id, variant_id, quantity, fulfilled_quantity, base_qty_per_unit
        FROM public.pending_order_items WHERE pending_order_id = %s FOR UPDATE
        """,
        (order_id,),
    ).fetchall()
    connection.execute("DELETE FROM public.pending_order_reservations WHERE pending_order_id = %s", (order_id,))
    for line in lines:
        remaining = Decimal(str(line["quantity"])) - Decimal(str(line["fulfilled_quantity"]))
        if remaining <= 0:
            continue
        required = remaining * Decimal(str(line["base_qty_per_unit"]))
        if line["variant_id"] is None:
            stock = connection.execute(
                """
                SELECT p.current_stock - coalesce(r.quantity, 0) AS available
                FROM public.products p
                LEFT JOIN (
                  SELECT sum(quantity_base) AS quantity FROM public.pending_order_reservations
                  WHERE product_id = %s AND variant_id IS NULL
                ) r ON TRUE WHERE p.id = %s FOR UPDATE OF p
                """,
                (line["product_id"], line["product_id"]),
            ).fetchone()
        else:
            stock = connection.execute(
                """
                SELECT v.current_stock - coalesce(r.quantity, 0) AS available
                FROM public.product_variants v
                LEFT JOIN (
                  SELECT sum(quantity_base) AS quantity FROM public.pending_order_reservations
                  WHERE product_id = %s AND variant_id = %s
                ) r ON TRUE WHERE v.id = %s AND v.product_id = %s AND v.is_active FOR UPDATE OF v
                """,
                (line["product_id"], line["variant_id"], line["variant_id"], line["product_id"]),
            ).fetchone()
        if not stock or Decimal(str(stock["available"])) < required:
            raise HTTPException(status_code=409, detail="Insufficient available stock to reserve the remaining order quantities")
        connection.execute(
            """
            INSERT INTO public.pending_order_reservations (
              business_id, pending_order_id, pending_order_item_id, product_id, variant_id, quantity_base
            ) VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (user.business_id, order_id, line["id"], line["product_id"], line["variant_id"], required),
        )
    _audit(connection, user, "ORDER_STOCK_RESERVED", order_id, {"reservationCount": len(lines)})
    return _order(connection, order_id) or {}


@router.delete("/pendings/{order_id}/reserve")
def release_pending_stock(
    order_id: int,
    connection: TenantConnection,
    user: UserContext = Depends(require_admin()),
) -> dict[str, Any]:
    exists = connection.execute("SELECT id FROM public.pending_orders WHERE id = %s", (order_id,)).fetchone()
    if not exists:
        raise HTTPException(status_code=404, detail="Order not found")
    result = connection.execute("DELETE FROM public.pending_order_reservations WHERE pending_order_id = %s", (order_id,))
    _audit(connection, user, "ORDER_STOCK_RESERVATION_RELEASED", order_id, {"releasedLines": result.rowcount})
    return {"order": _order(connection, order_id), "releasedLines": result.rowcount}
