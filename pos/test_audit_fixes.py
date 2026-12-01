import csv
import io
import json
import os
import tempfile
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from PIL import Image

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.db.models import ImageField as ModelImageField
from django.forms import ImageField as FormImageField
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from pos.forms import ExpenseForm, MenuItemForm
from pos.models import (
    AuditLog,
    Bill,
    BillItem,
    BusinessSettings,
    Customer,
    Expense,
    ExpenseCategory,
    KhataTransaction,
    Modifier,
    Product,
    RecipeLine,
    Shift,
    StockItem,
    Supplier,
    Wastage,
)


def make_test_png_bytes(color=(200, 80, 40)):
    buf = io.BytesIO()
    img = Image.new("RGB", (32, 32), color=color)
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()


class AuditRemediationVerificationTests(TestCase):
    def setUp(self):
        self.owner_group, _ = Group.objects.get_or_create(name="Owner")
        self.cashier_group, _ = Group.objects.get_or_create(name="Cashier")
        self.owner = User.objects.create_user(username="audit_owner", password="OwnerPass123!")
        self.owner.groups.add(self.owner_group)
        self.cashier = User.objects.create_user(username="audit_cashier", password="CashierPass123!")
        self.cashier.groups.add(self.cashier_group)
        self.client = Client()
        self.client.force_login(self.owner)

    def test_sqlite_wal_and_busy_timeout_on_file_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "wal_check.sqlite3"
            conn = DatabaseWrapper({
                **settings.DATABASES["default"],
                "NAME": str(db_path),
            })
            try:
                with conn.cursor() as cursor:
                    jm = cursor.execute("PRAGMA journal_mode;").fetchone()[0]
                    bt = cursor.execute("PRAGMA busy_timeout;").fetchone()[0]
                    fk = cursor.execute("PRAGMA foreign_keys;").fetchone()[0]
                self.assertEqual(str(jm).lower(), "wal")
                self.assertGreaterEqual(int(bt), 20000)
                self.assertEqual(int(fk), 1)
            finally:
                conn.close()

    def test_business_settings_context_and_global_currency_rendering(self):
        BusinessSettings.objects.create(
            business_name="Cafe huhuh",
            currency_symbol="Rs",
            phone="9876543210",
            address="Main Road",
            tax_number="33ABCDE1234F1Z5",
        )
        cat = ExpenseCategory.objects.create(name="Milk")
        Expense.objects.create(title="Milk 3L", category=cat, amount=Decimal("150.00"))
        cust = Customer.objects.create(name="Sharma Uncle", phone="9000000001", opening_balance=Decimal("-25.00"))
        prod = Product.objects.create(name="Filter Coffee", category="Coffee", price=Decimal("45.00"), cost_price=Decimal("15.00"))
        mod = Modifier.objects.create(name="Extra Shot", price_delta=Decimal("15.00"))
        prod.modifiers.add(mod)
        StockItem.objects.create(name="Coffee Beans", unit="kg", current_qty=Decimal("5.00"), reorder_level=Decimal("1.00"), cost_per_unit=Decimal("500.00"))
        Supplier.objects.create(name="Bean Co", phone="9111111111")
        Shift.objects.create(opened_by=self.owner, opening_cash=Decimal("500.00"), status=Shift.STATUS_OPEN)

        for route_name, kwargs in [
            ("dashboard", {}),
            ("billing", {}),
            ("customers", {}),
            ("customer_detail", {"customer_id": cust.id}),
            ("khata", {}),
            ("khata_statement", {"customer_id": cust.id}),
            ("expenses", {}),
            ("menu_items", {}),
            ("daily_summary", {}),
            ("day_close", {}),
            ("stock_items", {}),
            ("purchases", {}),
            ("purchase_create", {}),
            ("suppliers", {}),
            ("settings", {}),
            ("wastage", {}),
            ("audit_logs", {}),
        ]:
            resp = self.client.get(reverse(route_name, kwargs=kwargs))
            self.assertEqual(resp.status_code, 200, msg=f"Failed route: {route_name}")
            self.assertIn("business_settings", resp.context)
            self.assertEqual(resp.context["business_settings"].currency_symbol, "Rs")
            html = resp.content.decode("utf-8")
            self.assertNotIn("₹", html, msg=f"Hardcoded rupee found on {route_name}")

        # Khata negative balance shows Advance label, positive dues sum into total_outstanding, & statement uses business_name + tax_number
        Customer.objects.create(name="Dues Person", phone="9000000002", opening_balance=Decimal("100.00"))
        khata_resp = self.client.get(reverse("khata"))
        khata_html = khata_resp.content.decode("utf-8")
        self.assertIn("Advance", khata_html)
        self.assertEqual(khata_resp.context["total_outstanding"], Decimal("100.00"))
        self.assertIn("Rs100.00", khata_html)
        stmt_html = self.client.get(reverse("khata_statement", args=[cust.id])).content.decode("utf-8")
        self.assertIn("Cafe huhuh", stmt_html)
        self.assertIn("33ABCDE1234F1Z5", stmt_html)

        # Expenses unfiltered hides Clear link; filtered shows it
        exp_unfiltered = self.client.get(reverse("expenses")).content.decode("utf-8")
        self.assertNotIn(">Clear<", exp_unfiltered)
        exp_filtered = self.client.get(reverse("expenses"), {"q": "Milk"}).content.decode("utf-8")
        self.assertIn(">Clear<", exp_filtered)

        # Settings displays live timezone & dynamic SQLite journal mode
        settings_html = self.client.get(reverse("settings")).content.decode("utf-8")
        self.assertIn(settings.TIME_ZONE, settings_html)
        self.assertIn("SQLite (", settings_html)

        # Customer detail includes ?print=1 on Print Bill link when a bill exists, and bill_detail formats integer quantities cleanly
        bill = Bill.objects.create(
            bill_number="20261127-9001",
            customer=cust,
            subtotal=Decimal("45.00"),
            discount=Decimal("0.00"),
            grand_total=Decimal("45.00"),
            payment_method=Bill.CASH,
            status=Bill.STATUS_ACTIVE,
        )
        BillItem.objects.create(
            bill=bill,
            menu_item=prod,
            item_name=prod.name,
            category_snapshot=prod.category,
            price=prod.price,
            cost_price=prod.cost_price,
            quantity=Decimal("1.00"),
            total=Decimal("45.00"),
        )
        cust_detail_html = self.client.get(reverse("customer_detail", args=[cust.id])).content.decode("utf-8")
        self.assertIn(f"{reverse('bill_detail', args=[bill.id])}?print=1", cust_detail_html)
        bill_detail_html = self.client.get(reverse("bill_detail", args=[bill.id])).content.decode("utf-8")
        self.assertIn("<td>1</td>", bill_detail_html)
        self.assertNotIn("<td>1.00</td>", bill_detail_html)

    def test_image_fields_svg_block_and_orphan_file_cleanup(self):
        self.assertIsInstance(Product._meta.get_field("image"), ModelImageField)
        self.assertIsInstance(Expense._meta.get_field("receipt_image"), ModelImageField)
        form = MenuItemForm()
        exp_form = ExpenseForm()
        self.assertIsInstance(form.fields["image"], FormImageField)
        self.assertIsInstance(exp_form.fields["receipt_image"], FormImageField)

        # SVG must be rejected cleanly
        svg_file = SimpleUploadedFile("bad.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", content_type="image/svg+xml")
        bad_form = MenuItemForm(
            data={"name": "SVG Item", "category": "Tea", "price": "20.00", "cost_price": "5.00", "stock": "10", "is_active": True},
            files={"image": svg_file},
        )
        self.assertFalse(bad_form.is_valid())
        self.assertIn("image", bad_form.errors)

        with tempfile.TemporaryDirectory() as media_dir:
            with override_settings(MEDIA_ROOT=media_dir):
                png1 = SimpleUploadedFile("item1.png", make_test_png_bytes((255, 0, 0)), content_type="image/png")
                f1 = MenuItemForm(
                    data={"name": "ChaiImg", "category": "Tea", "price": "20.00", "cost_price": "5.00", "stock": "10", "is_active": True},
                    files={"image": png1},
                )
                self.assertTrue(f1.is_valid(), f1.errors)
                prod = f1.save()
                path1 = Path(prod.image.path)
                self.assertTrue(path1.exists())

                # Replace image -> old file must be deleted
                png2 = SimpleUploadedFile("item2.png", make_test_png_bytes((0, 255, 0)), content_type="image/png")
                f2 = MenuItemForm(
                    data={"name": "ChaiImg", "category": "Tea", "price": "20.00", "cost_price": "5.00", "stock": "10", "is_active": True},
                    files={"image": png2},
                    instance=prod,
                )
                self.assertTrue(f2.is_valid(), f2.errors)
                prod = f2.save()
                path2 = Path(prod.image.path)
                self.assertFalse(path1.exists())
                self.assertTrue(path2.exists())

                # Delete product via view -> image file must be removed
                resp = self.client.post(reverse("menu_item_delete", args=[prod.id]))
                self.assertEqual(resp.status_code, 302)
                self.assertFalse(Product.objects.filter(pk=prod.id).exists())
                self.assertFalse(path2.exists())

                # Expense receipt delete cleanup
                cat = ExpenseCategory.objects.create(name="Supplies")
                rec_png = SimpleUploadedFile("rec.png", make_test_png_bytes((0, 0, 255)), content_type="image/png")
                ef = ExpenseForm(
                    data={"title": "Milk Pack", "category": cat.id, "amount": "55.00", "expense_date": str(timezone.localdate()), "payment_method": Expense.METHOD_CASH},
                    files={"receipt_image": rec_png},
                )
                self.assertTrue(ef.is_valid(), ef.errors)
                exp = ef.save()
                rec_path = Path(exp.receipt_image.path)
                self.assertTrue(rec_path.exists())
                self.client.post(reverse("expense_delete", args=[exp.id]))
                self.assertFalse(rec_path.exists())

    def test_category_ci_normalization_and_snapshot_immutability(self):
        p1 = Product.objects.create(name="Masala Tea", category="Tea", price=Decimal("20.00"), cost_price=Decimal("8.00"), stock=50, is_active=True)
        Product.objects.create(name="Lemon tea", category="tea", price=Decimal("25.00"), cost_price=Decimal("9.00"), stock=50, is_active=True)

        bill_ctx = self.client.get(reverse("billing")).context
        cats = bill_ctx["categories"]
        self.assertEqual(len([c for c in cats if c.lower() == "tea"]), 1)

        menu_resp = self.client.get(reverse("menu_items"), {"category": "Tea"})
        self.assertEqual(menu_resp.context["items"].count(), 2)
        menu_html = menu_resp.content.decode("utf-8")
        # Verify price column is present (not missing td shifting cost into price!)
        self.assertIn("20.00", menu_html)
        self.assertIn("25.00", menu_html)

        # Create bill, then change product category -> report & CSV must keep historical snapshot "Tea"
        Shift.objects.create(opened_by=self.owner, opening_cash=Decimal("0.00"), status=Shift.STATUS_OPEN)
        save_resp = self.client.post(
            reverse("bill_create"),
            data=json.dumps({"items": [{"id": p1.id, "quantity": 2}], "payment_method": Bill.CASH, "discount": "0"}),
            content_type="application/json",
        )
        self.assertEqual(save_resp.status_code, 200)
        p1.category = "Archived Drinks"
        p1.save(update_fields=["category"])

        rep_resp = self.client.get(reverse("reports"), {"tab": "categories"})
        cat_names = [r["category"] for r in rep_resp.context["categories_report"]]
        self.assertIn("Tea", cat_names)
        self.assertNotIn("Archived Drinks", cat_names)

        dash_resp = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_resp.context["products_sold"][0]["menu_item__category"], "Tea")

        csv_resp = self.client.get(reverse("export_sales_csv"), {"tab": "sales"})
        csv_text = csv_resp.content.decode("utf-8")
        self.assertIn("Tea", csv_text)
        self.assertNotIn("Archived Drinks", csv_text)

    def test_csv_formula_escaping_multi_item_totals_zero_item_bill_and_profit_wastage(self):
        today = timezone.localdate()
        cust = Customer.objects.create(name="=CMD|'/C calc'!A0")
        p1 = Product.objects.create(name="+SUM(1,2)", category="-Snacks", price=Decimal("50.00"), cost_price=Decimal("20.00"))
        p2 = Product.objects.create(name="@Coffee", category="Drinks", price=Decimal("30.00"), cost_price=Decimal("10.00"))
        bill = Bill.objects.create(
            bill_number="20261127-7771",
            customer=cust,
            created_by=self.owner,
            subtotal=Decimal("80.00"),
            discount=Decimal("10.00"),
            grand_total=Decimal("70.00"),
            payment_method=Bill.CASH,
            status=Bill.STATUS_ACTIVE,
        )
        BillItem.objects.create(bill=bill, menu_item=p1, item_name=p1.name, category_snapshot=p1.category, price=p1.price, cost_price=p1.cost_price, quantity=Decimal("1.00"), total=Decimal("50.00"))
        BillItem.objects.create(bill=bill, menu_item=p2, item_name=p2.name, category_snapshot=p2.category, price=p2.price, cost_price=p2.cost_price, quantity=Decimal("1.00"), total=Decimal("30.00"))

        # 0-item active bill (edge case)
        Bill.objects.create(
            bill_number="20261127-7772",
            created_by=self.owner,
            subtotal=Decimal("15.00"),
            discount=Decimal("0.00"),
            grand_total=Decimal("15.00"),
            payment_method=Bill.UPI,
            status=Bill.STATUS_ACTIVE,
        )
        Wastage.objects.create(product=p1, quantity=Decimal("1.00"), cost=Decimal("20.00"), reason=Wastage.REASON_SPILLED, recorded_by=self.owner)

        sales_csv = self.client.get(reverse("export_sales_csv"), {"tab": "sales", "from_date": str(today), "to_date": str(today)}).content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(sales_csv)))
        header = rows[0]
        gt_idx = header.index("Grand Total")
        cust_idx = header.index("Customer Name")
        item_idx = header.index("Item Name")
        cat_idx = header.index("Category")

        # Multi-item bill must NOT double-count Grand Total; 0-item bill MUST be included
        bill_rows = [r for r in rows[1:] if len(r) == len(header) and r[0].startswith("20261127-777")]
        self.assertEqual(len(bill_rows), 3)
        summed_gt = sum(Decimal(r[gt_idx]) for r in bill_rows if r[gt_idx])
        self.assertEqual(summed_gt, Decimal("85.00"))

        # Formula injection prefixes escaped
        self.assertTrue(bill_rows[0][cust_idx].startswith("'=CMD"))
        self.assertTrue(bill_rows[0][item_idx].startswith("'+SUM"))
        self.assertTrue(bill_rows[0][cat_idx].startswith("'-Snacks"))
        self.assertTrue(bill_rows[1][item_idx].startswith("'@Coffee"))

        # Menu CSV also escapes formulas
        menu_csv = self.client.get(reverse("menu_items_export_csv")).content.decode("utf-8-sig")
        self.assertIn("'+SUM(1,2)", menu_csv)
        self.assertIn("'-Snacks", menu_csv)

        # Profit CSV includes Wastage column and matches net profit (70 - 30 - 10disc - 20wastage + 15(0-item) = 25? wait: revenue=items(80), cost=30, disc=10, exp=0, wast=20 => 20.00)
        profit_csv = self.client.get(reverse("export_sales_csv"), {"tab": "profit", "from_date": str(today), "to_date": str(today)}).content.decode("utf-8-sig")
        profit_rows = list(csv.reader(io.StringIO(profit_csv)))
        self.assertIn("Wastage", profit_rows[0])
        w_idx = profit_rows[0].index("Wastage")
        self.assertEqual(profit_rows[1][w_idx], "20.00")

        # Invalid date browser redirect vs AJAX 400
        bad_browser = self.client.get(reverse("export_sales_csv"), {"from_date": "bad-date"})
        self.assertEqual(bad_browser.status_code, 302)
        bad_ajax = self.client.get(reverse("export_sales_csv"), {"from_date": "bad-date"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(bad_ajax.status_code, 400)
        self.assertFalse(bad_ajax.json()["ok"])

    def test_non_finite_booleans_and_duplicate_seed_guards(self):
        Shift.objects.create(opened_by=self.owner, opening_cash=Decimal("0.00"), status=Shift.STATUS_OPEN)
        p = Product.objects.create(name="Coffee", category="Coffee", price=Decimal("30.00"), cost_price=Decimal("10.00"), stock=20)
        Product.objects.create(name="Coffee", category="Coffee", price=Decimal("35.00"), cost_price=Decimal("12.00"), stock=10)
        Customer.objects.create(name="Sharma Uncle", phone="1")
        Customer.objects.create(name="Sharma Uncle", phone="2")

        # seed_demo must succeed idempotently despite duplicate names
        call_command("seed_demo")

        # Boolean product_id / customer_id must be rejected cleanly with 400
        r_bool_prod = self.client.post(
            reverse("bill_create"),
            data=json.dumps({"items": [{"id": True, "quantity": 1}], "payment_method": Bill.CASH}),
            content_type="application/json",
        )
        self.assertEqual(r_bool_prod.status_code, 400)

        r_bool_cust = self.client.post(
            reverse("bill_create"),
            data=json.dumps({"items": [{"id": p.id, "quantity": 1}], "payment_method": Bill.CASH, "customer_id": True}),
            content_type="application/json",
        )
        self.assertEqual(r_bool_cust.status_code, 400)

        # Bulk price rejects NaN & Infinity & extreme percentages
        for bad_val in ["NaN", "Infinity", "-Infinity", "1e1000", "-150%"]:
            r_bulk = self.client.post(
                reverse("menu_items_bulk_price"),
                data=json.dumps({"action": "preview", "item_ids": [p.id], "value": bad_val}),
                content_type="application/json",
            )
            self.assertEqual(r_bulk.status_code, 400, msg=f"Bulk accepted bad value {bad_val}")

        # CSV import rejects NaN and updates duplicate Coffee safely without MultipleObjectsReturned
        bad_csv = SimpleUploadedFile("bad.csv", b"name,category,price,cost\nLatte,Coffee,NaN,10\n", content_type="text/csv")
        self.assertEqual(self.client.post(reverse("menu_items_import_csv"), {"csv_file": bad_csv}).status_code, 400)

        dup_csv = SimpleUploadedFile("dup.csv", b"name,category,price,cost\nCoffee,Coffee,40.00,15.00\n", content_type="text/csv")
        self.assertEqual(self.client.post(reverse("menu_items_import_csv"), {"csv_file": dup_csv}).status_code, 302)

        # Recipe 4-decimal precision preserved & NaN rejected
        si = StockItem.objects.create(name="Milk", unit="L", current_qty=Decimal("10.00"), cost_per_unit=Decimal("60.00"))
        self.client.post(
            reverse("menu_item_edit", args=[p.id]),
            data={
                "name": "Coffee",
                "category": "Coffee",
                "price": "30.00",
                "cost_price": "10.00",
                "stock": "20",
                "is_active": "on",
                "has_recipe_form": "1",
                "recipe_stock_item": [str(si.id)],
                "recipe_qty": ["0.0150"],
            },
        )
        self.assertEqual(RecipeLine.objects.get(product=p, stock_item=si).qty_per_unit, Decimal("0.0150"))

    def test_billing_history_date_errors_wastage_protect_msg_and_khata_ajax_errors(self):
        # Billing history bad from_date / inverted range flashes error
        r_bad = self.client.get(reverse("billing_history"), {"from_date": "not-a-date"}, follow=True)
        self.assertContains(r_bad, "Enter a valid date")
        r_inv = self.client.get(reverse("billing_history"), {"from_date": "2026-11-28", "to_date": "2026-11-20"})
        self.assertContains(r_inv, "From date cannot be after To date.")

        # Reports empty range shows neutral info alert (not red alert-error)
        rep_empty = self.client.get(reverse("reports"), {"from_date": "2020-01-01", "to_date": "2020-01-01"})
        html = rep_empty.content.decode("utf-8")
        self.assertIn('<div class="alert alert-info">No active sales data found', html)
        self.assertNotIn('<div class="alert alert-error">No active sales data found', html)

        # IST late-night boundary (23:55 local = 18:25 UTC) must belong to today, not tomorrow
        tz = timezone.get_current_timezone()
        today = timezone.localdate()
        late_ist = timezone.make_aware(datetime.combine(today, time(23, 55)), tz)
        p_late = Product.objects.create(name="Night Chai", category="Tea", price=Decimal("30.00"), cost_price=Decimal("10.00"))
        late_bill = Bill.objects.create(
            bill_number="20261127-9991",
            created_by=self.owner,
            subtotal=Decimal("30.00"),
            discount=Decimal("0.00"),
            grand_total=Decimal("30.00"),
            payment_method=Bill.CASH,
            status=Bill.STATUS_ACTIVE,
            created_at=late_ist,
        )
        BillItem.objects.create(bill=late_bill, menu_item=p_late, item_name="Night Chai", category_snapshot="Tea", price=Decimal("30.00"), cost_price=Decimal("10.00"), quantity=Decimal("1.00"), total=Decimal("30.00"))
        Wastage.objects.create(product=p_late, quantity=Decimal("1.00"), cost=Decimal("10.00"), reason=Wastage.REASON_SPILLED, recorded_by=self.owner, created_at=late_ist)
        self.assertEqual(self.client.get(reverse("billing_history"), {"from_date": str(today), "to_date": str(today)}).context["totals"]["bills_count"], 1)
        self.assertEqual(self.client.get(reverse("reports"), {"from_date": str(today), "to_date": str(today)}).context["total_bills"], 1)
        self.assertEqual(self.client.get(reverse("daily_summary"), {"date": str(today)}).context["total_bills"], 1)
        self.assertEqual(self.client.get(reverse("wastage"), {"from_date": str(today), "to_date": str(today)}).context["total_count"], 1)

        # Wastage-only block gives accurate message (not "used in existing sales")
        prod_w = Product.objects.create(name="Wasted Muffin", category="Bakery", price=Decimal("60.00"), cost_price=Decimal("20.00"))
        Wastage.objects.create(product=prod_w, quantity=Decimal("1.00"), cost=Decimal("20.00"), reason=Wastage.REASON_EXPIRED, recorded_by=self.owner)
        r_wdel = self.client.post(reverse("menu_item_delete", args=[prod_w.id]), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r_wdel.status_code, 400)
        self.assertIn("wastage history", r_wdel.json()["error"].lower())

        # Khata AJAX overpayment returns JSON 400 instead of 302 redirect
        cust = Customer.objects.create(name="Raju", opening_balance=Decimal("50.00"))
        r_over = self.client.post(
            reverse("khata_payment", args=[cust.id]),
            {"amount": "90.00", "method": "CASH"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_over.status_code, 400)
        self.assertFalse(r_over.json()["ok"])

        # Add menu item form eyebrow is not hardcoded "Edit catalog"
        add_html = self.client.get(reverse("menu_item_create")).content.decode("utf-8")
        self.assertNotIn("Edit catalog", add_html)

        # Deprecated templates/pos/pos.html does not exist
        self.assertFalse((Path(settings.BASE_DIR) / "templates" / "pos" / "pos.html").exists())

    def test_report_charts_media_serving_roles_post_and_khata_void_stock(self):
        import importlib
        import cafe_pos.urls as root_urls

        Shift.objects.create(opened_by=self.owner, opening_cash=Decimal("100.00"), status=Shift.STATUS_OPEN)
        p = Product.objects.create(
            name="Chai Gold",
            category="Tea",
            price=Decimal("25.00"),
            cost_price=Decimal("10.00"),
            stock=10,
            stock_tracked=True,
        )
        cust = Customer.objects.create(name="Kiran", credit_limit=Decimal("60.00"))

        # 1. Atomic KHATA checkout consolidating duplicate product lines + credit limit guard
        bad_khata = self.client.post(
            reverse("bill_create"),
            data=json.dumps({"items": [{"id": p.id, "quantity": 3}], "payment_method": Bill.KHATA, "customer_id": cust.id}),
            content_type="application/json",
        )
        self.assertEqual(bad_khata.status_code, 400)
        p.refresh_from_db()
        self.assertEqual(p.stock, 10)

        ok_resp = self.client.post(
            reverse("bill_create"),
            data=json.dumps({
                "items": [{"id": p.id, "quantity": 1}, {"id": p.id, "quantity": 1}],
                "payment_method": Bill.KHATA,
                "customer_id": cust.id,
            }),
            content_type="application/json",
        )
        self.assertEqual(ok_resp.status_code, 200)
        bill_id = ok_resp.json()["bill_id"]
        p.refresh_from_db()
        cust.refresh_from_db()
        self.assertEqual(p.stock, 8)
        self.assertEqual(cust.balance, Decimal("50.00"))

        # 2. Report chart context arrays must be raw lists (not double-JSON-encoded strings)
        for tab in ("sales", "payments", "hourly"):
            rep = self.client.get(reverse("reports"), {"tab": tab})
            self.assertEqual(rep.status_code, 200)
            self.assertIsInstance(rep.context["sales_chart_labels"], list)
            self.assertIsInstance(rep.context["sales_chart_values"], list)
            self.assertIsInstance(rep.context["payment_chart_labels"], list)
            self.assertIsInstance(rep.context["payment_chart_values"], list)
            self.assertIsInstance(rep.context["hourly_labels"], list)
            self.assertIsInstance(rep.context["hourly_values"], list)
        sales_html = self.client.get(reverse("reports"), {"tab": "sales"}).content.decode("utf-8")
        self.assertIn('<script id="sales-chart-labels" type="application/json">[', sales_html)

        # 3. Voiding bill restores stock and reverses Khata balance cleanly
        void_resp = self.client.post(reverse("bill_void", args=[bill_id]), {"void_reason": "Test reversal"})
        self.assertEqual(void_resp.status_code, 302)
        p.refresh_from_db()
        cust.refresh_from_db()
        bill_obj = Bill.objects.get(pk=bill_id)
        self.assertEqual(bill_obj.status, Bill.STATUS_VOID)
        self.assertEqual(p.stock, 10)
        self.assertEqual(cust.balance, Decimal("0.00"))

        # 4. Media serving under DEBUG=False + SERVE_MEDIA=True
        from django.urls import clear_url_caches
        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(DEBUG=False, SERVE_MEDIA=True, MEDIA_ROOT=tmp_media):
                importlib.reload(root_urls)
                clear_url_caches()
                pm = None
                media_resp = None
                try:
                    img = SimpleUploadedFile("chai.png", make_test_png_bytes(), content_type="image/png")
                    pm = Product.objects.create(name="Media Chai", category="Tea", price=Decimal("20.00"), image=img)
                    media_resp = self.client.get(pm.image.url)
                    self.assertEqual(media_resp.status_code, 200)
                finally:
                    if media_resp is not None:
                        media_resp.close()
                    if pm is not None and pm.image:
                        pm.image.close()
            importlib.reload(root_urls)
            clear_url_caches()

        # 5. Auth, Role RBAC (Cashier vs Owner), and POST-only guards
        anon = Client()
        self.assertEqual(anon.get(reverse("billing")).status_code, 302)
        self.assertEqual(anon.get(reverse("settings")).status_code, 302)

        cashier_grp, _ = Group.objects.get_or_create(name="Cashier")
        cashier = User.objects.create_user(username="audit_cashier_rbac", password="Password123!")
        cashier.groups.add(cashier_grp)
        c_client = Client()
        c_client.force_login(cashier)
        self.assertEqual(c_client.get(reverse("billing")).status_code, 200)
        self.assertEqual(c_client.get(reverse("settings")).status_code, 403)
        self.assertEqual(c_client.get(reverse("staff_list")).status_code, 403)
        self.assertEqual(c_client.get(reverse("audit_logs")).status_code, 403)
        self.assertEqual(c_client.get(reverse("export_sales_csv")).status_code, 403)

        self.assertEqual(self.client.get(reverse("bill_create")).status_code, 405)
        self.assertEqual(self.client.get(reverse("menu_item_toggle_active", args=[p.id])).status_code, 405)
        # Non-mutating GET redirects (preserving existing form-redirect compatibility without mutating state)
        self.assertEqual(self.client.get(reverse("bill_void", args=[bill_id])).status_code, 302)
        self.assertEqual(self.client.get(reverse("menu_item_delete", args=[p.id])).status_code, 302)
        self.assertTrue(Product.objects.filter(pk=p.id).exists())
        self.assertEqual(self.client.get(reverse("khata_payment", args=[cust.id])).status_code, 302)

    def test_dashboard_khata_parity_large_int_guards_toggle_duplicate_ci_rename_and_badges(self):
        # 1. Dashboard total_outstanding must sum ONLY active positive dues (ignore advances & archived)
        Customer.objects.create(name="Adv Cust", opening_balance=Decimal("-565.00"), is_active=True)
        Customer.objects.create(name="Due Cust", opening_balance=Decimal("250.00"), is_active=True)
        Customer.objects.create(name="Arch Due", opening_balance=Decimal("999.00"), is_active=False)

        dash_resp = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertEqual(dash_resp.context["total_outstanding"], Decimal("250.00"))

        # Customers & Customer Detail badges + Bill Generated Successfully (?created=1)
        custs_html = self.client.get(reverse("customers")).content.decode("utf-8")
        self.assertIn("Advance", custs_html)
        self.assertIn("Due", custs_html)

        adv_c = Customer.objects.get(name="Adv Cust")
        cd_html = self.client.get(reverse("customer_detail", args=[adv_c.id])).content.decode("utf-8")
        self.assertIn("Advance", cd_html)

        p = Product.objects.create(name="Tea A", category="Tea", price=Decimal("20.00"), cost_price=Decimal("10.00"), shortcut_key="T1", is_active=True)
        Product.objects.create(name="Tea b", category="tea", price=Decimal("22.00"), cost_price=Decimal("10.00"), is_active=True)
        b = Bill.objects.create(
            bill_number="20261130-0001",
            created_by=self.owner,
            subtotal=Decimal("20.00"),
            discount=Decimal("0.00"),
            grand_total=Decimal("20.00"),
            payment_method=Bill.CASH,
            status=Bill.STATUS_ACTIVE,
        )
        self.assertNotIn("Bill Generated Successfully", self.client.get(reverse("bill_detail", args=[b.id])).content.decode("utf-8"))
        self.assertIn("Bill Generated Successfully", self.client.get(reverse("bill_detail", args=[b.id]), {"created": "1"}).content.decode("utf-8"))

        # 2. Large integer & invalid month query params must never crash 500 OverflowError
        big = "99999999999999999999999"
        for url in [
            f"{reverse('billing_history')}?cashier={big}",
            f"{reverse('expenses')}?category={big}",
            f"{reverse('expenses')}?month={big}-1",
            f"{reverse('expenses')}?month=2026-13",
            f"{reverse('audit_logs')}?user={big}",
            f"{reverse('purchases')}?supplier={big}",
        ]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, msg=f"Failed on {url}")

        self.assertEqual(
            self.client.post(reverse("menu_item_reorder"), data=json.dumps({"order": [big]}), content_type="application/json").status_code,
            200,
        )
        self.assertEqual(
            self.client.post(reverse("menu_items_bulk_price"), data=json.dumps({"item_ids": [big], "value": "10"}), content_type="application/json").status_code,
            400,
        )

        # 3. Toggle active on inactive item with conflicting active shortcut returns clean error (not 500 IntegrityError)
        inactive_conflict = Product.objects.create(name="Tea Inactive", category="Tea", price=Decimal("25.00"), shortcut_key="T1", is_active=False)
        tog_html = self.client.post(reverse("menu_item_toggle_active", args=[inactive_conflict.id]), follow=True)
        self.assertEqual(tog_html.status_code, 200)
        self.assertContains(tog_html, "shortcut key")
        inactive_conflict.refresh_from_db()
        self.assertFalse(inactive_conflict.is_active)

        tog_ajax = self.client.post(
            reverse("menu_item_toggle_active", args=[inactive_conflict.id]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(tog_ajax.status_code, 400)
        self.assertFalse(tog_ajax.json()["ok"])

        # 4. Duplicate via HTML form redirects with flash error on shortcut collision (not raw 400 JSON)
        dup_html = self.client.post(reverse("menu_item_duplicate", args=[p.id]), follow=True)
        self.assertEqual(dup_html.status_code, 200)
        self.assertContains(dup_html, "already in use")
        dup_ajax = self.client.post(reverse("menu_item_duplicate", args=[p.id]), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(dup_ajax.status_code, 400)

        # 5. Case-insensitive category_rename updates both "Tea" and "tea"
        ren_resp = self.client.post(reverse("category_rename"), {"old_category": "Tea", "new_category": "Hot Tea"})
        self.assertEqual(ren_resp.status_code, 302)
        self.assertEqual(Product.objects.filter(category="Hot Tea").count(), 3)

        # 6. Wastage overflow cost guard
        w_resp = self.client.post(
            reverse("wastage_create"),
            {"product": p.id, "quantity": "99999999.00", "reason": Wastage.REASON_SPILLED},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(w_resp.status_code, 400)

        # 7. Khata >50 customers multi-page & ?q= search aggregate branch
        for idx in range(55):
            Customer.objects.create(name=f"BatchCust {idx:02d}", opening_balance=Decimal("10.00"))
        k_page2 = self.client.get(reverse("khata"), {"page": 2})
        self.assertEqual(k_page2.status_code, 200)
        self.assertEqual(k_page2.context["total_outstanding"], Decimal("800.00"))
        k_search = self.client.get(reverse("khata"), {"q": "BatchCust"})
        self.assertEqual(k_search.status_code, 200)
        self.assertEqual(k_search.context["total_outstanding"], Decimal("800.00"))
