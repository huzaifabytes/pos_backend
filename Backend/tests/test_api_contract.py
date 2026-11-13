import unittest
from pathlib import Path

from pydantic import ValidationError

from app.main import app
from app.routes.expenses import ExpenseBody
from app.routes.pendings import OrderBody
from app.routes.settings import SettingsBody


class ApiContractTests(unittest.TestCase):
    def test_sale_payment_reversal_foreign_key_has_composite_target_key(self) -> None:
        migration = Path(__file__).resolve().parents[1] / "migrations" / "001_cloud_pos.sql"
        sql = migration.read_text(encoding="utf-8")
        table = sql.split("CREATE TABLE IF NOT EXISTS public.sale_payments (", 1)[1].split("\n);", 1)[0]
        self.assertIn("UNIQUE (business_id, id)", table)
        self.assertIn("FOREIGN KEY (business_id, reverses_payment_id)", table)

    def test_cloud_routes_include_existing_desktop_core_and_expansion(self) -> None:
        paths = app.openapi()["paths"]
        expected = {
            "/api/auth/login",
            "/api/auth/refresh",
            "/api/license/status",
            "/api/categories",
            "/api/products",
            "/api/sales",
            "/api/history",
            "/api/suppliers",
            "/api/users",
            "/api/pendings",
            "/api/pendings/{order_id}/payments",
            "/api/dashboard",
            "/api/expenses",
            "/api/settings",
        }
        self.assertTrue(expected.issubset(paths.keys()))

    def test_expense_requires_a_valid_date_and_supported_method(self) -> None:
        with self.assertRaises(ValidationError):
            ExpenseBody.model_validate({
                "description": "Rent",
                "category": "Rent",
                "amount": "10.00",
                "expenseDate": "not-a-date",
            })
        with self.assertRaises(ValidationError):
            ExpenseBody.model_validate({
                "description": "Rent",
                "category": "Rent",
                "amount": "10.00",
                "expenseDate": "2026-11-13",
                "paymentMethod": "Unsupported",
            })

    def test_order_and_settings_contracts_reject_missing_or_invalid_values(self) -> None:
        with self.assertRaises(ValidationError):
            OrderBody.model_validate({"items": []})
        with self.assertRaises(ValidationError):
            SettingsBody.model_validate({
                "shopName": "Retailer",
                "currency": "TOO-LONG-CODE",
            })
