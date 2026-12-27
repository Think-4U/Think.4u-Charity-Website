"""Safely settle one existing pending Cashfree donation after server-side verification.

Dry run by default. Nothing is written unless --apply is passed.

Example (dry run):
    python scripts/reconcile_cashfree_donation.py \\
        --donation-id 4 \\
        --order-id CF_1798357140_39845297 \\
        --expected-payment-id 7387809979

Then apply:
    python scripts/reconcile_cashfree_donation.py \\
        --donation-id 4 \\
        --order-id CF_1798357140_39845297 \\
        --expected-payment-id 7387809979 \\
        --apply

Requires DATABASE_URL, CASHFREE_APP_ID, CASHFREE_SECRET_KEY, CASHFREE_ENV=PROD
and CASHFREE_API_VERSION in the environment (or .env for local runs).
This script never inserts a donation or a payment attempt.
"""
import argparse
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app as app_module  # noqa: E402


def _load_donation(donation_id):
    rows = (
        app_module.supabase.table("donations")
        .select("*")
        .eq("id", app_module.db_id(donation_id))
        .limit(1)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None


def reconcile(donation_id, order_id, expected_payment_id="", apply=False, gateway=None):
    gw = gateway or app_module.CashfreeGateway()
    if not gw.is_configured():
        raise RuntimeError("Cashfree credentials are not configured in this environment.")

    verification = gw.verify_payment({"order_id": order_id})
    if str(verification.get("status") or "").upper() != "PAID" or not verification.get("verified"):
        raise RuntimeError(
            f"Cashfree server-side verification did not confirm PAID for {order_id}: "
            f"{verification.get('error') or verification.get('status')}"
        )
    if str(verification.get("order_id") or "") != str(order_id):
        raise RuntimeError("Cashfree response order_id does not match the requested order.")

    donation = _load_donation(donation_id)
    if not donation:
        raise RuntimeError(f"Donation {donation_id} does not exist. No record was created.")
    donation_order = str(
        donation.get("razorpay_order_id") or donation.get("cf_order_id") or ""
    )
    if donation_order != str(order_id):
        raise RuntimeError(
            f"Donation {donation_id} order id ({donation_order}) does not match {order_id}."
        )

    expected_amount = int(donation.get("amount") or 0)
    expected_currency = str(donation.get("currency") or "").upper()
    amounts_ok, amount_error = app_module.verify_exact_payment_amounts(
        expected_amount,
        expected_currency,
        verification.get("amount_paise"),
        verification.get("payment_amount_paise"),
        verification.get("order_currency"),
        verification.get("payment_currency"),
    )
    if not amounts_ok:
        raise RuntimeError(f"Amount/currency verification failed: {amount_error}")

    payment_id = str(verification.get("payment_id") or "").strip()
    if not payment_id:
        raise RuntimeError("Verified Cashfree payment has no cf_payment_id.")
    if expected_payment_id and payment_id != str(expected_payment_id).strip():
        raise RuntimeError(
            f"Verified payment id {payment_id} does not match expected {expected_payment_id}."
        )

    successful_payments = [
        p
        for p in (verification.get("payments") or [])
        if isinstance(p, dict)
        and str(p.get("payment_status") or "").upper() == "SUCCESS"
    ]
    if len(successful_payments) > 1:
        raise RuntimeError(
            f"Multiple SUCCESS payments found for {order_id}; refusing automatic settlement."
        )

    current_status = str(donation.get("status") or "").lower()
    if current_status == "paid":
        if str(donation.get("cf_payment_id") or donation.get("razorpay_payment_id") or "") == payment_id:
            return {"action": "already_paid", "donation": donation, "verification": verification}
        raise RuntimeError(
            f"Donation {donation_id} is already paid with a different payment id. No change made."
        )
    if current_status != "pending":
        raise RuntimeError(
            f"Donation {donation_id} has status {current_status!r}; only pending records can be settled."
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    pay_group = verification.get("payment_group") or ""
    method_label = (
        f"{gw.gateway_name} ({pay_group})" if pay_group else (verification.get("payment_method") or gw.gateway_name)
    )
    summary = {
        "gateway": gw.gateway_id,
        "status": "PAID",
        "order_id": order_id,
        "cf_payment_id": payment_id,
        "order_amount_paise": verification.get("amount_paise"),
        "payment_amount_paise": verification.get("payment_amount_paise"),
        "order_currency": verification.get("order_currency"),
        "payment_currency": verification.get("payment_currency"),
        "payment_group": pay_group,
        "payment_method": method_label,
        "bank_reference": verification.get("bank_reference") or "",
        "source": "manual_reconciliation",
    }
    paid_fields = {
        "razorpay_order_id": order_id,
        "cf_order_id": order_id,
        "razorpay_payment_id": payment_id,
        "cf_payment_id": payment_id,
        "status": "paid",
        "payment_method": method_label,
        "failure_reason": None,
        "paid_at": verification.get("payment_time") or now_iso,
        "verified_at": now_iso,
        "updated_at": now_iso,
        "gateway_response": summary,
    }

    if not apply:
        return {
            "action": "dry_run",
            "donation": donation,
            "verification": verification,
            "planned_fields": paid_fields,
        }

    updated_rows = app_module.transition_donation_to_paid(donation["id"], paid_fields)
    if not updated_rows:
        fresh = _load_donation(donation_id)
        if fresh and str(fresh.get("status") or "").lower() == "paid" and str(fresh.get("cf_payment_id") or "") == payment_id:
            return {"action": "already_paid", "donation": fresh, "verification": verification}
        raise RuntimeError(f"Atomic paid transition returned no rows for donation {donation_id}.")

    settled = updated_rows[0]
    app_module.apply_paid_donation_effects(settled)
    return {"action": "settled", "donation": settled, "verification": verification}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--donation-id", type=int, required=True)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--expected-payment-id", default="")
    parser.add_argument("--apply", action="store_true", help="Write the settlement. Without this flag it is a dry run.")
    args = parser.parse_args(argv)

    if not app_module.DB_ENABLED:
        print("ERROR: database is not configured (DATABASE_URL missing).", file=sys.stderr)
        return 2

    try:
        result = reconcile(
            donation_id=args.donation_id,
            order_id=args.order_id,
            expected_payment_id=args.expected_payment_id,
            apply=args.apply,
        )
    except Exception as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 1

    donation = result["donation"]
    verification = result["verification"]
    if result["action"] == "dry_run":
        print(
            "DRY RUN OK: Cashfree confirms PAID and exact amount/currency. "
            "No database changes made."
        )
        print(
            f"Donation {donation.get('id')}: {donation.get('amount')} paise "
            f"{donation.get('currency')}, status={donation.get('status')}, "
            f"order={donation.get('razorpay_order_id') or donation.get('cf_order_id')}"
        )
        print(
            f"Verified payment: id={verification.get('payment_id')}, "
            f"order={verification.get('amount_paise')} paise {verification.get('order_currency')}, "
            f"payment={verification.get('payment_amount_paise')} paise {verification.get('payment_currency')}"
        )
        print("Run the same command with --apply to settle this existing donation.")
    elif result["action"] == "already_paid":
        print(f"Already paid: donation {donation.get('id')} has cf_payment_id={donation.get('cf_payment_id')}. No change made.")
    else:
        print(
            f"Settled donation {donation.get('id')} as paid: cf_payment_id={donation.get('cf_payment_id')}, "
            f"amount={donation.get('amount')} paise {donation.get('currency')}. "
            "Notification, fundraiser total, and receipt are handled once by the atomic transition."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
