#!/usr/bin/env python3
"""
Think.4U — Safe, Idempotent Neon PostgreSQL Audit & Migration Runner
for the Cashfree donation payment lifecycle.

Usage:
    python scripts/migrate_donations.py --audit-only
    python scripts/migrate_donations.py --apply
    python scripts/migrate_donations.py --apply --verify

Never prints database credentials or secret values.
"""
import argparse
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SQL_FILE = ROOT / "sql" / "migrate_cashfree_payments.sql"

REQUIRED_DONATION_COLUMNS = [
    "id", "uuid", "user_id", "name", "email", "phone", "address",
    "amount", "currency", "donation_ref", "donation_number",
    "purpose_type", "purpose_id", "purpose_label",
    "razorpay_order_id", "razorpay_payment_id", "razorpay_signature",
    "cf_order_id", "cf_payment_id", "payment_session_id",
    "payment_method", "status", "failure_reason", "gateway_response",
    "paid_at", "failed_at", "abandoned_at", "receipt_emailed",
    "verified_at", "created_at", "updated_at",
]

REQUIRED_TABLES = ["users", "donations", "payment_attempts", "webhook_events"]
REQUIRED_TRIGGERS = {
    "donations": "trg_donations_updated_at",
    "payment_attempts": "trg_payment_attempts_updated_at",
    "webhook_events": "trg_webhook_events_updated_at",
}
RLS_TABLES = ["donations", "payment_attempts", "webhook_events"]


def strip_outer_transaction(sql: str) -> str:
    """Remove only the outermost BEGIN; and COMMIT; statements so Python owns the transaction."""
    cleaned = re.sub(r"^\s*BEGIN\s*;\s*", "", sql, count=1, flags=re.IGNORECASE | re.MULTILINE)
    # Remove the final standalone COMMIT; line
    matches = list(re.finditer(r"^\s*COMMIT\s*;\s*$", cleaned, flags=re.IGNORECASE | re.MULTILINE))
    if matches:
        last = matches[-1]
        cleaned = cleaned[: last.start()] + cleaned[last.end() :]
    return cleaned


def find_database_url() -> str:
    load_dotenv(ROOT / ".env")
    for name in ("DATABASE_URL", "NCHARITY4U_DATABASE_URL", "POSTGRES_URL", "NEON_DATABASE_URL"):
        val = (os.getenv(name) or "").strip()
        if val:
            return val
    for name, val in os.environ.items():
        upper = name.upper()
        if upper.endswith("_DATABASE_URL") and not upper.endswith("_UNPOOLED") and (val or "").strip():
            return val.strip()
    return ""


def audit_schema(cur) -> dict:
    cur.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'public'
        ORDER BY table_name
        """
    )
    existing_tables = [r[0] for r in cur.fetchall()]

    report = {"tables": existing_tables, "missing_tables": [], "missing_donation_columns": [], "columns": {}}
    for tbl in REQUIRED_TABLES:
        if tbl not in existing_tables:
            report["missing_tables"].append(tbl)
            continue
        cur.execute(
            """
            SELECT column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            ORDER BY ordinal_position
            """,
            (tbl,),
        )
        cols = cur.fetchall()
        report["columns"][tbl] = [(c[0], c[1], c[2]) for c in cols]

    if "donations" in report["columns"]:
        present = {c[0] for c in report["columns"]["donations"]}
        report["missing_donation_columns"] = [c for c in REQUIRED_DONATION_COLUMNS if c not in present]

    cur.execute(
        """
        SELECT tablename, indexname
        FROM pg_indexes
        WHERE schemaname = 'public'
          AND tablename IN ('donations', 'payment_attempts', 'webhook_events')
        ORDER BY tablename, indexname
        """
    )
    report["indexes"] = cur.fetchall()

    cur.execute(
        """
        SELECT tc.table_name, tc.constraint_name, tc.constraint_type
        FROM information_schema.table_constraints tc
        WHERE tc.table_schema = 'public'
          AND tc.table_name IN ('donations', 'payment_attempts', 'webhook_events')
        ORDER BY tc.table_name, tc.constraint_name
        """
    )
    report["constraints"] = cur.fetchall()
    return report


def print_report(title: str, report: dict):
    print(f"\n=== {title} ===")
    print(f"Existing public tables ({len(report['tables'])}): {', '.join(report['tables']) or '(none)'}")
    print(f"Missing required tables: {', '.join(report['missing_tables']) or '(none)'}")
    print(f"Missing donations columns: {', '.join(report['missing_donation_columns']) or '(none)'}")
    for tbl in ("donations", "payment_attempts", "webhook_events"):
        if tbl in report["columns"]:
            print(f"\n  [{tbl}] {len(report['columns'][tbl])} columns")
    print(f"\nIndexes on payment tables: {len(report['indexes'])}")
    print(f"Constraints on payment tables: {len(report['constraints'])}")


def verify_schema_integrity(cur, report: dict):
    """Verify required tables, columns, PK/FK data types, user FK, triggers, and RLS policies."""
    print("\n=== Verifying Schema Integrity ===")
    failures = []

    # 1. Required tables and donation columns
    if report["missing_tables"]:
        failures.append(f"Missing required tables: {', '.join(report['missing_tables'])}")
    else:
        print("  PASS: All required tables exist")

    if report["missing_donation_columns"]:
        failures.append(f"Missing donations columns: {', '.join(report['missing_donation_columns'])}")
    else:
        print("  PASS: All required donations columns exist")

    # 2. Actual PK/FK data types match
    type_checks = [
        ("users", "id"),
        ("donations", "id"),
        ("donations", "user_id"),
        ("payment_attempts", "donation_id"),
        ("webhook_events", "donation_id"),
    ]
    col_types = {}
    for tbl, col in type_checks:
        cur.execute(
            """
            SELECT data_type
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
            """,
            (tbl, col),
        )
        row = cur.fetchone()
        col_types[(tbl, col)] = row[0] if row else None

    for (child_tbl, child_col), (parent_tbl, parent_col) in [
        (("donations", "user_id"), ("users", "id")),
        (("payment_attempts", "donation_id"), ("donations", "id")),
        (("webhook_events", "donation_id"), ("donations", "id")),
    ]:
        c_type = col_types.get((child_tbl, child_col))
        p_type = col_types.get((parent_tbl, parent_col))
        if not c_type or not p_type:
            failures.append(f"Missing column type for {child_tbl}.{child_col} ({c_type}) or {parent_tbl}.{parent_col} ({p_type})")
        elif c_type != p_type:
            failures.append(f"FK type mismatch: {child_tbl}.{child_col} is {c_type}, {parent_tbl}.{parent_col} is {p_type}")
        else:
            print(f"  PASS: {child_tbl}.{child_col} ({c_type}) matches {parent_tbl}.{parent_col} ({p_type})")

    # 3. User foreign-key constraint on public.donations
    cur.execute(
        """
        SELECT c.conname
        FROM pg_constraint c
        JOIN pg_class src ON src.oid = c.conrelid
        JOIN pg_namespace sn ON sn.oid = src.relnamespace
        JOIN pg_class dst ON dst.oid = c.confrelid
        JOIN pg_namespace dn ON dn.oid = dst.relnamespace
        WHERE c.contype = 'f'
          AND sn.nspname = 'public' AND src.relname = 'donations'
          AND dn.nspname = 'public' AND dst.relname = 'users'
          AND c.conname = 'donations_user_id_fkey'
        """
    )
    if cur.fetchone():
        print("  PASS: donations_user_id_fkey constraint exists on public.donations -> public.users")
    else:
        failures.append("Missing foreign key donations_user_id_fkey on public.donations -> public.users")

    # 4. Required updated_at triggers
    for tbl, trg_name in REQUIRED_TRIGGERS.items():
        cur.execute(
            """
            SELECT 1
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relname = %s
              AND t.tgname = %s
              AND NOT t.tgisinternal
            """,
            (tbl, trg_name),
        )
        if cur.fetchone():
            print(f"  PASS: Trigger {trg_name} exists on public.{tbl}")
        else:
            failures.append(f"Missing trigger {trg_name} on public.{tbl}")

    # 5. RLS enabled, forced, and expected neondb_owner policy present
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'neondb_owner'")
    has_neondb_owner = cur.fetchone() is not None
    if has_neondb_owner:
        for tbl in RLS_TABLES:
            cur.execute(
                """
                SELECT c.relrowsecurity, c.relforcerowsecurity
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = %s
                """,
                (tbl,),
            )
            row = cur.fetchone()
            if not row or not row[0] or not row[1]:
                failures.append(f"RLS not enabled and forced on public.{tbl} (row={row})")
                continue
            pol_name = f"think4u_{tbl}_app"
            cur.execute(
                """
                SELECT roles::text[], cmd
                FROM pg_policies
                WHERE schemaname = 'public' AND tablename = %s AND policyname = %s
                """,
                (tbl, pol_name),
            )
            pol = cur.fetchone()
            if not pol:
                failures.append(f"Missing RLS policy {pol_name} on public.{tbl}")
            else:
                roles = pol[0] or []
                if "neondb_owner" not in roles or str(pol[1]).upper() != "ALL":
                    failures.append(f"Unexpected RLS policy {pol_name} on public.{tbl}: roles={roles}, cmd={pol[1]}")
                else:
                    print(f"  PASS: RLS enabled/forced and policy {pol_name} (FOR ALL TO neondb_owner) verified on public.{tbl}")
    else:
        print("  SKIP: Role neondb_owner not present; RLS policy check skipped")

    if failures:
        raise RuntimeError("Schema integrity verification failed:\n  - " + "\n  - ".join(failures))


def verify_crud_in_rollback(cur):
    """Run real SQL lifecycle checks inside a savepoint and roll back so no test junk remains."""
    print("\n=== Verifying Donation Lifecycle CRUD (rolled back cleanly) ===")
    cur.execute("SAVEPOINT verify_cf_lifecycle")
    try:
        # 1. Insert pending donation
        cur.execute(
            """
            INSERT INTO public.donations
                (name, email, phone, amount, currency, status, purpose_type, purpose_label, donation_ref)
            VALUES (%s, %s, %s, %s, 'INR', 'pending', 'self', 'Migration Test', 'T4U-MIGTEST-001')
            RETURNING id
            """,
            ("Migration Test", "migtest@example.com", "9999999999", 10000),
        )
        donation_id = cur.fetchone()[0]
        print(f"  PASS: 1. Created pending donation id={donation_id}")

        # 2. Retrieve by donation id & attach Cashfree order id
        cur.execute(
            """
            UPDATE public.donations
            SET razorpay_order_id = %s, cf_order_id = %s, payment_session_id = %s
            WHERE id = %s
            RETURNING id, cf_order_id
            """,
            ("CF_MIGTEST_ORDER_1", "CF_MIGTEST_ORDER_1", "session_test_1", donation_id),
        )
        assert cur.fetchone()[1] == "CF_MIGTEST_ORDER_1"
        print("  PASS: 2. Attached and retrieved Cashfree order_id")

        # 3. Insert payment attempt & verify (order_id, cf_payment_id) uniqueness / duplicate handling
        cur.execute(
            """
            INSERT INTO public.payment_attempts
                (donation_id, gateway, order_id, cf_payment_id, payment_status, payment_amount_paise, payment_currency)
            VALUES (%s, 'cashfree', %s, %s, 'SUCCESS', %s, 'INR')
            ON CONFLICT (order_id, cf_payment_id) WHERE cf_payment_id IS NOT NULL AND cf_payment_id <> ''
            DO NOTHING
            RETURNING id
            """,
            (donation_id, "CF_MIGTEST_ORDER_1", "CF_PAY_TEST_1", 10000),
        )
        attempt_id = cur.fetchone()[0]
        cur.execute(
            """
            INSERT INTO public.payment_attempts
                (donation_id, gateway, order_id, cf_payment_id, payment_status, payment_amount_paise, payment_currency)
            VALUES (%s, 'cashfree', %s, %s, 'SUCCESS', %s, 'INR')
            ON CONFLICT (order_id, cf_payment_id) WHERE cf_payment_id IS NOT NULL AND cf_payment_id <> ''
            DO NOTHING
            RETURNING id
            """,
            (donation_id, "CF_MIGTEST_ORDER_1", "CF_PAY_TEST_1", 10000),
        )
        assert cur.fetchone() is None
        print(f"  PASS: 3. Created payment_attempt id={attempt_id} and verified duplicate handling")

        # 4. Update donation to paid
        cur.execute(
            """
            UPDATE public.donations
            SET status = 'paid', cf_payment_id = %s, razorpay_payment_id = %s, paid_at = NOW(), verified_at = NOW()
            WHERE id = %s AND status <> 'paid'
            RETURNING status
            """,
            ("CF_PAY_TEST_1", "CF_PAY_TEST_1", donation_id),
        )
        assert cur.fetchone()[0] == "paid"
        print("  PASS: 4. Updated donation status to 'paid'")

        # 5. Insert webhook event & verify idempotency uniqueness
        cur.execute(
            """
            INSERT INTO public.webhook_events
                (gateway, event_type, idempotency_key, order_id, cf_payment_id, donation_id, processing_status)
            VALUES ('cashfree', 'PAYMENT_SUCCESS_WEBHOOK', 'idem_migtest_1', 'CF_MIGTEST_ORDER_1', 'CF_PAY_TEST_1', %s, 'processed')
            ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL AND idempotency_key <> ''
            DO NOTHING
            RETURNING id
            """,
            (donation_id,),
        )
        assert cur.fetchone() is not None
        cur.execute(
            """
            INSERT INTO public.webhook_events
                (gateway, event_type, idempotency_key, order_id, cf_payment_id, donation_id, processing_status)
            VALUES ('cashfree', 'PAYMENT_SUCCESS_WEBHOOK', 'idem_migtest_1', 'CF_MIGTEST_ORDER_1', 'CF_PAY_TEST_1', %s, 'processed')
            ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL AND idempotency_key <> ''
            DO NOTHING
            RETURNING id
            """,
            (donation_id,),
        )
        assert cur.fetchone() is None
        print("  PASS: 5. Verified webhook_events idempotency deduplication")

        cur.execute("ROLLBACK TO SAVEPOINT verify_cf_lifecycle")
        print("  PASS: All CRUD checks passed; test rows rolled back cleanly.")
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT verify_cf_lifecycle")
        raise


def main():
    parser = argparse.ArgumentParser(description="Audit and migrate Neon PostgreSQL for Cashfree donations.")
    parser.add_argument("--audit-only", action="store_true", help="Inspect schema without making changes.")
    parser.add_argument("--apply", action="store_true", help="Apply sql/migrate_cashfree_payments.sql safely.")
    parser.add_argument("--verify", action="store_true", help="Run rolled-back CRUD checks after migration.")
    args = parser.parse_args()

    if not args.audit_only and not args.apply:
        args.audit_only = True

    db_url = find_database_url()
    if not db_url:
        print("ERROR: DATABASE_URL is not set in environment or .env.", file=sys.stderr)
        sys.exit(1)

    parsed = urlparse(db_url)
    print(f"Connecting to Neon DB host={parsed.hostname} db={parsed.path.lstrip('/')}")

    import psycopg2
    from neon_db import NeonClient

    dsn = NeonClient._prepare_dsn(None, db_url)
    conn = psycopg2.connect(dsn)
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            before = audit_schema(cur)
            print_report("BEFORE MIGRATION", before)

            if args.apply:
                if not SQL_FILE.exists():
                    print(f"ERROR: Missing migration file: {SQL_FILE}", file=sys.stderr)
                    sys.exit(1)
                raw_sql = SQL_FILE.read_text(encoding="utf-8")
                sql = strip_outer_transaction(raw_sql)
                print(f"\nApplying {SQL_FILE.relative_to(ROOT)} ...")
                cur.execute(sql)
                conn.commit()
                print("Migration committed.")

                after = audit_schema(cur)
                print_report("AFTER MIGRATION", after)
            else:
                after = before

            if args.verify:
                verify_schema_integrity(cur, after)
                verify_crud_in_rollback(cur)
                conn.commit()
    except Exception as exc:
        conn.rollback()
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
