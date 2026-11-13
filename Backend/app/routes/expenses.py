from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.dependencies import TenantConnection, UserContext, require_permission
from app.domain import money

router = APIRouter()
PAYMENT_METHODS = ("Cash", "Card", "Bank transfer", "Mobile payment", "Other")


class ExpenseBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    description: str = Field(min_length=1, max_length=160)
    category: str = Field(min_length=1, max_length=60)
    amount: Decimal = Field(gt=0, le=1_000_000_000)
    expense_date: date = Field(alias="expenseDate")
    payment_method: str = Field(default="Cash", alias="paymentMethod")
    payee: str | None = Field(default=None, max_length=200)
    reference: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("payment_method")
    @classmethod
    def validate_payment_method(cls, value: str) -> str:
        if value not in PAYMENT_METHODS:
            raise ValueError("Choose a valid payment method")
        return value


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "description": row["description"],
        "category": row["category"],
        "amount": float(row["amount"]),
        "expenseDate": row["expense_date"],
        "paymentMethod": row["payment_method"],
        "payee": row["payee"],
        "reference": row["reference"],
        "notes": row["notes"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "shiftId": row["shift_id"],
    }


def _validated(body: ExpenseBody) -> tuple[str, str, Decimal, str, str | None, str | None, str | None]:
    description = body.description.strip()
    category = body.category.strip()
    if not description or not category:
        raise HTTPException(status_code=400, detail="Description and category are required")
    if body.payment_method not in PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="Choose a valid payment method")
    amount = money(body.amount, allow_zero=False)
    return (
        description, category, amount, body.payment_method,
        body.payee.strip() or None if body.payee else None,
        body.reference.strip() or None if body.reference else None,
        body.notes.strip() or None if body.notes else None,
    )


@router.get("/expenses")
def list_expenses(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("expenses")),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    category: str | None = Query(default=None, max_length=60),
    search: str | None = Query(default=None, max_length=100),
) -> list[dict[str, Any]]:
    if from_date and to_date and from_date > to_date:
        raise HTTPException(status_code=400, detail="Start date cannot be later than end date")
    filters: list[str] = []
    parameters: list[Any] = []
    if from_date:
        filters.append("expense_date >= %s")
        parameters.append(from_date)
    if to_date:
        filters.append("expense_date <= %s")
        parameters.append(to_date)
    if category:
        filters.append("category = %s")
        parameters.append(category)
    if search:
        filters.append("(description ILIKE %s OR payee ILIKE %s OR reference ILIKE %s OR notes ILIKE %s)")
        pattern = f"%{search}%"
        parameters.extend((pattern, pattern, pattern, pattern))
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    rows = connection.execute(
        f"SELECT * FROM public.expenses {where} ORDER BY expense_date DESC, id DESC LIMIT 5000",
        parameters,
    ).fetchall()
    return [_serialize(row) for row in rows]


@router.get("/expenses/report")
def expense_report(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("expenses")),
    from_date: date = Query(alias="from"),
    to_date: date = Query(alias="to"),
) -> dict[str, Any]:
    if from_date > to_date:
        raise HTTPException(status_code=400, detail="Start date cannot be later than end date")
    totals = connection.execute(
        """
        SELECT count(*) AS count, coalesce(sum(amount), 0) AS total
        FROM public.expenses WHERE expense_date BETWEEN %s AND %s
        """,
        (from_date, to_date),
    ).fetchone()
    categories = connection.execute(
        """
        SELECT category, sum(amount) AS amount, count(*) AS count
        FROM public.expenses WHERE expense_date BETWEEN %s AND %s
        GROUP BY category ORDER BY amount DESC, category
        """,
        (from_date, to_date),
    ).fetchall()
    return {
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "total": float(totals["total"]),
        "count": int(totals["count"]),
        "categories": [
            {"category": row["category"], "amount": float(row["amount"]), "count": int(row["count"])}
            for row in categories
        ],
    }


@router.post("/expenses", status_code=201)
def create_expense(
    body: ExpenseBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("expenses")),
) -> dict[str, Any]:
    values = _validated(body)
    row = connection.execute(
        """
        INSERT INTO public.expenses (
          business_id, description, category, amount, expense_date, payment_method,
          payee, reference, notes, actor_user_id, actor_login_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (user.business_id, *values[:3], body.expense_date, *values[3:], user.membership_id, user.login_id),
    ).fetchone()
    _audit(connection, user, "EXPENSE_CREATED", int(row["id"]), {"amount": str(values[2]), "category": values[1]})
    return _serialize(row)


@router.put("/expenses/{expense_id}")
def update_expense(
    expense_id: int,
    body: ExpenseBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("expenses")),
) -> dict[str, Any]:
    values = _validated(body)
    row = connection.execute(
        """
        UPDATE public.expenses
        SET description = %s, category = %s, amount = %s, expense_date = %s,
            payment_method = %s, payee = %s, reference = %s, notes = %s, updated_at = now()
        WHERE id = %s
        RETURNING *
        """,
        (*values[:3], body.expense_date, *values[3:], expense_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Expense not found")
    _audit(connection, user, "EXPENSE_UPDATED", expense_id, {"amount": str(values[2]), "category": values[1]})
    return _serialize(row)


@router.delete("/expenses/{expense_id}")
def delete_expense(
    expense_id: int,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("expenses")),
) -> dict[str, bool]:
    result = connection.execute("DELETE FROM public.expenses WHERE id = %s", (expense_id,))
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Expense not found")
    _audit(connection, user, "EXPENSE_DELETED", expense_id, {})
    return {"success": True}


def _audit(connection: Any, user: UserContext, action: str, entity_id: int, details: dict[str, Any]) -> None:
    from psycopg.types.json import Jsonb

    connection.execute(
        """
        INSERT INTO public.audit_events (business_id, actor_user_id, actor_login_id, action, entity_type, entity_id, details)
        VALUES (%s, %s, %s, %s, 'expense', %s, %s)
        """,
        (user.business_id, user.membership_id, user.login_id, action, entity_id, Jsonb(details)),
    )
