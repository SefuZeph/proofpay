"""End-to-end check of the money core, against the real database and the real MCP provider.

Run: uv run python -m proofpay.payments.check_payments
It resets the demo data before and after, so it is safe to run any time. Needs in .env:
PROVIDER_LOSE_RESPONSE_FOR=+254700000104   (David, W-004: the provider "loses" his first response)
"""
import asyncio

from proofpay.config import ORG_ID, PROVIDER_LOSE_RESPONSE_FOR
from proofpay.db import db, reset_data
from proofpay.payments.provider_client import PaymentProvider
from proofpay.payments.service import (create_payout, decide_payout, execute_payout, get_active_policy,
                                       get_payout)

results = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append(condition)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"   ({detail})" if detail else ""))


def make_submission(task_id: str, attempt: int = 1) -> str:
    """A minimal submission row for a seeded task (the real ones come from the workflow later)."""
    submission_id = f"SUB-{task_id}-{attempt}"
    with db() as conn:
        conn.execute(
            """INSERT INTO submissions (submission_id, task_id, worker_id, attempt, thread_id)
               SELECT %s, task_id, worker_id, %s, %s FROM tasks WHERE task_id = %s""",
            (submission_id, attempt, f"check-{submission_id}", task_id),
        )
    return submission_id


def budget() -> dict:
    with db() as conn:
        row = conn.execute("SELECT reserved, spent FROM budgets WHERE budget_id = 'BUD-NOV26'").fetchone()
    return {"reserved": float(row["reserved"]), "spent": float(row["spent"])}


def provider_count(key: str) -> int:
    with db() as conn:
        row = conn.execute("SELECT received_count FROM provider.payout_instructions WHERE idempotency_key = %s",
                           (key,)).fetchone()
    return row["received_count"] if row else 0


async def main():
    reset_data()
    policy = get_active_policy(ORG_ID)
    provider = await PaymentProvider.connect()
    start = budget()

    print("\n1. Automatic payout (TSK-1042, KES 500)")
    sub = make_submission("TSK-1042")
    created = create_payout(sub, "AUTO", policy)
    payout = created["payout"]
    check("created as APPROVED", created["ok"] and payout["status"] == "APPROVED")
    check("budget reserved KES 500", budget()["reserved"] == start["reserved"] + 500)
    paid = await execute_payout(payout["payout_id"], provider)
    check("paid and CONFIRMED", paid.get("code") == "PAID", paid.get("code"))
    check("budget moved from reserved to spent", budget() == {"reserved": start["reserved"], "spent": start["spent"] + 500})

    print("\n2. Replays never pay twice")
    again = await execute_payout(payout["payout_id"], provider)
    check("second execute does nothing", again.get("code") == "ALREADY_PAID", again.get("code"))
    replay = create_payout(sub, "AUTO", policy)
    check("second create returns the same payout", replay.get("code") == "PAYOUT_EXISTS" and not replay["created"])
    check("provider received exactly one instruction", provider_count(payout["idempotency_key"]) == 1)
    second = create_payout(make_submission("TSK-1042", attempt=2), "AUTO", policy)
    check("a resubmission of a paid task cannot create a payout", second.get("code") == "TASK_ALREADY_HAS_PAYOUT",
          second.get("code"))

    print("\n3. Lost response -> UNKNOWN -> reconcile -> paid once (TSK-1045, KES 800)")
    if "+254700000104" not in PROVIDER_LOSE_RESPONSE_FOR:
        print("  SKIP  set PROVIDER_LOSE_RESPONSE_FOR=+254700000104 in .env to run this case")
    else:
        payout = create_payout(make_submission("TSK-1045"), "AUTO", policy)["payout"]
        first = await execute_payout(payout["payout_id"], provider)
        check("first send ends UNKNOWN, not FAILED and not retried",
              first.get("code") == "PAYMENT_STATUS_UNKNOWN" and get_payout(payout["payout_id"])["status"] == "UNKNOWN",
              first.get("code"))
        check("...although the provider did receive it", provider_count(payout["idempotency_key"]) == 1)
        settled = await execute_payout(payout["payout_id"], provider)
        check("next execute reconciles instead of resending", settled.get("code") == "PAID", settled.get("code"))
        check("provider still received exactly one instruction", provider_count(payout["idempotency_key"]) == 1)

    print("\n4. Senior approval (TSK-2001, KES 15,000)")
    before = budget()
    payout = create_payout(make_submission("TSK-2001"), "SENIOR", policy)["payout"]
    check("waits for approval, nothing reserved", payout["status"] == "PENDING_APPROVAL" and budget() == before)
    key, pid = payout["idempotency_key"], payout["payout_id"]
    r = decide_payout(pid, "rev-amina", True, key)
    check("a REVIEWER cannot approve a SENIOR payout", r.get("code") == "REVIEWER_NOT_ALLOWED", r.get("code"))
    r = decide_payout(pid, "rev-former", True, key)
    check("an inactive reviewer cannot approve", r.get("code") == "REVIEWER_NOT_ALLOWED", r.get("code"))
    r = decide_payout(pid, "sen-wambui", True, "a-different-key")
    check("an approval for different terms is refused", r.get("code") == "APPROVAL_BINDING_MISMATCH", r.get("code"))
    r = decide_payout(pid, "sen-wambui", True, key, "Verified the 30-shop summary")
    check("the senior reviewer approves; budget reserved", r["ok"] and budget()["reserved"] == before["reserved"] + 15000)
    r = decide_payout(pid, "sen-wambui", True, key)
    check("a second approval is refused", r.get("code") == "ALREADY_DECIDED", r.get("code"))
    paid = await execute_payout(pid, provider)
    check("paid after approval", paid.get("code") == "PAID", paid.get("code"))

    print("\n5. Rejection (TSK-1047, KES 500)")
    before = budget()
    payout = create_payout(make_submission("TSK-1047"), "REVIEWER", policy)["payout"]
    r = decide_payout(payout["payout_id"], "rev-amina", False, payout["idempotency_key"], "Photo is blurred")
    check("rejected; budget untouched", r["ok"] and r["payout"]["status"] == "REJECTED" and budget() == before)
    r = await execute_payout(payout["payout_id"], provider)
    check("a rejected payout can never be sent", r.get("code") == "NOT_APPROVED", r.get("code"))

    print("\n6. Budget exhausted (TSK-1048, KES 500)")
    with db() as conn:
        conn.execute("UPDATE budgets SET total = reserved + spent + 100 WHERE budget_id = 'BUD-NOV26'")
    r = create_payout(make_submission("TSK-1048"), "AUTO", policy)
    with db() as conn:
        rows = conn.execute("SELECT COUNT(*) AS n FROM payouts WHERE task_id = 'TSK-1048'").fetchone()["n"]
    check("refused, and no payout row was left behind", r.get("code") == "BUDGET_EXCEEDED" and rows == 0, r.get("code"))

    with db() as conn:
        events = conn.execute("SELECT COUNT(*) AS n FROM audit_events WHERE actor = 'payment_service'").fetchone()["n"]
    check("every money move is in the audit trail", events >= 10, f"{events} events")

    reset_data()
    print(f"\n{sum(results)}/{len(results)} checks passed (demo data reset)")


if __name__ == "__main__":
    asyncio.run(main())
