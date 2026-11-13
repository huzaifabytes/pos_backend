from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from psycopg import Connection, errors

from app.dependencies import TenantConnection, UserContext, require_permission
from app.domain import PAYMENT_METHODS, money, quantity, round_money

router = APIRouter()


class ApiModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class SupplierBody(ApiModel):
    name: str = Field(min_length=1, max_length=160)
    contact_person: str | None = Field(default=None, alias="contactPerson", max_length=160)
    phone: str | None = Field(default=None, max_length=80)
    email: str | None = Field(default=None, max_length=254)
    address: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=2000)
    opening_balance: Decimal = Field(default=Decimal(0), alias="openingBalance", ge=0)


class PurchaseItem(ApiModel):
    product_id: int = Field(alias="productId", gt=0)
    product_name: str | None = Field(default=None, alias="productName", max_length=200)
    quantity: Decimal = Field(gt=0)
    unit_cost: Decimal = Field(alias="unitCost", ge=0)
    unit_name: str | None = Field(default=None, alias="unitName", max_length=80)
    base_qty_per_unit: Decimal | None = Field(default=None, alias="baseQtyPerUnit", gt=0)
    variant_id: int | None = Field(default=None, alias="variantId", gt=0)


class PurchaseCreate(ApiModel):
    invoice_number: str | None = Field(default=None, alias="invoiceNumber", max_length=120)
    amount_paid: Decimal = Field(default=Decimal(0), alias="amountPaid", ge=0)
    discount_amount: Decimal = Field(default=Decimal(0), alias="discountAmount", ge=0)
    payment_method: str = Field(default="Cash", alias="paymentMethod")
    notes: str | None = Field(default=None, max_length=2000)
    items: list[PurchaseItem] = Field(min_length=1, max_length=500)


class SupplierPayment(ApiModel):
    amount_paid: Decimal = Field(alias="amountPaid", gt=0)
    payment_method: str = Field(default="Cash", alias="paymentMethod")
    notes: str | None = Field(default=None, max_length=1000)


def _supplier(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "contactPerson": row["contact_person"],
        "phone": row["phone"],
        "email": row["email"],
        "address": row["address"],
        "notes": row["notes"],
        "isActive": row["is_active"],
        "openingBalance": float(row["opening_balance"]),
        "totalPurchases": float(row.get("total_purchases", 0)),
        "totalPaid": float(row.get("total_paid", 0)),
        "balance": float(row.get("balance", row["opening_balance"])),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _purchase(connection: Connection[Any], purchase_id: int) -> dict[str, Any] | None:
    row = connection.execute(
        """
        SELECT p.*, s.name AS supplier_name
        FROM public.purchases AS p
        JOIN public.suppliers AS s ON s.id = p.supplier_id
        WHERE p.id = %s
        """,
        (purchase_id,),
    ).fetchone()
    if not row:
        return None
    items = connection.execute(
        "SELECT * FROM public.purchase_items WHERE purchase_id = %s ORDER BY id",
        (purchase_id,),
    ).fetchall()
    return {
        "id": int(row["id"]),
        "supplierId": int(row["supplier_id"]),
        "supplierName": row["supplier_name"],
        "invoiceNumber": row["invoice_number"],
        "totalAmount": float(row["total_amount"]),
        "discountAmount": float(row["discount_amount"]),
        "netAmount": float(row["net_amount"]),
        "amountPaid": float(row["amount_paid"]),
        "balance": float(row["balance"]),
        "notes": row["notes"],
        "createdAt": row["created_at"],
        "items": [
            {
                "id": int(item["id"]),
                "productId": int(item["product_id"]),
                "productName": item["product_name"],
                "quantity": float(item["quantity"]),
                "unitCost": float(item["unit_cost"]),
                "total": float(item["total"]),
                "unitName": item["unit_name"],
                "baseQtyPerUnit": float(item["base_qty_per_unit"]),
            }
            for item in items
        ],
    }


@router.get("/suppliers")
def get_suppliers(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("suppliers", "purchase")),
    active_only: bool = Query(default=True, alias="activeOnly"),
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT s.*,
          coalesce(sum(p.net_amount), 0) AS total_purchases,
          coalesce(sum(p.amount_paid), 0) AS total_paid,
          s.opening_balance + coalesce(sum(p.balance), 0) AS balance
        FROM public.suppliers AS s
        LEFT JOIN public.purchases AS p ON p.supplier_id = s.id
        WHERE (%s = FALSE OR s.is_active = TRUE)
        GROUP BY s.id
        ORDER BY s.name
        """,
        (not active_only,),
    ).fetchall()
    return [_supplier(row) for row in rows]


@router.post("/suppliers", status_code=201)
def create_supplier(
    body: SupplierBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("suppliers")),
) -> dict[str, Any]:
    row = connection.execute(
        """
        INSERT INTO public.suppliers (
          business_id, name, contact_person, phone, email, address, notes, opening_balance
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            user.business_id,
            body.name.strip(),
            body.contact_person,
            body.phone,
            body.email,
            body.address,
            body.notes,
            money(body.opening_balance),
        ),
    ).fetchone()
    return _supplier(row)


@router.patch("/suppliers/{supplier_id}")
def update_supplier(
    supplier_id: int,
    body: SupplierBody,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("suppliers")),
) -> dict[str, Any]:
    row = connection.execute(
        """
        UPDATE public.suppliers
        SET name = %s, contact_person = %s, phone = %s, email = %s, address = %s,
            notes = %s, opening_balance = %s, updated_at = now()
        WHERE id = %s
        RETURNING *
        """,
        (
            body.name.strip(), body.contact_person, body.phone, body.email, body.address,
            body.notes, money(body.opening_balance), supplier_id,
        ),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Supplier not found")
    return _supplier(row)


@router.delete("/suppliers/{supplier_id}")
def deactivate_supplier(
    supplier_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("suppliers")),
) -> dict[str, str]:
    result = connection.execute(
        "UPDATE public.suppliers SET is_active = FALSE, updated_at = now() WHERE id = %s AND is_active = TRUE",
        (supplier_id,),
    )
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Supplier not found")
    return {"message": "Supplier deactivated"}


@router.get("/suppliers/{supplier_id}/purchases")
def get_supplier_purchases(
    supplier_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("suppliers", "purchase")),
) -> list[dict[str, Any]]:
    supplier = connection.execute("SELECT id FROM public.suppliers WHERE id = %s", (supplier_id,)).fetchone()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")
    rows = connection.execute(
        "SELECT id FROM public.purchases WHERE supplier_id = %s ORDER BY created_at DESC, id DESC",
        (supplier_id,),
    ).fetchall()
    return [result for row in rows if (result := _purchase(connection, int(row["id"]))) is not None]


@router.post("/suppliers/{supplier_id}/purchases", status_code=201)
def create_purchase(
    supplier_id: int,
    body: PurchaseCreate,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("purchase", "suppliers")),
) -> dict[str, Any]:
    if body.payment_method not in PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="Select a supported payment method")
    supplier = connection.execute(
        "SELECT id FROM public.suppliers WHERE id = %s AND is_active = TRUE FOR UPDATE",
        (supplier_id,),
    ).fetchone()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    prepared: list[dict[str, Any]] = []
    total = Decimal(0)
    for submitted in body.items:
        qty = quantity(submitted.quantity)
        product = connection.execute(
            "SELECT * FROM public.products WHERE id = %s AND is_active = TRUE FOR UPDATE",
            (submitted.product_id,),
        ).fetchone()
        if not product:
            raise HTTPException(status_code=400, detail=f"Product {submitted.product_id} was not found")
        unit_name = (submitted.unit_name or str(product["purchase_unit_name"])).strip()
        unit = connection.execute(
            """
            SELECT unit_name, qty_per_unit, purchase_price_override
            FROM public.product_units
            WHERE product_id = %s AND lower(unit_name) = lower(%s)
            """,
            (submitted.product_id, unit_name),
        ).fetchone()
        if unit:
            unit_name = str(unit["unit_name"])
            base_qty = Decimal(str(unit["qty_per_unit"]))
            configured_cost = (
                Decimal(str(unit["purchase_price_override"]))
                if unit["purchase_price_override"] is not None
                else Decimal(str(product["purchase_price_per_unit"])) * base_qty
            )
        elif unit_name.casefold() == str(product["base_unit_name"]).casefold():
            base_qty = Decimal(1)
            configured_cost = Decimal(str(product["purchase_price_per_unit"]))
        elif unit_name.casefold() == str(product["purchase_unit_name"]).casefold():
            base_qty = Decimal(str(product["purchase_unit_qty"]))
            configured_cost = Decimal(str(product["purchase_price_per_unit"])) * base_qty
        else:
            raise HTTPException(status_code=400, detail="Selected purchase unit is not configured for this product")
        if submitted.base_qty_per_unit is not None and submitted.base_qty_per_unit != base_qty:
            raise HTTPException(status_code=400, detail="Purchase unit quantity does not match the configured product unit")
        cost = money(submitted.unit_cost)
        if cost != money(configured_cost) and user.role != "admin":
            raise HTTPException(status_code=403, detail="Administrator approval is required to adjust purchase cost")
        if submitted.variant_id is not None:
            variant = connection.execute(
                """
                SELECT id, purchase_price_per_unit, current_stock
                FROM public.product_variants
                WHERE id = %s AND product_id = %s AND is_active = TRUE
                FOR UPDATE
                """,
                (submitted.variant_id, submitted.product_id),
            ).fetchone()
            if not variant:
                raise HTTPException(status_code=400, detail="Selected product variant is unavailable")
            if variant["purchase_price_per_unit"] is not None:
                configured_cost = Decimal(str(variant["purchase_price_per_unit"])) * base_qty
                if cost != money(configured_cost) and user.role != "admin":
                    raise HTTPException(status_code=403, detail="Administrator approval is required to adjust purchase cost")
        prepared_line_total = round_money(qty * cost)
        total += prepared_line_total
        prepared.append({
            "product": product,
            "product_id": submitted.product_id,
            "variant_id": submitted.variant_id,
            "product_name": submitted.product_name or product["name"],
            "quantity": qty,
            "unit_cost": cost,
            "unit_name": unit_name,
            "base_qty_per_unit": base_qty,
            "line_total": prepared_line_total,
        })
    total = round_money(total)
    discount = money(body.discount_amount)
    if discount > total:
        raise HTTPException(status_code=400, detail="Discount cannot exceed the purchase total")
    net = round_money(total - discount)
    amount_paid = money(body.amount_paid)
    if amount_paid > net:
        raise HTTPException(status_code=400, detail="Payment cannot exceed the purchase total")
    balance = round_money(net - amount_paid)

    try:
        purchase = connection.execute(
            """
            INSERT INTO public.purchases (
              business_id, supplier_id, invoice_number, total_amount, discount_amount,
              net_amount, amount_paid, balance, notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                user.business_id, supplier_id, body.invoice_number, total, discount, net,
                amount_paid, balance, body.notes,
            ),
        ).fetchone()
    except errors.UniqueViolation as error:
        raise HTTPException(status_code=409, detail="Invoice number is already in use for this supplier") from error
    purchase_id = int(purchase["id"])
    for item in prepared:
        stock_delta = item["quantity"] * item["base_qty_per_unit"]
        connection.execute(
            """
            INSERT INTO public.purchase_items (
              business_id, purchase_id, product_id, variant_id, product_name, quantity,
              unit_cost, total, unit_name, base_qty_per_unit
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                user.business_id, purchase_id, item["product_id"], item["variant_id"],
                item["product_name"], item["quantity"], item["unit_cost"], item["line_total"],
                item["unit_name"], item["base_qty_per_unit"],
            ),
        )
        connection.execute(
            """
            UPDATE public.products
            SET current_stock = current_stock + %s,
                purchase_price_per_unit = %s,
                updated_at = now()
            WHERE id = %s
            """,
            (
                stock_delta,
                item["unit_cost"] / item["base_qty_per_unit"],
                item["product_id"],
            ),
        )
        if item["variant_id"] is not None:
            connection.execute(
                """
                UPDATE public.product_variants
                SET current_stock = current_stock + %s,
                    purchase_price_per_unit = %s,
                    updated_at = now()
                WHERE id = %s AND product_id = %s
                """,
                (
                    stock_delta,
                    item["unit_cost"] / item["base_qty_per_unit"],
                    item["variant_id"],
                    item["product_id"],
                ),
            )
        connection.execute(
            """
            INSERT INTO public.inventory_movements (
              business_id, product_id, variant_id, movement_type, quantity,
              reference_type, reference_id, reason, actor_user_id, actor_login_id
            ) VALUES (%s, %s, %s, 'purchase', %s, 'purchase', %s, %s, %s, %s)
            """,
            (
                user.business_id, item["product_id"], item["variant_id"], stock_delta,
                purchase_id, body.invoice_number or "Supplier purchase", user.membership_id, user.login_id,
            ),
        )
    if amount_paid > 0:
        connection.execute(
            """
            INSERT INTO public.supplier_payments (
              business_id, supplier_id, purchase_id, amount, payment_method,
              notes, actor_user_id, actor_login_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                user.business_id, supplier_id, purchase_id, amount_paid, body.payment_method,
                body.notes, user.membership_id, user.login_id,
            ),
        )
    return _purchase(connection, purchase_id) or {}


@router.get("/suppliers/{supplier_id}/invoices")
def get_supplier_invoices(
    supplier_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("suppliers", "purchase")),
) -> list[dict[str, Any]]:
    return get_supplier_purchases(supplier_id, connection, _user)


@router.patch("/suppliers/{supplier_id}/invoices/{invoice_id}/payment")
def pay_supplier_invoice(
    supplier_id: int,
    invoice_id: int,
    body: SupplierPayment,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("purchase", "suppliers")),
) -> dict[str, Any]:
    if body.payment_method not in PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="Select a supported payment method")
    amount = money(body.amount_paid, allow_zero=False)
    invoice = connection.execute(
        """
        SELECT * FROM public.purchases
        WHERE id = %s AND supplier_id = %s
        FOR UPDATE
        """,
        (invoice_id, supplier_id),
    ).fetchone()
    if not invoice:
        raise HTTPException(status_code=404, detail="Supplier invoice not found")
    if amount > Decimal(str(invoice["balance"])):
        raise HTTPException(status_code=400, detail="Payment cannot exceed the invoice balance")
    paid = Decimal(str(invoice["amount_paid"])) + amount
    balance = Decimal(str(invoice["balance"])) - amount
    connection.execute(
        "UPDATE public.purchases SET amount_paid = %s, balance = %s, updated_at = now() WHERE id = %s",
        (paid, balance, invoice_id),
    )
    connection.execute(
        """
        INSERT INTO public.supplier_payments (
          business_id, supplier_id, purchase_id, amount, payment_method,
          notes, actor_user_id, actor_login_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            user.business_id, supplier_id, invoice_id, amount, body.payment_method,
            body.notes, user.membership_id, user.login_id,
        ),
    )
    return _purchase(connection, invoice_id) or {}


@router.get("/suppliers/{supplier_id}/ledger")
def get_supplier_ledger(
    supplier_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("suppliers", "purchase", "ledger")),
) -> dict[str, Any]:
    supplier = connection.execute(
        """
        SELECT s.*,
          s.opening_balance + coalesce(sum(p.balance), 0) AS balance
        FROM public.suppliers AS s
        LEFT JOIN public.purchases AS p ON p.supplier_id = s.id
        WHERE s.id = %s
        GROUP BY s.id
        """,
        (supplier_id,),
    ).fetchone()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")
    invoices = get_supplier_purchases(supplier_id, connection, _user)
    return {
        "supplier": _supplier(supplier),
        "invoices": invoices,
        "balance": float(supplier["balance"]),
    }
