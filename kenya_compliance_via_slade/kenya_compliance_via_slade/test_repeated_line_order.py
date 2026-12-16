"""Tests for sending a repeated item's largest quantity last (Slade credit note workaround).

DB access is mocked, so these run without fixtures:
    bench --site <site> run-tests --module \
        kenya_compliance_via_slade.kenya_compliance_via_slade.test_repeated_line_order
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from . import utils

MODULE = "kenya_compliance_via_slade.kenya_compliance_via_slade.utils"


def line(name, qty, price=100.0):
    return {"item_name": name, "quantity": qty, "amount": price}


def names_and_qty(lines, name_key="item_name"):
    return [(row[name_key], row["quantity"]) for row in lines]


class TestOrderRepeatedLinesLargestLast(UnitTestCase):
    def test_production_case_puts_larger_implementation_line_last(self):
        # SI-2026-11-0035 was sent as Impl 1.2 then Impl 1, so Slade linked the
        # credit lines to the 1.0 line and signed the return 52,000 short.
        lines = [
            line("Implementation", 1.2, 260000),
            line("Implementation", 1, 260000),
            line("System Development", 2.4),
            line("Servers", 0.8),
            line("Post Go-Live", 2.4),
        ]

        ordered = utils.order_repeated_lines_largest_last(lines, name_key="item_name")

        self.assertEqual(
            names_and_qty(ordered),
            [
                ("Implementation", 1),
                ("Implementation", 1.2),
                ("System Development", 2.4),
                ("Servers", 0.8),
                ("Post Go-Live", 2.4),
            ],
        )

    def test_interleaved_repeats_keep_other_items_in_place(self):
        lines = [
            line("A", 3),
            line("B", 1),
            line("A", 1),
            line("B", 5),
            line("A", 1.5),
            line("C", 9),
        ]

        ordered = utils.order_repeated_lines_largest_last(lines, name_key="item_name")

        self.assertEqual(
            names_and_qty(ordered),
            [("A", 1), ("B", 1), ("A", 1.5), ("B", 5), ("A", 3), ("C", 9)],
        )

    def test_equal_quantities_keep_their_order(self):
        first, second = line("A", 2, 10), line("A", 2, 20)

        ordered = utils.order_repeated_lines_largest_last(
            [first, second], name_key="item_name"
        )

        self.assertIs(ordered[0], first)
        self.assertIs(ordered[1], second)

    def test_no_repeats_is_unchanged_and_input_not_mutated(self):
        lines = [line("A", 3), line("B", 1)]
        self.assertEqual(
            utils.order_repeated_lines_largest_last(lines, name_key="item_name"),
            [line("A", 3), line("B", 1)],
        )

        repeated = [line("A", 3), line("A", 1)]
        utils.order_repeated_lines_largest_last(repeated, name_key="item_name")
        self.assertEqual(names_and_qty(repeated), [("A", 3), ("A", 1)])

    def test_negative_quantities_sort_by_size(self):
        ordered = utils.order_repeated_lines_largest_last(
            [line("A", -3), line("A", -1)], name_key="item_name"
        )
        self.assertEqual(names_and_qty(ordered), [("A", -1), ("A", -3)])


class TestPayloadsSendLargestLast(UnitTestCase):
    def test_invoice_payload_sends_largest_repeated_line_last(self):
        # SimpleNamespace, not frappe._dict: a dict's .items is its own method.
        invoice = SimpleNamespace(
            name="SINV-0001",
            company="Test Co",
            currency="KES",
            customer="Cust",
            tax_id="P000000000A",
            posting_date="2026-11-30",
            posting_time="10:00:00",
            items=[
                frappe._dict(name="r1", item_code="Impl", qty=1.2, net_rate=100, uom="Nos"),
                frappe._dict(name="r2", item_code="Impl", qty=1, net_rate=100, uom="Nos"),
                frappe._dict(name="r3", item_code="Other", qty=2, net_rate=50, uom="Nos"),
            ],
        )

        with patch(f"{MODULE}.frappe.get_value", return_value="KES"), patch(
            f"{MODULE}.get_invoice_reference_number", return_value="SINV-0001"
        ), patch(f"{MODULE}.calculate_tax", return_value={}):
            payload = utils.build_invoice_payload(invoice, "settings-1")

        self.assertEqual(
            names_and_qty(payload["itemDetails"], name_key="product_name"),
            [("Impl", 1), ("Impl", 1.2), ("Other", 2)],
        )

    def test_full_return_payload_sends_largest_repeated_line_last(self):
        # Slade returns invoice lines newest first, so the KRA lines arrive
        # with the larger quantity first.
        kra_invoice_data = {
            "total_gross_amount": 440.0,
            "sales_invoice_lines": [
                {"product_name": "Impl", "quantity": 1.2, "price_inclusive_tax": 200},
                {"product_name": "Impl", "quantity": 1.0, "price_inclusive_tax": 200},
            ],
        }
        original = frappe._dict(name="SINV-0001", base_grand_total=440.0)
        credit_note = frappe._dict(
            name="RET-0001", return_against="SINV-0001", base_grand_total=-440.0
        )

        with patch(
            f"{MODULE}.get_return_rate_fields",
            return_value=("net_rate", "etims_tax_amount", 1),
        ), patch(f"{MODULE}.frappe.get_doc", return_value=original), patch(
            f"{MODULE}.get_invoice_reference_number", return_value="SINV-0001"
        ):
            payload = utils.build_return_invoice_payload(credit_note, kra_invoice_data)

        self.assertEqual(names_and_qty(payload["items"]), [("Impl", 1.0), ("Impl", 1.2)])
