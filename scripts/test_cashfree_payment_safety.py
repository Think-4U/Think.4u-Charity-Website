"""Cashfree donation safety tests (no network, no production database, no real credentials).

Run with:
    .venv/Scripts/python.exe scripts/test_cashfree_payment_safety.py
"""
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Force no-op database and no gateway credentials before importing app.
os.environ["DATABASE_URL"] = ""
os.environ["CASHFREE_APP_ID"] = ""
os.environ["CASHFREE_SECRET_KEY"] = ""
os.environ["RAZOR_KEY_ID"] = ""
os.environ["RAZOR_KEY_SECRET"] = ""

import app as app_module  # noqa: E402
from payment_gateways.cashfree_gateway import CashfreeGateway, _amount_to_paise  # noqa: E402


class FakeResponse:
    def __init__(self, data=None, count=None):
        self.data = list(data or [])
        self.count = count if count is not None else len(self.data)


class FakeQuery:
    def __init__(self, fake_db, table_name):
        self.db = fake_db
        self.table_name = table_name
        self.op = "select"
        self.columns = "*"
        self.payload = None
        self.filters = []
        self.in_filters = []
        self.limit_n = None

    def select(self, columns="*", count=None):
        self.op = "select"
        self.columns = columns
        return self

    def insert(self, payload):
        self.op = "insert"
        self.payload = payload
        return self

    def update(self, payload):
        self.op = "update"
        self.payload = payload
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def in_(self, column, values):
        self.in_filters.append((column, list(values)))
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, n):
        self.limit_n = int(n)
        return self

    def _matches(self, row):
        for col, val in self.filters:
            if str(row.get(col)) != str(val):
                return False
        for col, values in self.in_filters:
            if row.get(col) not in values:
                return False
        return True

    def execute(self):
        with self.db.lock:
            store = self.db.store(self.table_name)
            if self.op == "select":
                rows = [dict(r) for r in store if self._matches(r)]
                if self.limit_n is not None:
                    rows = rows[: self.limit_n]
                return FakeResponse(rows, len(rows))
            if self.op == "insert":
                row = dict(self.payload)
                row.setdefault("id", self.db.next_id(self.table_name))
                store.append(row)
                return FakeResponse([dict(row)])
            if self.op == "update":
                updated = []
                for row in store:
                    if self._matches(row):
                        row.update(self.payload)
                        updated.append(dict(row))
                return FakeResponse(updated)
            if self.op == "delete":
                removed = [r for r in store if self._matches(r)]
                store[:] = [r for r in store if not self._matches(r)]
                return FakeResponse(removed)
            return FakeResponse([])


class FakeDB:
    """In-memory stand-in for NeonClient with atomic conditional SQL operations."""

    COLUMN_MAP = {
        "donations": {
            "id", "uuid", "user_id", "name", "email", "phone", "address", "amount", "currency",
            "donation_ref", "donation_number", "purpose_type", "purpose_id", "purpose_label",
            "razorpay_order_id", "razorpay_payment_id", "razorpay_signature", "cf_order_id",
            "cf_payment_id", "payment_session_id", "payment_method", "status", "failure_reason",
            "gateway_response", "paid_at", "failed_at", "abandoned_at", "receipt_emailed",
            "verified_at", "created_at", "updated_at",
        },
        "payment_attempts": {
            "id", "uuid", "donation_id", "gateway", "order_id", "cf_payment_id", "payment_status",
            "payment_amount_paise", "payment_currency", "payment_method", "payment_group",
            "payment_message", "bank_reference", "payment_time", "gateway_response",
            "created_at", "updated_at",
        },
        "webhook_events": {
            "id", "uuid", "gateway", "event_type", "idempotency_key", "webhook_version",
            "webhook_attempt", "order_id", "cf_payment_id", "donation_id", "event_time",
            "processing_status", "processing_error", "payload_summary", "received_at",
            "processed_at", "updated_at",
        },
        "notifications": {"id", "uuid", "user_id", "title", "body", "is_read", "created_at"},
        "fundraisers": {
            "id", "uuid", "title", "description", "image_url", "target_amount",
            "raised_amount", "status", "created_at", "updated_at",
        },
        "users": {"id", "email", "name", "is_admin", "role", "phone", "address"},
    }

    def __init__(self):
        self.lock = threading.RLock()
        self._ids = {}
        self.donations = {}
        self.payment_attempts = []
        self.webhook_events = []
        self.notifications = []
        self.fundraisers = {}
        self.users = []

    def store(self, name):
        if name == "donations":
            return list(self.donations.values())
        if name == "payment_attempts":
            return self.payment_attempts
        if name == "webhook_events":
            return self.webhook_events
        if name == "notifications":
            return self.notifications
        if name == "fundraisers":
            return list(self.fundraisers.values())
        if name == "users":
            return self.users
        raise KeyError(name)

    def next_id(self, name):
        if name == "donations":
            ids = list(self.donations.keys()) or [0]
            return max(ids) + 1
        if name == "fundraisers":
            ids = list(self.fundraisers.keys()) or [0]
            return max(ids) + 1
        self._ids[name] = self._ids.get(name, 0) + 1
        return self._ids[name]

    def add_donation(self, **overrides):
        row = {
            "id": 1,
            "user_id": None,
            "name": "Test Donor",
            "email": "",
            "phone": "",
            "address": "",
            "amount": 10000,
            "currency": "INR",
            "donation_ref": "T4U-TEST-000001",
            "donation_number": 1,
            "purpose_type": "self",
            "purpose_id": "",
            "purpose_label": "Test Donation",
            "razorpay_order_id": "CF_TEST_1",
            "cf_order_id": "CF_TEST_1",
            "cf_payment_id": None,
            "razorpay_payment_id": None,
            "status": "pending",
            "failure_reason": None,
            "receipt_emailed": False,
            "paid_at": None,
            "verified_at": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        row.update(overrides)
        self.donations[row["id"]] = row
        return row

    def table(self, name):
        return FakeQuery(self, name)

    def _adapt_sql_params(self, params):
        """Reject parameters psycopg2 cannot adapt, such as raw dicts for JSONB."""
        import psycopg2.extensions as pg_ext
        from psycopg2.extras import Json as PgJson
        adapted = []
        for param in params:
            pg_ext.adapt(param)
            adapted.append(json.dumps(param.adapted) if isinstance(param, PgJson) else param)
        return adapted

    def execute_sql(self, sql, params=None):
        s = re.sub(r"\s+", " ", sql).strip()
        params = self._adapt_sql_params(list(params or []))
        with self.lock:
            if "FROM information_schema.columns" in s:
                table = params[0] if params else ""
                return [{"column_name": c} for c in sorted(self.COLUMN_MAP.get(table, set()))]

            if s.startswith("SELECT id, processing_status FROM public.webhook_events"):
                key = params[0]
                for row in self.webhook_events:
                    if row.get("idempotency_key") == key:
                        return [{"id": row["id"], "processing_status": row.get("processing_status")}]
                return []

            if s.startswith("SELECT id FROM public.webhook_events WHERE idempotency_key"):
                key = params[0]
                for row in self.webhook_events:
                    if row.get("idempotency_key") == key:
                        return [{"id": row["id"]}]
                return []

            if s.startswith("SELECT id FROM public.payment_attempts"):
                order_id, cf_pid = params[0], params[1]
                for row in self.payment_attempts:
                    if row.get("order_id") == order_id and row.get("cf_payment_id") == cf_pid:
                        return [{"id": row["id"]}]
                return []

            if s.startswith("UPDATE public.donations SET"):
                if "SET receipt_emailed = TRUE" in s:
                    did = params[0]
                    row = self.donations.get(did)
                    if row and str(row.get("status") or "").lower() == "paid" and not row.get("receipt_emailed"):
                        row["receipt_emailed"] = True
                        return [{"id": did}]
                    return []
                if s.startswith("UPDATE public.donations SET receipt_emailed = FALSE"):
                    did = params[0]
                    row = self.donations.get(did)
                    if row:
                        row["receipt_emailed"] = False
                        return [{"id": did}]
                    return []
                match = re.match(
                    r"UPDATE public\.donations SET (.+?) WHERE id = %s AND (.+?) RETURNING \*$", s
                )
                if not match:
                    raise AssertionError(f"Unexpected donation SQL: {s}")
                set_part, condition = match.groups()
                cols = re.findall(r'"([a-z_]+)" = %s', set_part)
                values = params[: len(cols)]
                did = params[len(cols)]
                row = self.donations.get(did)
                if not row:
                    return []
                status = str(row.get("status") or "").lower()
                if condition == "LOWER(COALESCE(status, '')) <> 'paid'":
                    allowed = status != "paid"
                elif condition == "LOWER(COALESCE(status, '')) = 'pending'":
                    allowed = status == "pending"
                else:
                    raise AssertionError(f"Unexpected condition: {condition}")
                if not allowed:
                    return []
                row.update(dict(zip(cols, values)))
                return [dict(row)]

            if s.startswith("INSERT INTO public.payment_attempts"):
                match = re.match(
                    r"INSERT INTO public\.payment_attempts \((.+?)\) VALUES \((.+?)\)(.*)$", s
                )
                if not match:
                    raise AssertionError(f"Unexpected attempt SQL: {s}")
                cols = [c.strip().strip('"') for c in match.group(1).split(",")]
                values = params[: len(cols)]
                data = dict(zip(cols, values))
                if "ON CONFLICT (order_id, cf_payment_id)" in s:
                    for row in self.payment_attempts:
                        if (
                            row.get("order_id") == data.get("order_id")
                            and row.get("cf_payment_id")
                            and row.get("cf_payment_id") == data.get("cf_payment_id")
                        ):
                            for key, value in data.items():
                                if key != "created_at":
                                    row[key] = value
                            return [{"id": row["id"]}]
                data["id"] = self.next_id("payment_attempts")
                self.payment_attempts.append(data)
                return [{"id": data["id"]}]

            raise AssertionError(f"Unexpected SQL in fake DB: {s}")


def make_paid_fields():
    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "status": "paid",
        "cf_payment_id": "pay_1",
        "razorpay_payment_id": "pay_1",
        "paid_at": now_iso,
        "verified_at": now_iso,
        "updated_at": now_iso,
        "failure_reason": None,
    }


class PaymentSafetyTests(unittest.TestCase):
    def setUp(self):
        app_module._TABLE_COLUMNS_CACHE.clear()
        self._orig_db = app_module.db
        self._orig_supabase = app_module.supabase
        self.fake = FakeDB()
        app_module.db = self.fake
        app_module.supabase = self.fake

    def tearDown(self):
        app_module.db = self._orig_db
        app_module.supabase = self._orig_supabase
        app_module._TABLE_COLUMNS_CACHE.clear()

    def test_exact_amount_validation_decimal(self):
        check = app_module.verify_exact_payment_amounts
        self.assertEqual(check(10000, "INR", 10000, 10000, "INR", "INR"), (True, ""))
        ok, reason = check(10000, "INR", 9999, 10000, "INR", "INR")
        self.assertFalse(ok)
        self.assertIn("Underpayment", reason)
        ok, reason = check(10000, "INR", 10000, 9999, "INR", "INR")
        self.assertFalse(ok)
        self.assertIn("Underpayment", reason)
        ok, reason = check(10000, "INR", 10001, 10000, "INR", "INR")
        self.assertFalse(ok)
        self.assertIn("Overpayment", reason)
        ok, reason = check(10000, "INR", 10000, 10001, "INR", "INR")
        self.assertFalse(ok)
        self.assertIn("Overpayment", reason)
        for order_amount, payment_amount in ((None, 10000), (10000, None), ("", 10000), (10000, "")):
            ok, reason = check(10000, "INR", order_amount, payment_amount, "INR", "INR")
            self.assertFalse(ok)
            self.assertIn("missing", reason.lower())
        ok, reason = check(10000, "INR", 10000, 10000, "USD", "USD")
        self.assertFalse(ok)
        self.assertIn("Currency mismatch", reason)
        ok, reason = check(10000, "INR", 10000, 10000, "INR", "USD")
        self.assertFalse(ok)
        self.assertIn("Currency mismatch", reason)
        ok, reason = check(10000, "USD", 10000, 10000, "INR", "INR")
        self.assertFalse(ok)
        self.assertIn("Currency mismatch", reason)
        ok, reason = check(10000, "INR", 10000, 10000, "INR", "")
        self.assertFalse(ok)
        self.assertIn("Currency mismatch", reason)

    def test_amount_to_paise_uses_decimal(self):
        self.assertEqual(app_module.amount_to_paise("170.00"), 17000)
        self.assertEqual(app_module.amount_to_paise(100), 10000)
        self.assertIsNone(app_module.amount_to_paise("170.005"))
        self.assertIsNone(app_module.amount_to_paise("abc"))
        self.assertIsNone(app_module.amount_to_paise(None))
        self.assertIsNone(app_module.amount_to_paise(True))
        self.assertEqual(_amount_to_paise("100.00"), 10000)
        self.assertIsNone(_amount_to_paise("100.001"))
        self.assertIsNone(_amount_to_paise("-5"))

    def test_two_simultaneous_success_webhooks_single_transition_and_effects(self):
        self.fake.add_donation(
            id=1,
            user_id=2,
            email="",
            purpose_type="fundraiser",
            purpose_id="1",
        )
        self.fake.fundraisers[1] = {"id": 1, "raised_amount": 100.0, "status": "active"}
        barrier = threading.Barrier(2)
        winners = []
        errors = []

        def worker():
            try:
                barrier.wait(timeout=5)
                rows = app_module.transition_donation_to_paid(1, make_paid_fields())
                if rows:
                    with self.fake.lock:
                        winners.append(rows[0]["id"])
                    app_module.apply_paid_donation_effects(rows[0])
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.fake.donations[1]["status"], "paid")
        self.assertEqual(self.fake.fundraisers[1]["raised_amount"], 200.0)
        self.assertEqual(len([n for n in self.fake.notifications if n.get("user_id") == 2]), 1)

    def test_repeated_success_webhook_does_not_duplicate_effects(self):
        self.fake.add_donation(id=1, user_id=2, email="", purpose_type="fundraiser", purpose_id="1")
        self.fake.fundraisers[1] = {"id": 1, "raised_amount": 50.0, "status": "active"}
        first = app_module.transition_donation_to_paid(1, make_paid_fields())
        self.assertEqual(len(first), 1)
        app_module.apply_paid_donation_effects(first[0])
        second = app_module.transition_donation_to_paid(1, make_paid_fields())
        self.assertEqual(second, [])
        self.assertEqual(self.fake.fundraisers[1]["raised_amount"], 150.0)
        self.assertEqual(len(self.fake.notifications), 1)

    def test_failed_webhook_after_success_never_downgrades(self):
        self.fake.add_donation(id=1, status="paid", cf_payment_id="pay_1")
        fail_fields = app_module.donation_failure_fields("Failed later", payment_id="pay_2", status="failed")
        rows = app_module.update_donation_if_pending(1, fail_fields)
        self.assertEqual(rows, [])
        self.assertEqual(self.fake.donations[1]["status"], "paid")
        self.assertEqual(self.fake.donations[1]["cf_payment_id"], "pay_1")

    def test_receipt_claim_blocks_duplicates_and_allows_retry(self):
        self.fake.add_donation(id=1, status="paid", email="donor@example.com")
        self.assertTrue(app_module.claim_donation_receipt_email(1))
        self.assertFalse(app_module.claim_donation_receipt_email(1))
        self.assertTrue(self.fake.donations[1]["receipt_emailed"])
        app_module.release_donation_receipt_email_claim(1)
        self.assertFalse(self.fake.donations[1]["receipt_emailed"])
        self.assertTrue(app_module.claim_donation_receipt_email(1))
        self.assertTrue(self.fake.donations[1]["receipt_emailed"])

    def test_receipt_email_failure_releases_claim_for_retry(self):
        self.fake.add_donation(id=1, status="paid", email="donor@example.com", amount=10000)
        donation = dict(self.fake.donations[1])
        attempts = []
        original_send = app_module.send_email_sync
        original_pdf = app_module.generate_receipt_pdf
        original_qr = app_module.generate_qr
        original_render = app_module.render_template

        def fake_send(subject, recipients, html, attachments=None):
            attempts.append(1)
            if len(attempts) == 1:
                return False, "smtp down"
            return True, None

        app_module.send_email_sync = fake_send
        app_module.generate_receipt_pdf = lambda ctx: b"%PDF-1.4"
        app_module.generate_qr = lambda url: "QR"
        app_module.render_template = lambda *a, **k: "<html>ok</html>"
        try:
            with app_module.app.test_request_context("/"):
                self.assertFalse(app_module.send_donation_receipt_email_if_needed(dict(donation)))
                self.assertFalse(self.fake.donations[1]["receipt_emailed"])
                self.assertTrue(app_module.send_donation_receipt_email_if_needed(dict(donation)))
                self.assertTrue(self.fake.donations[1]["receipt_emailed"])
                self.assertFalse(app_module.send_donation_receipt_email_if_needed(dict(donation)))
            self.assertEqual(len(attempts), 2)
        finally:
            app_module.send_email_sync = original_send
            app_module.generate_receipt_pdf = original_pdf
            app_module.generate_qr = original_qr
            app_module.render_template = original_render

    def test_concurrent_receipt_send_only_one_email(self):
        self.fake.add_donation(id=1, status="paid", email="donor@example.com", amount=10000)
        donation = dict(self.fake.donations[1])
        sent = []
        original_send = app_module.send_email_sync
        original_pdf = app_module.generate_receipt_pdf
        original_qr = app_module.generate_qr
        original_render = app_module.render_template

        def fake_send(subject, recipients, html, attachments=None):
            time.sleep(0.05)
            with self.fake.lock:
                sent.append(1)
            return True, None

        app_module.send_email_sync = fake_send
        app_module.generate_receipt_pdf = lambda ctx: b"%PDF-1.4"
        app_module.generate_qr = lambda url: "QR"
        app_module.render_template = lambda *a, **k: "<html>ok</html>"
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait(timeout=5)
            with app_module.app.test_request_context("/"):
                results.append(app_module.send_donation_receipt_email_if_needed(dict(donation)))

        try:
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(sorted(results), [False, True])
            self.assertEqual(len(sent), 1)
        finally:
            app_module.send_email_sync = original_send
            app_module.generate_receipt_pdf = original_pdf
            app_module.generate_qr = original_qr
            app_module.render_template = original_render

    def test_payment_attempts_deduplicate_and_keep_multiple_attempts(self):
        self.fake.add_donation(id=1)
        first_id = app_module.record_payment_attempt(
            donation_id=1,
            order_id="CF_TEST_1",
            cf_payment_id="pay_1",
            payment_status="PENDING",
            payment_amount_paise=10000,
            payment_currency="INR",
            gateway_response={"step": 1},
        )
        second_id = app_module.record_payment_attempt(
            donation_id=1,
            order_id="CF_TEST_1",
            cf_payment_id="pay_1",
            payment_status="SUCCESS",
            payment_amount_paise=10000,
            payment_currency="INR",
            gateway_response={"step": 2},
        )
        self.assertIsNotNone(first_id)
        self.assertEqual(first_id, second_id)
        self.assertEqual(len(self.fake.payment_attempts), 1)
        self.assertEqual(self.fake.payment_attempts[0]["payment_status"], "SUCCESS")
        third_id = app_module.record_payment_attempt(
            donation_id=1,
            order_id="CF_TEST_1",
            cf_payment_id="pay_2",
            payment_status="FAILED",
            payment_amount_paise=10000,
            payment_currency="INR",
        )
        self.assertNotEqual(first_id, third_id)
        self.assertEqual(len(self.fake.payment_attempts), 2)

    def test_webhook_fallback_idempotency_key(self):
        build = app_module.build_webhook_idempotency_key
        key1 = build("PAYMENT_SUCCESS_WEBHOOK", "CF_1", "pay_1", "2026-01-01T00:00:00Z")
        key2 = build("PAYMENT_SUCCESS_WEBHOOK", "CF_1", "pay_1", "2026-01-01T00:00:00Z")
        key3 = build("PAYMENT_SUCCESS_WEBHOOK", "CF_1", "pay_2", "2026-01-01T00:00:00Z")
        self.assertTrue(key1)
        self.assertEqual(key1, key2)
        self.assertNotEqual(key1, key3)
        self.assertEqual(build("PAYMENT_SUCCESS_WEBHOOK", header_key="abc"), "abc")

    def test_webhook_route_success_duplicate_and_failed_after_success(self):
        self.fake.add_donation(
            id=1, status="pending", amount=10000, currency="INR", email="",
            razorpay_order_id="CF_TEST_1", cf_order_id="CF_TEST_1",
        )
        effects = []

        class FakeGateway:
            gateway_id = "cashfree"
            gateway_name = "Cashfree"

            def __init__(self, result):
                self.result = result

            def verify_webhook(self, headers, raw_body):
                return dict(self.result)

        success_result = {
            "verified": True,
            "is_health_alert": False,
            "order_id": "CF_TEST_1",
            "payment_id": "pay_1",
            "payment_status": "SUCCESS",
            "status": "PAID",
            "event_type": "PAYMENT_SUCCESS_WEBHOOK",
            "event_time": "2026-01-01T00:00:00Z",
            "webhook_version": "2023-08-01",
            "webhook_attempt": 1,
            "idempotency_key": "",
            "order_amount_paise": 10000,
            "order_currency": "INR",
            "payment_amount_paise": 10000,
            "payment_currency": "INR",
            "payment_group": "upi",
            "payment_message": "",
            "bank_reference": "",
            "payment_time": "2026-01-01T00:00:00Z",
            "raw_data": {"type": "PAYMENT_SUCCESS_WEBHOOK"},
            "error": None,
        }
        original_gateway = app_module.get_active_gateway
        original_effects = app_module.apply_paid_donation_effects
        original_receipt = app_module.send_donation_receipt_email_if_needed
        app_module.apply_paid_donation_effects = lambda donation: effects.append(donation.get("id"))
        app_module.send_donation_receipt_email_if_needed = lambda donation: False
        try:
            app_module.get_active_gateway = lambda *_a, **_k: FakeGateway(success_result)
            client = app_module.app.test_client()
            response = client.post("/payment-webhook", data=json.dumps({"type": "PAYMENT_SUCCESS_WEBHOOK"}), content_type="application/json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.fake.donations[1]["status"], "paid")
            self.assertEqual(effects, [1])
            self.assertEqual(len(self.fake.payment_attempts), 1)
            self.assertEqual(len(self.fake.webhook_events), 1)

            # Repeated success webhook -> duplicate skipped, no extra effects/attempts.
            response = client.post("/payment-webhook", data=json.dumps({"type": "PAYMENT_SUCCESS_WEBHOOK"}), content_type="application/json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json().get("duplicate"), True)
            self.assertEqual(effects, [1])
            self.assertEqual(len(self.fake.payment_attempts), 1)

            # Failed webhook after success -> 200 and status stays paid.
            failed_result = dict(success_result)
            failed_result.update({
                "event_type": "PAYMENT_FAILED_WEBHOOK",
                "status": "FAILED",
                "payment_status": "FAILED",
                "event_time": "2026-01-01T00:01:00Z",
            })
            app_module.get_active_gateway = lambda *_a, **_k: FakeGateway(failed_result)
            response = client.post("/payment-webhook", data=json.dumps({"type": "PAYMENT_FAILED_WEBHOOK"}), content_type="application/json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.fake.donations[1]["status"], "paid")
            self.assertEqual(effects, [1])
        finally:
            app_module.get_active_gateway = original_gateway
            app_module.apply_paid_donation_effects = original_effects
            app_module.send_donation_receipt_email_if_needed = original_receipt

    def test_webhook_route_rejects_missing_amount_and_currency_mismatch(self):
        self.fake.add_donation(
            id=1, status="pending", amount=10000, currency="INR", email="",
            razorpay_order_id="CF_TEST_1", cf_order_id="CF_TEST_1",
        )
        effects = []

        class FakeGateway:
            gateway_id = "cashfree"
            gateway_name = "Cashfree"

            def __init__(self, result):
                self.result = result

            def verify_webhook(self, headers, raw_body):
                return dict(self.result)

        base = {
            "verified": True,
            "is_health_alert": False,
            "order_id": "CF_TEST_1",
            "payment_id": "pay_1",
            "payment_status": "SUCCESS",
            "status": "PAID",
            "event_type": "PAYMENT_SUCCESS_WEBHOOK",
            "event_time": "2026-01-01T00:00:00Z",
            "webhook_version": "2023-08-01",
            "webhook_attempt": 1,
            "idempotency_key": "",
            "order_amount_paise": 10000,
            "order_currency": "INR",
            "payment_amount_paise": 10000,
            "payment_currency": "INR",
            "payment_group": "upi",
            "payment_message": "",
            "bank_reference": "",
            "payment_time": "2026-01-01T00:00:00Z",
            "raw_data": {},
            "error": None,
        }
        original_gateway = app_module.get_active_gateway
        original_effects = app_module.apply_paid_donation_effects
        app_module.apply_paid_donation_effects = lambda donation: effects.append(donation.get("id"))
        try:
            for change in (
                {"payment_amount_paise": None},
                {"order_amount_paise": None},
                {"order_amount_paise": 10001},
                {"payment_amount_paise": 9999},
                {"payment_currency": "USD"},
                {"order_currency": "USD"},
            ):
                result = dict(base)
                result.update(change)
                app_module.get_active_gateway = lambda *_a, _r=result, **_k: FakeGateway(_r)
                client = app_module.app.test_client()
                response = client.post(
                    "/payment-webhook",
                    data=json.dumps({"type": "PAYMENT_SUCCESS_WEBHOOK"}),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400, f"change={change}")
                self.assertEqual(self.fake.donations[1]["status"], "pending", f"change={change}")
            self.assertEqual(effects, [])
            self.assertEqual(self.fake.payment_attempts and self.fake.donations[1]["status"], "pending")
        finally:
            app_module.get_active_gateway = original_gateway
            app_module.apply_paid_donation_effects = original_effects

    def _assert_psycopg2_rejects_raw_dict(self):
        import psycopg2.extensions as pg_ext
        with self.assertRaises(Exception):
            pg_ext.adapt({"gateway": "cashfree"})

    def test_donation_4_webhook_settlement_with_jsonb_gateway_response(self):
        # Reproduces production failure: donation 4 pending, payment attempt 10
        # saved as SUCCESS, then both Cashfree success webhooks fail because
        # raw dict gateway_response could not be adapted by psycopg2.
        self._assert_psycopg2_rejects_raw_dict()
        order_id = "CF_1798357140_39845297"
        payment_id = "7387809979"
        self.fake.add_donation(
            id=4,
            amount=100,
            currency="INR",
            status="pending",
            email="",
            razorpay_order_id=order_id,
            cf_order_id=order_id,
            cf_payment_id=None,
            razorpay_payment_id=None,
            purpose_type="self",
        )
        self.fake.payment_attempts.append({
            "id": 10,
            "donation_id": 4,
            "gateway": "cashfree",
            "order_id": order_id,
            "cf_payment_id": payment_id,
            "payment_status": "SUCCESS",
            "payment_amount_paise": 100,
            "payment_currency": "INR",
        })
        self.fake._ids["payment_attempts"] = 10
        effects = []

        class FakeGateway:
            gateway_id = "cashfree"
            gateway_name = "Cashfree"

            def __init__(self, result):
                self.result = result

            def verify_webhook(self, headers, raw_body):
                return dict(self.result)

        base_result = {
            "verified": True,
            "is_health_alert": False,
            "order_id": order_id,
            "payment_id": payment_id,
            "payment_status": "SUCCESS",
            "status": "PAID",
            "event_type": "PAYMENT_SUCCESS_WEBHOOK",
            "event_time": "2026-12-27T10:00:00Z",
            "webhook_version": "2023-08-01",
            "webhook_attempt": 1,
            "idempotency_key": "",
            "order_amount_paise": 100,
            "order_currency": "INR",
            "payment_amount_paise": 100,
            "payment_currency": "INR",
            "payment_group": "upi",
            "payment_message": "",
            "bank_reference": "",
            "payment_time": "2026-12-27T10:00:00Z",
            "raw_data": {"type": "PAYMENT_SUCCESS_WEBHOOK"},
            "error": None,
        }
        original_gateway = app_module.get_active_gateway
        original_effects = app_module.apply_paid_donation_effects
        original_receipt = app_module.send_donation_receipt_email_if_needed
        app_module.apply_paid_donation_effects = lambda donation: effects.append(donation.get("id"))
        app_module.send_donation_receipt_email_if_needed = lambda donation: False
        try:
            app_module.get_active_gateway = lambda *_a, **_k: FakeGateway(base_result)
            client = app_module.app.test_client()
            response = client.post(
                "/payment-webhook",
                data=json.dumps({"type": "PAYMENT_SUCCESS_WEBHOOK"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.fake.donations[4]["status"], "paid")
            self.assertEqual(self.fake.donations[4]["cf_payment_id"], payment_id)
            self.assertEqual(self.fake.donations[4]["razorpay_payment_id"], payment_id)
            self.assertEqual(len(self.fake.donations), 1)
            self.assertEqual(len(self.fake.payment_attempts), 1)
            self.assertEqual(self.fake.payment_attempts[0]["id"], 10)
            self.assertEqual(effects, [4])
            saved_summary = json.loads(self.fake.donations[4]["gateway_response"])
            self.assertEqual(saved_summary["order_id"], order_id)
            self.assertEqual(saved_summary["cf_payment_id"], payment_id)
            self.assertEqual(saved_summary["order_amount_paise"], 100)
            self.assertEqual(saved_summary["payment_amount_paise"], 100)
            self.assertEqual(saved_summary["order_currency"], "INR")
            self.assertEqual(saved_summary["payment_currency"], "INR")

            # Second webhook (PAYMENT_CHARGES_WEBHOOK) must succeed without
            # creating a second settlement, notification, or payment attempt.
            charges_result = dict(base_result)
            charges_result.update({
                "event_type": "PAYMENT_CHARGES_WEBHOOK",
                "event_time": "2026-12-27T10:00:05Z",
                "raw_data": {"type": "PAYMENT_CHARGES_WEBHOOK"},
            })
            app_module.get_active_gateway = lambda *_a, **_k: FakeGateway(charges_result)
            response = client.post(
                "/payment-webhook",
                data=json.dumps({"type": "PAYMENT_CHARGES_WEBHOOK"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.fake.donations[4]["status"], "paid")
            self.assertEqual(len(self.fake.donations), 1)
            self.assertEqual(len(self.fake.payment_attempts), 1)
            self.assertEqual(effects, [4])
            self.assertEqual(len(self.fake.webhook_events), 2)
            self.assertEqual(
                [event.get("processing_status") for event in self.fake.webhook_events],
                ["processed", "processed"],
            )
        finally:
            app_module.get_active_gateway = original_gateway
            app_module.apply_paid_donation_effects = original_effects
            app_module.send_donation_receipt_email_if_needed = original_receipt

    def test_return_url_uses_same_jsonb_safe_transition(self):
        order_id = "CF_RETURN_1"
        payment_id = "7387809979"
        self.fake.add_donation(
            id=5,
            amount=100,
            currency="INR",
            status="pending",
            email="",
            razorpay_order_id=order_id,
            cf_order_id=order_id,
            cf_payment_id=None,
            razorpay_payment_id=None,
            purpose_type="self",
        )
        effects = []
        transition_calls = []

        class FakeGateway:
            gateway_id = "cashfree"
            gateway_name = "Cashfree"

            def is_configured(self):
                return True

            def verify_payment(self, payload):
                return {
                    "verified": True,
                    "status": "PAID",
                    "order_id": order_id,
                    "payment_id": payment_id,
                    "amount_paise": 100,
                    "order_currency": "INR",
                    "payment_amount_paise": 100,
                    "payment_currency": "INR",
                    "payment_method": "Cashfree (upi)",
                    "payment_group": "upi",
                    "bank_reference": "",
                    "payment_time": "2026-12-27T10:00:00Z",
                    "payments": [],
                    "raw_response": {},
                    "error": None,
                }

        original_gateway = app_module.get_active_gateway
        original_effects = app_module.apply_paid_donation_effects
        original_receipt = app_module.send_donation_receipt_email_if_needed
        original_transition = app_module.transition_donation_to_paid

        def spy_transition(donation_id, fields):
            transition_calls.append(donation_id)
            return original_transition(donation_id, fields)

        app_module.get_active_gateway = lambda *_a, **_k: FakeGateway()
        app_module.apply_paid_donation_effects = lambda donation: effects.append(donation.get("id"))
        app_module.send_donation_receipt_email_if_needed = lambda donation: False
        app_module.transition_donation_to_paid = spy_transition
        try:
            client = app_module.app.test_client()
            response = client.get(f"/payment-success?order_id={order_id}&gateway=cashfree")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.fake.donations[5]["status"], "paid")
            self.assertEqual(self.fake.donations[5]["cf_payment_id"], payment_id)
            self.assertEqual(transition_calls, [5])
            self.assertEqual(effects, [5])
            self.assertEqual(len(self.fake.payment_attempts), 0)
            saved_summary = json.loads(self.fake.donations[5]["gateway_response"])
            self.assertEqual(saved_summary["order_id"], order_id)
            self.assertEqual(saved_summary["currency"], "INR")
        finally:
            app_module.get_active_gateway = original_gateway
            app_module.apply_paid_donation_effects = original_effects
            app_module.send_donation_receipt_email_if_needed = original_receipt
            app_module.transition_donation_to_paid = original_transition

    def test_webhook_and_return_simultaneous_transition(self):
        self.fake.add_donation(id=1, status="pending", user_id=2, email="")
        barrier = threading.Barrier(2)
        winners = []

        def worker():
            barrier.wait(timeout=5)
            rows = app_module.transition_donation_to_paid(1, make_paid_fields())
            if rows:
                with self.fake.lock:
                    winners.append(rows[0]["id"])

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(len(winners), 1)


class GatewayWebhookTests(unittest.TestCase):
    SECRET = "test_secret_value"

    def _signed(self, payload, secret=None):
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ts = "1767225600"
        sig = base64.b64encode(
            hmac.new((secret or self.SECRET).encode("utf-8"), ts.encode("utf-8") + raw, hashlib.sha256).digest()
        ).decode("utf-8")
        return {
            "x-webhook-signature": sig,
            "x-webhook-timestamp": ts,
            "x-webhook-version": "2023-08-01",
        }, raw

    def _gateway(self):
        return CashfreeGateway()

    def _payload(self, event_type, payment_status="SUCCESS", order_amount="100.00",
                 payment_amount="100.00", order_currency="INR", payment_currency="INR"):
        return {
            "type": event_type,
            "event_time": "2026-01-01T00:00:00Z",
            "data": {
                "order": {
                    "order_id": "CF_TEST_1",
                    "order_amount": order_amount,
                    "order_currency": order_currency,
                },
                "payment": {
                    "cf_payment_id": "pay_1",
                    "payment_status": payment_status,
                    "payment_amount": payment_amount,
                    "payment_currency": payment_currency,
                    "payment_group": "upi",
                },
                "customer_details": {"customer_email": "a@example.com"},
            },
        }

    def test_signature_and_event_mapping(self):
        old_env = {k: os.environ.get(k) for k in ("CASHFREE_APP_ID", "CASHFREE_SECRET_KEY", "CASHFREE_ENV")}
        os.environ["CASHFREE_APP_ID"] = "TEST_APP_ID"
        os.environ["CASHFREE_SECRET_KEY"] = self.SECRET
        os.environ["CASHFREE_ENV"] = "TEST"
        try:
            gw = self._gateway()
            headers, raw = self._signed(self._payload("PAYMENT_SUCCESS_WEBHOOK"))
            res = gw.verify_webhook(headers, raw)
            self.assertTrue(res["verified"])
            self.assertEqual(res["status"], "PAID")
            self.assertEqual(res["order_amount_paise"], 10000)
            self.assertEqual(res["payment_amount_paise"], 10000)

            # Tampered body fails signature check.
            bad = gw.verify_webhook(headers, raw + b" ")
            self.assertFalse(bad["verified"])

            # PAYMENT_CHARGES_WEBHOOK with SUCCESS is PAID.
            headers, raw = self._signed(self._payload("PAYMENT_CHARGES_WEBHOOK"))
            res = gw.verify_webhook(headers, raw)
            self.assertEqual(res["status"], "PAID")

            # FAILED and USER_DROPPED map correctly.
            headers, raw = self._signed(self._payload("PAYMENT_FAILED_WEBHOOK", payment_status="FAILED"))
            self.assertEqual(gw.verify_webhook(headers, raw)["status"], "FAILED")
            headers, raw = self._signed(self._payload("PAYMENT_USER_DROPPED_WEBHOOK", payment_status="USER_DROPPED"))
            self.assertEqual(gw.verify_webhook(headers, raw)["status"], "ABANDONED")

            # HEALTH_ALERT is acknowledged separately.
            health = {"type": "HEALTH_ALERT", "event_time": "2026-01-01T00:00:00Z", "data": {"incident": "test"}}
            headers, raw = self._signed(health)
            res = gw.verify_webhook(headers, raw)
            self.assertTrue(res["verified"])
            self.assertTrue(res["is_health_alert"])
            self.assertEqual(res["status"], "INFO")

            # Missing payment amount stays None so verification rejects it.
            headers, raw = self._signed(self._payload("PAYMENT_SUCCESS_WEBHOOK", payment_amount=None))
            res = gw.verify_webhook(headers, raw)
            self.assertIsNone(res["payment_amount_paise"])
        finally:
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class ReceiptAmountFormattingTests(unittest.TestCase):
    def setUp(self):
        app_module._TABLE_COLUMNS_CACHE.clear()
        self._orig_db = app_module.db
        self._orig_supabase = app_module.supabase
        self.fake = FakeDB()
        app_module.db = self.fake
        app_module.supabase = self.fake
        self.donation = {
            "id": 4,
            "user_id": 1,
            "name": "Test Donor",
            "email": "donor@example.com",
            "phone": "9876543210",
            "address": "Hyderabad",
            "amount": 100,
            "currency": "INR",
            "donation_ref": "T4U-TEST-000004",
            "purpose_label": "Self donation",
            "payment_method": "UPI",
            "razorpay_payment_id": "pay_1",
            "status": "paid",
            "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        }

    def tearDown(self):
        app_module.db = self._orig_db
        app_module.supabase = self._orig_supabase
        app_module._TABLE_COLUMNS_CACHE.clear()

    def test_paise_amounts_display_as_rupees(self):
        cases = (
            (100, "₹1.00", "1.00"),
            (150, "₹1.50", "1.50"),
            (10000, "₹100.00", "100.00"),
            (12345600, "₹1,23,456.00", "1,23,456.00"),
        )
        for paise, currency_text, bare_text in cases:
            with self.subTest(paise=paise):
                self.assertEqual(app_module.format_inr_amount(paise), bare_text)
                self.assertEqual(app_module.format_inr_currency(paise), currency_text)

    def test_html_and_email_receipts_show_converted_amount(self):
        for paise, expected in ((100, "₹1.00"), (150, "₹1.50"), (10000, "₹100.00")):
            with self.subTest(paise=paise):
                donation = dict(self.donation, amount=paise)
                display_amount = app_module.format_inr_currency(paise)
                with app_module.app.test_request_context("/"):
                    email_html = app_module.render_template(
                        "emails/donation_receipt_email.html",
                        donation=donation,
                        display_amount=display_amount,
                        receipt_url="https://think4u.org/donation-receipt/4",
                    )
                    receipt_html = app_module.render_template(
                        "emails/donation_receipt.html",
                        donation=donation,
                        amount=paise,
                        display_amount=display_amount,
                        payment_method="UPI",
                        qr_code="",
                        receipt_url="https://think4u.org/donation-receipt/4",
                    )
                self.assertIn(expected, email_html)
                self.assertIn(expected, receipt_html)
                if paise == 100:
                    self.assertNotIn("₹100.00", email_html)
                    self.assertNotIn("₹100.00", receipt_html)

    def test_pdf_receipt_uses_raw_paise_once(self):
        original_format = app_module.format_inr_amount
        seen = []

        def recording_format(value):
            seen.append(value)
            return original_format(value)

        app_module.format_inr_amount = recording_format
        try:
            pdf = app_module.generate_receipt_pdf({
                "donation": self.donation,
                "amount": 100,
                "display_amount": "₹1.00",
                "payment_method": "UPI",
                "qr_code": None,
                "receipt_url": "https://think4u.org/donation-receipt/4",
            })
        finally:
            app_module.format_inr_amount = original_format
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertIn(100, seen)
        self.assertEqual(original_format(100), "1.00")
        self.assertEqual(app_module.amount_to_inr_words(150), "One Rupees And Fifty Paise Only")


if __name__ == "__main__":
    # Safety guard: never let this test file connect to a real database.
    if app_module.DB_ENABLED:
        raise SystemExit("Refusing to run tests with a live database connection.")
    unittest.main(verbosity=2)
