import unittest
from decimal import Decimal

from app.domain import calculate_sale_totals, money, normalize_payments, normalize_permissions, quantity


class DomainTests(unittest.TestCase):
    def test_sale_totals_apply_per_unit_discounts_tax_and_payment(self):
        totals = calculate_sale_totals(
            [
                {
                    "quantity": Decimal("2"),
                    "unit_price": Decimal("10.00"),
                    "discount": Decimal("1.00"),
                    "tax_percent": Decimal("5"),
                },
            ],
            Decimal("10.00"),
        )

        self.assertEqual(totals["total_amount"], Decimal("20.00"))
        self.assertEqual(totals["discount_amount"], Decimal("2.00"))
        self.assertEqual(totals["tax_amount"], Decimal("0.90"))
        self.assertEqual(totals["net_amount"], Decimal("18.90"))
        self.assertEqual(totals["balance"], Decimal("8.90"))
        self.assertEqual(totals["status"], "partial")

    def test_sale_rejects_payment_over_total_and_discount_over_price(self):
        with self.assertRaisesRegex(ValueError, "Payment cannot exceed"):
            calculate_sale_totals(
                [{"quantity": 1, "unit_price": 5, "discount": 0, "tax_percent": 0}],
                6,
            )
        with self.assertRaisesRegex(ValueError, "Discount cannot exceed"):
            calculate_sale_totals(
                [{"quantity": 1, "unit_price": 5, "discount": 6, "tax_percent": 0}],
                0,
            )

    def test_payments_must_reconcile_exactly_to_sale_paid_amount(self):
        self.assertEqual(
            normalize_payments(
                [
                    {"amount": "5.00", "method": "Cash"},
                    {"amount": "3.25", "method": "Card"},
                ],
                Decimal("8.25"),
                "Cash",
            ),
            [
                {"amount": Decimal("5.00"), "method": "Cash"},
                {"amount": Decimal("3.25"), "method": "Card"},
            ],
        )
        with self.assertRaisesRegex(ValueError, "must equal"):
            normalize_payments([{"amount": 4, "method": "Cash"}], Decimal("5.00"), "Cash")

    def test_money_and_quantities_reject_excess_precision(self):
        with self.assertRaisesRegex(ValueError, "two decimal places"):
            money("1.001")
        with self.assertRaisesRegex(ValueError, "three decimal places"):
            quantity("0.0001")

    def test_admin_permissions_are_complete_and_employee_permissions_are_allowlisted(self):
        admin = normalize_permissions("admin", {})
        employee = normalize_permissions("employee", {"sales": True, "unknown": True})

        self.assertTrue(all(admin.values()))
        self.assertTrue(employee["sales"])
        self.assertFalse(employee["stock"])
        self.assertNotIn("unknown", employee)


if __name__ == "__main__":
    unittest.main()
