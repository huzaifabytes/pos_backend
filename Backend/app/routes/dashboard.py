from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from app.dependencies import TenantConnection, UserContext, require_permission

router = APIRouter()


@router.get("/dashboard")
def get_dashboard(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("dashboard")),
) -> dict[str, Any]:
    today = connection.execute("SELECT current_date AS day").fetchone()["day"]
    month_start = today.replace(day=1)
    today_sales = connection.execute(
        """
        SELECT count(*) AS count, coalesce(sum(net_amount), 0) AS revenue
        FROM public.sales WHERE created_at::date = %s AND status <> 'returned'
        """,
        (today,),
    ).fetchone()
    month_sales = connection.execute(
        """
        SELECT count(*) AS count, coalesce(sum(net_amount), 0) AS revenue
        FROM public.sales WHERE created_at::date >= %s AND status <> 'returned'
        """,
        (month_start,),
    ).fetchone()
    month_profit = connection.execute(
        """
        SELECT coalesce(sum(
          ((si.unit_price - si.discount) - coalesce(nullif(si.unit_cost, 0), p.purchase_price_per_unit * si.base_qty_per_unit))
          * greatest(si.quantity - si.returned_qty, 0)
        ), 0) AS profit
        FROM public.sale_items AS si
        JOIN public.sales AS s ON s.id = si.sale_id
        JOIN public.products AS p ON p.id = si.product_id
        WHERE s.created_at::date >= %s AND s.status <> 'returned'
        """,
        (month_start,),
    ).fetchone()["profit"]
    pending = connection.execute(
        """
        SELECT count(*) AS count, coalesce(sum(net_amount), 0) AS amount
        FROM public.pending_orders WHERE status NOT IN ('completed', 'cancelled')
        """
    ).fetchone()
    top = connection.execute(
        """
        SELECT si.product_id, si.product_name, sum(si.quantity) AS total_sold,
               sum(si.total) AS total_revenue
        FROM public.sale_items AS si
        JOIN public.sales AS s ON s.id = si.sale_id
        WHERE s.status <> 'returned' AND s.created_at::date >= %s
        GROUP BY si.product_id, si.product_name
        ORDER BY total_sold DESC LIMIT 5
        """,
        (month_start,),
    ).fetchall()
    low_stock = connection.execute(
        """
        SELECT p.id, p.name, p.current_stock, c.name AS category_name
        FROM public.products AS p
        LEFT JOIN public.categories AS c ON c.id = p.category_id
        WHERE p.current_stock <= p.low_stock_threshold OR
              (p.low_stock_threshold = 0 AND p.current_stock <= 10)
        ORDER BY p.current_stock LIMIT 10
        """
    ).fetchall()
    low_variants = connection.execute(
        """
        SELECT v.id, v.product_id, p.name AS product_name, v.size_label,
               v.color, v.style, v.sku, v.current_stock, v.low_stock_threshold
        FROM public.product_variants AS v
        JOIN public.products AS p ON p.id = v.product_id
        WHERE v.is_active AND v.current_stock <= v.low_stock_threshold
        ORDER BY v.current_stock, p.name, v.size_label, v.color LIMIT 20
        """
    ).fetchall()
    return {
        "todaySales": int(today_sales["count"]),
        "todayRevenue": float(today_sales["revenue"]),
        "monthSales": int(month_sales["count"]),
        "monthRevenue": float(month_sales["revenue"]),
        "monthProfit": float(month_profit),
        "pendingCount": int(pending["count"]),
        "pendingAmount": float(pending["amount"]),
        "topProducts": [
            {
                "productId": int(row["product_id"]),
                "productName": row["product_name"],
                "totalSold": float(row["total_sold"]),
                "totalRevenue": float(row["total_revenue"]),
            }
            for row in top
        ],
        "lowStockProducts": [
            {
                "id": int(row["id"]), "name": row["name"],
                "currentStock": float(row["current_stock"]),
                "categoryName": row["category_name"],
            }
            for row in low_stock
        ],
        "lowStockVariants": [
            {
                "variantId": int(row["id"]), "productId": int(row["product_id"]),
                "productName": row["product_name"], "size": row["size_label"],
                "color": row["color"], "style": row["style"], "sku": row["sku"],
                "currentStock": float(row["current_stock"]),
                "lowStockThreshold": float(row["low_stock_threshold"]),
            }
            for row in low_variants
        ],
    }
