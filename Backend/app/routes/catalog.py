from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from psycopg import errors
from psycopg.types.json import Jsonb

from app.dependencies import CurrentUser, TenantConnection, UserContext, require_permission
from app.domain import money, quantity

router = APIRouter()

UNIT_CATEGORIES = {
    "quantity": ("Quantity / Count", {"piece": 1, "dozen": 12, "pair": 2, "set": 1, "unit": 1}),
    "weight": ("Weight", {"milligram": 1, "gram": 1000, "kilogram": 1000000, "ton": 1000000000}),
    "length": ("Length", {"millimeter": 1, "centimeter": 10, "meter": 1000, "kilometer": 1000000, "foot": 304.8, "inch": 25.4, "yard": 914.4}),
    "volume": ("Volume", {"milliliter": 1, "liter": 1000}),
    "packaging": ("Packaging", {"box": 1, "carton": 1, "pack": 1, "packet": 1, "bag": 1, "bundle": 1, "roll": 1, "bottle": 1, "dozen pack": 1}),
}


def _quantity_value(value: Decimal, *, allow_zero: bool = False) -> Decimal:
    if (
        not value.is_finite()
        or value < 0
        or (not allow_zero and value == 0)
        or value.as_tuple().exponent < -3
    ):
        raise ValueError("Quantity must be positive with at most three decimal places")
    return value


def _percentage_value(value: Decimal) -> Decimal:
    if not value.is_finite() or value < 0 or value > 100 or value.as_tuple().exponent < -3:
        raise ValueError("Tax percentage must be between zero and 100 with at most three decimal places")
    return value


class ApiModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class CategoryBody(ApiModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)


class ProductCreate(ApiModel):
    name: str = Field(min_length=1, max_length=200)
    category_id: int = Field(alias="categoryId", gt=0)
    outer_unit_name: str = Field(default="Piece", alias="outerUnitName", min_length=1, max_length=80)
    outer_unit_qty: Decimal = Field(default=Decimal(0), alias="outerUnitQty", ge=0)
    product_qty_per_outer: Decimal = Field(default=Decimal(1), alias="productQtyPerOuter", gt=0)
    unit_category: str = Field(default="quantity", alias="unitCategory", min_length=1, max_length=40)
    base_unit_name: str = Field(default="Piece", alias="baseUnitName", min_length=1, max_length=80)
    purchase_unit_name: str = Field(default="Piece", alias="purchaseUnitName", min_length=1, max_length=80)
    purchase_unit_qty: Decimal = Field(default=Decimal(1), alias="purchaseUnitQty", gt=0)
    sale_unit_name: str = Field(default="Piece", alias="saleUnitName", min_length=1, max_length=80)
    sale_unit_qty: Decimal = Field(default=Decimal(1), alias="saleUnitQty", gt=0)
    purchase_price_per_unit: Decimal = Field(default=Decimal(0), alias="purchasePricePerUnit", ge=0)
    sale_price_per_unit: Decimal = Field(default=Decimal(0), alias="salePricePerUnit", ge=0)
    tax_percent: Decimal = Field(default=Decimal(0), alias="taxPercent", ge=0, le=100)
    current_stock: Decimal | None = Field(default=None, alias="currentStock", ge=0)
    low_stock_threshold: Decimal = Field(default=Decimal(0), alias="lowStockThreshold", ge=0)
    barcode: str | None = Field(default=None, max_length=120)


class ProductUpdate(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    category_id: int | None = Field(default=None, alias="categoryId", gt=0)
    outer_unit_name: str | None = Field(default=None, alias="outerUnitName", min_length=1, max_length=80)
    outer_unit_qty: Decimal | None = Field(default=None, alias="outerUnitQty", ge=0)
    product_qty_per_outer: Decimal | None = Field(default=None, alias="productQtyPerOuter", gt=0)
    unit_category: str | None = Field(default=None, alias="unitCategory", min_length=1, max_length=40)
    base_unit_name: str | None = Field(default=None, alias="baseUnitName", min_length=1, max_length=80)
    purchase_unit_name: str | None = Field(default=None, alias="purchaseUnitName", min_length=1, max_length=80)
    purchase_unit_qty: Decimal | None = Field(default=None, alias="purchaseUnitQty", gt=0)
    sale_unit_name: str | None = Field(default=None, alias="saleUnitName", min_length=1, max_length=80)
    sale_unit_qty: Decimal | None = Field(default=None, alias="saleUnitQty", gt=0)
    purchase_price_per_unit: Decimal | None = Field(default=None, alias="purchasePricePerUnit", ge=0)
    sale_price_per_unit: Decimal | None = Field(default=None, alias="salePricePerUnit", ge=0)
    tax_percent: Decimal | None = Field(default=None, alias="taxPercent", ge=0, le=100)
    current_stock: Decimal | None = Field(default=None, alias="currentStock", ge=0)
    low_stock_threshold: Decimal | None = Field(default=None, alias="lowStockThreshold", ge=0)
    barcode: str | None = Field(default=None, max_length=120)
    stock_adjustment_reason: str | None = Field(default=None, alias="stockAdjustmentReason", max_length=500)


class VariantCreate(ApiModel):
    sku: str | None = Field(default=None, max_length=100)
    barcode: str | None = Field(default=None, max_length=120)
    size: str | None = Field(default=None, max_length=100)
    color: str | None = Field(default=None, max_length=100)
    style: str | None = Field(default=None, max_length=100)
    attributes: dict[str, Any] = Field(default_factory=dict)
    purchase_price_per_unit: Decimal | None = Field(default=None, alias="purchasePricePerUnit", ge=0)
    sale_price_per_unit: Decimal | None = Field(default=None, alias="salePricePerUnit", ge=0)
    low_stock_threshold: Decimal = Field(default=Decimal(0), alias="lowStockThreshold", ge=0)
    opening_stock: Decimal = Field(default=Decimal(0), alias="openingStock", ge=0)


class VariantUpdate(ApiModel):
    sku: str | None = Field(default=None, max_length=100)
    barcode: str | None = Field(default=None, max_length=120)
    size: str | None = Field(default=None, max_length=100)
    color: str | None = Field(default=None, max_length=100)
    style: str | None = Field(default=None, max_length=100)
    attributes: dict[str, Any] | None = None
    purchase_price_per_unit: Decimal | None = Field(default=None, alias="purchasePricePerUnit", ge=0)
    sale_price_per_unit: Decimal | None = Field(default=None, alias="salePricePerUnit", ge=0)
    low_stock_threshold: Decimal | None = Field(default=None, alias="lowStockThreshold", ge=0)
    is_active: bool | None = Field(default=None, alias="isActive")


class VariantAdjustment(ApiModel):
    quantity_delta: Decimal = Field(alias="quantityDelta", ne=0)
    reason: str = Field(min_length=1, max_length=500)


def _variant(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "productId": int(row["product_id"]),
        "sku": row["sku"],
        "barcode": row["barcode"],
        "size": row["size_label"],
        "color": row["color"],
        "style": row["style"],
        "attributes": row["attributes"] or {},
        "purchasePricePerUnit": float(row["purchase_price_per_unit"]) if row["purchase_price_per_unit"] is not None else None,
        "salePricePerUnit": float(row["sale_price_per_unit"]) if row["sale_price_per_unit"] is not None else None,
        "currentStock": float(row["current_stock"]),
        "lowStockThreshold": float(row["low_stock_threshold"]),
        "isActive": bool(row["is_active"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _product(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "categoryId": int(row["category_id"]),
        "categoryName": row.get("category_name"),
        "outerUnitName": row["outer_unit_name"],
        "outerUnitQty": float(row["outer_unit_qty"]),
        "productQtyPerOuter": float(row["product_qty_per_outer"]),
        "unitCategory": row["unit_category"],
        "baseUnitName": row["base_unit_name"],
        "purchaseUnitName": row["purchase_unit_name"],
        "purchaseUnitQty": float(row["purchase_unit_qty"]),
        "saleUnitName": row["sale_unit_name"],
        "saleUnitQty": float(row["sale_unit_qty"]),
        "purchasePricePerUnit": float(row["purchase_price_per_unit"]),
        "salePricePerUnit": float(row["sale_price_per_unit"]),
        "taxPercent": float(row["tax_percent"]),
        "currentStock": float(row["current_stock"]),
        "lowStockThreshold": float(row["low_stock_threshold"]),
        "barcode": row["barcode"],
        "variantCount": int(row.get("variant_count", 0)),
        "batchTracked": False,
        "expiryTracking": False,
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _category(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "createdAt": row["created_at"],
        "productCount": int(row.get("product_count", 0)),
    }


@router.get("/categories")
def get_categories(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("categories", "purchase", "stock")),
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT c.id, c.name, c.description, c.created_at, count(p.id) AS product_count
        FROM public.categories AS c
        LEFT JOIN public.products AS p ON p.business_id = c.business_id AND p.category_id = c.id
        GROUP BY c.id
        ORDER BY c.name
        """
    ).fetchall()
    return [_category(row) for row in rows]


@router.get("/products/unit-options")
def get_unit_options(
    _user: UserContext = Depends(require_permission("stock", "purchase")),
) -> dict[str, Any]:
    categories = [
        {
            "value": key,
            "label": label,
            "units": [
                {
                    "value": unit,
                    "label": "Metric Ton" if unit == "ton" else unit.title(),
                    "baseFactor": factor,
                }
                for unit, factor in units.items()
            ],
        }
        for key, (label, units) in UNIT_CATEGORIES.items()
    ]
    return {"categories": categories}


@router.post("/categories", status_code=201)
def create_category(
    body: CategoryBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("categories")),
) -> dict[str, Any]:
    try:
        row = connection.execute(
            """
            INSERT INTO public.categories (business_id, name, description)
            VALUES (%s, %s, %s)
            RETURNING id, name, description, created_at
            """,
            (user.business_id, body.name.strip(), body.description),
        ).fetchone()
    except errors.UniqueViolation as error:
        raise HTTPException(status_code=409, detail="A category with this name already exists") from error
    return _category(row)


@router.put("/categories/{category_id}")
def update_category(
    category_id: int,
    body: CategoryBody,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("categories")),
) -> dict[str, Any]:
    row = connection.execute(
        """
        UPDATE public.categories SET name = %s, description = %s
        WHERE id = %s RETURNING id, name, description, created_at
        """,
        (body.name.strip(), body.description, category_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Category not found")
    return _category(row)


@router.delete("/categories/{category_id}")
def delete_category(
    category_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("categories")),
) -> dict[str, str]:
    try:
        result = connection.execute(
            "DELETE FROM public.categories WHERE id = %s",
            (category_id,),
        )
    except errors.ForeignKeyViolation as error:
        raise HTTPException(status_code=409, detail="Category is still used by products") from error
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Category not found")
    return {"message": "Category deleted"}


@router.get("/products")
def get_products(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("stock", "purchase", "sales", "pendings", "dashboard")),
    category_id: int | None = Query(default=None, alias="categoryId", gt=0),
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT p.*, c.name AS category_name,
               (SELECT count(*) FROM public.product_variants v WHERE v.product_id = p.id) AS variant_count
        FROM public.products AS p
        LEFT JOIN public.categories AS c
          ON c.business_id = p.business_id AND c.id = p.category_id
        WHERE (%s IS NULL OR p.category_id = %s)
          AND p.is_active = TRUE
        ORDER BY c.name, p.name
        """,
        (category_id, category_id),
    ).fetchall()
    return [_product(row) for row in rows]


@router.get("/products/by-barcode/{barcode}")
def get_product_by_barcode(
    barcode: str,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("stock", "purchase", "sales", "pendings")),
) -> dict[str, Any]:
    variant = connection.execute(
        """
        SELECT v.*
        FROM public.product_variants AS v
        WHERE v.barcode = %s AND v.is_active = TRUE
        """,
        (barcode,),
    ).fetchone()
    if variant:
        product = connection.execute(
            """
            SELECT p.*, c.name AS category_name,
                   (SELECT count(*) FROM public.product_variants v WHERE v.product_id = p.id) AS variant_count
            FROM public.products AS p
            LEFT JOIN public.categories AS c ON c.business_id = p.business_id AND c.id = p.category_id
            WHERE p.id = %s AND p.is_active = TRUE
            """,
            (variant["product_id"],),
        ).fetchone()
        if product:
            return {**_product(product), "variant": _variant(variant)}
    row = connection.execute(
        """
        SELECT p.*, c.name AS category_name,
               (SELECT count(*) FROM public.product_variants v WHERE v.product_id = p.id) AS variant_count
        FROM public.products AS p
        LEFT JOIN public.categories AS c
          ON c.business_id = p.business_id AND c.id = p.category_id
        WHERE p.barcode = %s AND p.is_active = TRUE
        """,
        (barcode,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Product not found")
    return _product(row)


@router.get("/products/variant-search")
def search_variants(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("stock", "purchase", "sales", "pendings")),
    query: str = Query(default="", alias="q", min_length=0, max_length=100),
) -> list[dict[str, Any]]:
    search = query.strip()
    if len(search) < 2:
        return []
    rows = connection.execute(
        """
        SELECT v.*, p.category_id, p.name AS product_name
        FROM public.product_variants AS v
        JOIN public.products AS p ON p.business_id = v.business_id AND p.id = v.product_id
        WHERE v.is_active = TRUE AND p.is_active = TRUE
          AND (
            v.sku ILIKE %s OR v.barcode ILIKE %s OR v.size_label ILIKE %s
            OR v.color ILIKE %s OR v.style ILIKE %s
          )
        ORDER BY v.sku, v.size_label, v.color, v.id
        LIMIT 25
        """,
        (*([f"%{search}%"] * 5),),
    ).fetchall()
    product_ids = list({int(row["product_id"]) for row in rows})
    products: dict[int, dict[str, Any]] = {}
    if product_ids:
        product_rows = connection.execute(
            """
            SELECT p.*, c.name AS category_name,
                   (SELECT count(*) FROM public.product_variants v WHERE v.product_id = p.id) AS variant_count
            FROM public.products AS p
            LEFT JOIN public.categories AS c ON c.business_id = p.business_id AND c.id = p.category_id
            WHERE p.id = ANY(%s)
            """,
            (product_ids,),
        ).fetchall()
        products = {int(row["id"]): _product(row) for row in product_rows}
    return [
        {**products[int(row["product_id"])], "variant": _variant(row)}
        for row in rows
        if int(row["product_id"]) in products
    ]


@router.get("/products/{product_id}/variants")
def get_product_variants(
    product_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("stock", "purchase", "sales", "pendings")),
) -> list[dict[str, Any]]:
    if product_id < 1:
        raise HTTPException(status_code=400, detail="Invalid product ID")
    if not connection.execute("SELECT id FROM public.products WHERE id = %s", (product_id,)).fetchone():
        raise HTTPException(status_code=404, detail="Product not found")
    rows = connection.execute(
        """
        SELECT * FROM public.product_variants
        WHERE product_id = %s
        ORDER BY size_label, color, style, id
        """,
        (product_id,),
    ).fetchall()
    return [_variant(row) for row in rows]


@router.post("/products/{product_id}/variants", status_code=201)
def create_product_variant(
    product_id: int,
    body: VariantCreate,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("stock", "purchase")),
) -> dict[str, Any]:
    size = body.size.strip() if body.size else None
    color = body.color.strip() if body.color else None
    style = body.style.strip() if body.style else None
    if not (size or color or style):
        raise HTTPException(status_code=400, detail="Specify a size, color, or style")
    product = connection.execute(
        "SELECT id, current_stock FROM public.products WHERE id = %s AND is_active = TRUE FOR UPDATE",
        (product_id,),
    ).fetchone()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    assigned = connection.execute(
        "SELECT coalesce(sum(current_stock), 0) AS quantity FROM public.product_variants WHERE product_id = %s",
        (product_id,),
    ).fetchone()["quantity"]
    unassigned = Decimal(str(product["current_stock"])) - Decimal(str(assigned))
    if unassigned < 0:
        raise HTTPException(status_code=409, detail="Reconcile product and variant inventory before adding a variant")
    opening_stock = quantity(body.opening_stock) if body.opening_stock > 0 else Decimal(0)
    if opening_stock < unassigned:
        raise HTTPException(status_code=400, detail=f"Opening stock must include at least {unassigned} unassigned units")
    threshold = _quantity_value(body.low_stock_threshold, allow_zero=True)
    barcode = body.barcode.strip() if body.barcode else None
    if barcode and connection.execute(
        "SELECT id FROM public.products WHERE barcode = %s",
        (barcode,),
    ).fetchone():
        raise HTTPException(status_code=409, detail="Barcode is already assigned")
    try:
        row = connection.execute(
            """
            INSERT INTO public.product_variants (
              business_id, product_id, sku, barcode, size_label, color, style, attributes,
              purchase_price_per_unit, sale_price_per_unit, current_stock, low_stock_threshold
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                user.business_id, product_id,
                body.sku.strip() if body.sku else None,
                barcode,
                size, color, style, Jsonb(body.attributes),
                money(body.purchase_price_per_unit) if body.purchase_price_per_unit is not None else None,
                money(body.sale_price_per_unit) if body.sale_price_per_unit is not None else None,
                opening_stock, threshold,
            ),
        ).fetchone()
    except errors.UniqueViolation as error:
        raise HTTPException(status_code=409, detail="SKU, barcode, or active variant combination already exists") from error
    added_stock = opening_stock - unassigned
    if added_stock > 0:
        connection.execute(
            "UPDATE public.products SET current_stock = current_stock + %s, updated_at = now() WHERE id = %s",
            (added_stock, product_id),
        )
    return _variant(row)


@router.put("/products/{product_id}/variants/{variant_id}")
def update_product_variant(
    product_id: int,
    variant_id: int,
    body: VariantUpdate,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("stock", "purchase")),
) -> dict[str, Any]:
    current = connection.execute(
        "SELECT * FROM public.product_variants WHERE id = %s AND product_id = %s FOR UPDATE",
        (variant_id, product_id),
    ).fetchone()
    if not current:
        raise HTTPException(status_code=404, detail="Variant not found")
    fields = body.model_dump(exclude_unset=True, by_alias=False)
    if any(fields.get(key) is None for key in ("is_active", "low_stock_threshold") if key in fields):
        raise HTTPException(status_code=400, detail="Variant active status and stock threshold cannot be empty")
    values = {
        "sku": current["sku"], "barcode": current["barcode"],
        "size_label": current["size_label"], "color": current["color"], "style": current["style"],
        "attributes": current["attributes"], "purchase_price_per_unit": current["purchase_price_per_unit"],
        "sale_price_per_unit": current["sale_price_per_unit"], "low_stock_threshold": current["low_stock_threshold"],
        "is_active": current["is_active"],
    }
    keys = {
        "sku": "sku", "barcode": "barcode", "size": "size_label", "color": "color",
        "style": "style", "attributes": "attributes", "purchase_price_per_unit": "purchase_price_per_unit",
        "sale_price_per_unit": "sale_price_per_unit", "low_stock_threshold": "low_stock_threshold",
        "is_active": "is_active",
    }
    for key, value in fields.items():
        if key in keys:
            values[keys[key]] = value
    for key in ("sku", "barcode", "size_label", "color", "style"):
        if values[key] is not None:
            values[key] = str(values[key]).strip() or None
    if values["barcode"] and connection.execute(
        "SELECT id FROM public.products WHERE barcode = %s",
        (values["barcode"],),
    ).fetchone():
        raise HTTPException(status_code=409, detail="Barcode is already assigned")
    if not (values["size_label"] or values["color"] or values["style"]):
        raise HTTPException(status_code=400, detail="Specify a size, color, or style")
    if not values["is_active"] and Decimal(str(current["current_stock"])) > 0:
        raise HTTPException(status_code=400, detail="Adjust variant stock to zero before deactivating it")
    for key in ("purchase_price_per_unit", "sale_price_per_unit"):
        if values[key] is not None:
            values[key] = money(values[key])
    values["low_stock_threshold"] = _quantity_value(Decimal(str(values["low_stock_threshold"])), allow_zero=True)
    identity = ("sku", "barcode", "size_label", "color", "style")
    if any(values[key] != current[key] for key in identity):
        referenced = connection.execute(
            """
            SELECT EXISTS (SELECT 1 FROM public.sale_items WHERE variant_id = %s)
                OR EXISTS (SELECT 1 FROM public.purchase_items WHERE variant_id = %s)
                OR EXISTS (SELECT 1 FROM public.pending_order_items WHERE variant_id = %s) AS referenced
            """,
            (variant_id, variant_id, variant_id),
        ).fetchone()["referenced"]
        if referenced:
            raise HTTPException(status_code=409, detail="Variant identity cannot change after it is referenced by a transaction")
    try:
        row = connection.execute(
            """
            UPDATE public.product_variants
            SET sku = %s, barcode = %s, size_label = %s, color = %s, style = %s,
                attributes = %s, purchase_price_per_unit = %s, sale_price_per_unit = %s,
                low_stock_threshold = %s, is_active = %s, updated_at = now()
            WHERE id = %s AND product_id = %s
            RETURNING *
            """,
            (
                values["sku"], values["barcode"], values["size_label"], values["color"], values["style"],
                Jsonb(values["attributes"] or {}), values["purchase_price_per_unit"], values["sale_price_per_unit"],
                values["low_stock_threshold"], values["is_active"], variant_id, product_id,
            ),
        ).fetchone()
    except errors.UniqueViolation as error:
        raise HTTPException(status_code=409, detail="SKU, barcode, or active variant combination already exists") from error
    return _variant(row)


@router.post("/products/{product_id}/variants/{variant_id}/adjustments")
def adjust_variant_stock(
    product_id: int,
    variant_id: int,
    body: VariantAdjustment,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("stock")),
) -> dict[str, Any]:
    delta = body.quantity_delta
    reason = body.reason.strip()
    if not delta.is_finite() or delta == 0 or delta.as_tuple().exponent < -3 or not reason:
        raise HTTPException(status_code=400, detail="Enter a valid stock adjustment and reason")
    variant = connection.execute(
        "SELECT current_stock FROM public.product_variants WHERE id = %s AND product_id = %s FOR UPDATE",
        (variant_id, product_id),
    ).fetchone()
    if not variant:
        raise HTTPException(status_code=404, detail="Variant not found")
    result = connection.execute(
        """
        UPDATE public.product_variants SET current_stock = current_stock + %s, updated_at = now()
        WHERE id = %s AND current_stock + %s >= 0
        RETURNING current_stock
        """,
        (delta, variant_id, delta),
    ).fetchone()
    if not result:
        raise HTTPException(status_code=400, detail="Adjustment would make variant stock negative")
    connection.execute(
        "UPDATE public.products SET current_stock = current_stock + %s, updated_at = now() WHERE id = %s",
        (delta, product_id),
    )
    connection.execute(
        """
        INSERT INTO public.inventory_movements (
          business_id, product_id, variant_id, movement_type, quantity, reference_type,
          reason, actor_user_id, actor_login_id
        ) VALUES (%s, %s, %s, 'adjustment', %s, 'variant', %s, %s, %s)
        """,
        (user.business_id, product_id, variant_id, delta, reason, user.membership_id, user.login_id),
    )
    return {"variantId": variant_id, "currentStock": float(result["current_stock"])}


@router.post("/products", status_code=201)
def create_product(
    body: ProductCreate,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("stock", "purchase")),
) -> dict[str, Any]:
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="Product name is required")
    opening_stock = body.current_stock
    if opening_stock is None:
        opening_stock = body.outer_unit_qty * body.product_qty_per_outer
    if opening_stock > 0:
        opening_stock = quantity(opening_stock)
    else:
        opening_stock = Decimal(0)
    outer_unit_qty = _quantity_value(body.outer_unit_qty, allow_zero=True)
    product_qty_per_outer = _quantity_value(body.product_qty_per_outer)
    purchase_unit_qty = _quantity_value(body.purchase_unit_qty)
    sale_unit_qty = _quantity_value(body.sale_unit_qty)
    low_stock_threshold = _quantity_value(body.low_stock_threshold, allow_zero=True)
    tax_percent = _percentage_value(body.tax_percent)
    try:
        row = connection.execute(
            """
            INSERT INTO public.products (
              business_id, category_id, name, barcode, outer_unit_name, outer_unit_qty,
              product_qty_per_outer, unit_category, base_unit_name, purchase_unit_name,
              purchase_unit_qty, sale_unit_name, sale_unit_qty, purchase_price_per_unit,
              sale_price_per_unit, tax_percent, current_stock, low_stock_threshold
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                user.business_id,
                body.category_id,
                body.name.strip(),
                body.barcode,
                body.outer_unit_name.strip(),
                outer_unit_qty,
                product_qty_per_outer,
                body.unit_category,
                body.base_unit_name.strip(),
                body.purchase_unit_name.strip(),
                purchase_unit_qty,
                body.sale_unit_name.strip(),
                sale_unit_qty,
                money(body.purchase_price_per_unit),
                money(body.sale_price_per_unit),
                tax_percent,
                opening_stock,
                low_stock_threshold,
            ),
        ).fetchone()
    except errors.ForeignKeyViolation as error:
        raise HTTPException(status_code=400, detail="Selected category was not found") from error
    except errors.UniqueViolation as error:
        raise HTTPException(status_code=409, detail="Barcode is already assigned") from error
    if opening_stock > 0:
        connection.execute(
            """
            INSERT INTO public.inventory_movements (
              business_id, product_id, movement_type, quantity, reference_type,
              reason, actor_user_id, actor_login_id
            ) VALUES (%s, %s, 'opening', %s, 'product', 'Opening stock', %s, %s)
            """,
            (user.business_id, row["id"], opening_stock, user.membership_id, user.login_id),
        )
    category = connection.execute(
        "SELECT name FROM public.categories WHERE id = %s",
        (row["category_id"],),
    ).fetchone()
    row["category_name"] = category["name"] if category else None
    return _product(row)


@router.put("/products/{product_id}")
def update_product(
    product_id: int,
    body: ProductUpdate,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("stock", "purchase")),
) -> dict[str, Any]:
    current = connection.execute(
        "SELECT * FROM public.products WHERE id = %s AND is_active = TRUE FOR UPDATE",
        (product_id,),
    ).fetchone()
    if not current:
        raise HTTPException(status_code=404, detail="Product not found")
    fields = body.model_dump(exclude_unset=True, by_alias=False)
    stock_value = fields.pop("current_stock", None)
    stock_reason = fields.pop("stock_adjustment_reason", None)
    if stock_value is not None and stock_value != current["current_stock"]:
        if not stock_reason or not stock_reason.strip():
            raise HTTPException(status_code=400, detail="Enter a reason for the stock adjustment")
        if not user.permissions.get("stock", False) and user.role != "admin":
            raise HTTPException(status_code=403, detail="Stock permission is required for stock adjustments")
    columns = {
        "category_id": "category_id",
        "name": "name",
        "barcode": "barcode",
        "outer_unit_name": "outer_unit_name",
        "outer_unit_qty": "outer_unit_qty",
        "product_qty_per_outer": "product_qty_per_outer",
        "unit_category": "unit_category",
        "base_unit_name": "base_unit_name",
        "purchase_unit_name": "purchase_unit_name",
        "purchase_unit_qty": "purchase_unit_qty",
        "sale_unit_name": "sale_unit_name",
        "sale_unit_qty": "sale_unit_qty",
        "purchase_price_per_unit": "purchase_price_per_unit",
        "sale_price_per_unit": "sale_price_per_unit",
        "tax_percent": "tax_percent",
        "low_stock_threshold": "low_stock_threshold",
    }
    updates = {column: fields[key] for key, column in columns.items() if key in fields}
    if "name" in updates:
        updates["name"] = updates["name"].strip()
    if "barcode" in updates and updates["barcode"] is not None:
        updates["barcode"] = updates["barcode"].strip()
    if "purchase_price_per_unit" in updates:
        updates["purchase_price_per_unit"] = money(updates["purchase_price_per_unit"])
    if "sale_price_per_unit" in updates:
        updates["sale_price_per_unit"] = money(updates["sale_price_per_unit"])
    for key in ("outer_unit_qty", "current_stock", "low_stock_threshold"):
        if key in updates and updates[key] is not None:
            updates[key] = _quantity_value(Decimal(str(updates[key])), allow_zero=True)
    for key in ("product_qty_per_outer", "purchase_unit_qty", "sale_unit_qty"):
        if key in updates and updates[key] is not None:
            updates[key] = _quantity_value(Decimal(str(updates[key])))
    if "tax_percent" in updates and updates["tax_percent"] is not None:
        updates["tax_percent"] = _percentage_value(Decimal(str(updates["tax_percent"])))
    if stock_value is not None and stock_value != current["current_stock"]:
        updates["current_stock"] = quantity(stock_value) if stock_value > 0 else Decimal(0)
    if updates:
        assignments = ", ".join(f"{column} = %s" for column in updates)
        try:
            row = connection.execute(
                f"""
                UPDATE public.products SET {assignments}, updated_at = now()
                WHERE id = %s RETURNING *
                """,
                (*updates.values(), product_id),
            ).fetchone()
        except errors.ForeignKeyViolation as error:
            raise HTTPException(status_code=400, detail="Selected category was not found") from error
        except errors.UniqueViolation as error:
            raise HTTPException(status_code=409, detail="Barcode is already assigned") from error
    else:
        row = current
    if stock_value is not None and stock_value != current["current_stock"]:
        connection.execute(
            """
            INSERT INTO public.inventory_movements (
              business_id, product_id, movement_type, quantity, reference_type,
              reason, actor_user_id, actor_login_id
            ) VALUES (%s, %s, 'adjustment', %s, 'product', %s, %s, %s)
            """,
            (
                user.business_id,
                product_id,
                stock_value - current["current_stock"],
                stock_reason.strip(),
                user.membership_id,
                user.login_id,
            ),
        )
    category = connection.execute(
        "SELECT name FROM public.categories WHERE id = %s",
        (row["category_id"],),
    ).fetchone()
    row["category_name"] = category["name"] if category else None
    return _product(row)


@router.delete("/products/{product_id}")
def delete_product(
    product_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("stock", "purchase")),
) -> dict[str, str]:
    result = connection.execute(
        "UPDATE public.products SET is_active = FALSE, updated_at = now() WHERE id = %s AND is_active = TRUE",
        (product_id,),
    )
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Product not found")
    return {"message": "Product deactivated"}


@router.get("/products/{product_id}/units")
def get_product_units(
    product_id: int,
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("stock", "purchase", "sales")),
) -> list[dict[str, Any]]:
    product = connection.execute(
        "SELECT id, base_unit_name, sale_unit_name, sale_unit_qty, sale_price_per_unit FROM public.products WHERE id = %s AND is_active = TRUE",
        (product_id,),
    ).fetchone()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    rows = connection.execute(
        "SELECT unit_name, qty_per_unit, sale_price_override FROM public.product_units WHERE product_id = %s ORDER BY id",
        (product_id,),
    ).fetchall()
    units = [
        {
            "unitName": row["unit_name"],
            "qtyPerUnit": float(row["qty_per_unit"]),
            "salePrice": float(row["sale_price_override"] if row["sale_price_override"] is not None else product["sale_price_per_unit"] * row["qty_per_unit"]),
        }
        for row in rows
    ]
    if not any(row["unitName"].casefold() == str(product["base_unit_name"]).casefold() for row in units):
        units.append({
            "unitName": product["base_unit_name"],
            "qtyPerUnit": 1.0,
            "salePrice": float(product["sale_price_per_unit"]),
        })
    if not any(row["unitName"].casefold() == str(product["sale_unit_name"]).casefold() for row in units):
        units.append({
            "unitName": product["sale_unit_name"],
            "qtyPerUnit": float(product["sale_unit_qty"]),
            "salePrice": float(product["sale_price_per_unit"] * product["sale_unit_qty"]),
        })
    return units
