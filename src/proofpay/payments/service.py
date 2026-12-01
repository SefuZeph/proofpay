"""Payouts: create, approve or reject, execute exactly once, reconcile.

State machine (every move is a conditional UPDATE, so two workers can never make the same move twice):

    PENDING_APPROVAL --approve--> APPROVED --claim--> SENT --provider confirms--> CONFIRMED
           |                         ^                 |--error or timeout-----> UNKNOWN
           +--reject--> REJECTED     |                 +--provider fails-------> FAILED
                                     |
    SENT / UNKNOWN --reconcile--> provider has it: CONFIRMED  |  provider never got it: back to APPROVED

Budget: reserved when a payout becomes APPROVED, moved to spent on CONFIRMED, released on FAILED.
The rule that matters most: after a timeout we never resend blindly. We ask the provider first (reconcile),
and even a resend reuses the same idempotency key, so the provider can only pay once.
"""
import asyncio
import hashlib

import psycopg

from proofpay.config import PAYMENT_TIMEOUT_S
from proofpay.db import db, fail, ok, record_event
from proofpay.policy import Policy, can_approve

LIVE_STATUSES = ("PENDING_APPROVAL", "APPROVED", "SENT", "CONFIRMED", "UNKNOWN")


class _BudgetExceeded(Exception):
    """Raised inside a transaction to roll it back when the budget cannot cover a payout."""


# --------------------------------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------------------------------
def payout_key(submission_id: str, amount: float, beneficiary_phone: str, policy_version: str,
               purpose: str = "WORK") -> str:
    """The idempotency key. It binds the payout to exactly this submission, amount, beneficiary and policy
    (and, for a payout after an overturned dispute, to that purpose, so it never collides with the rejected one)."""
    raw = f"{submission_id}|{amount:.2f}|{beneficiary_phone}|{policy_version}"
    if purpose != "WORK":
        raw += f"|{purpose}"
    return hashlib.sha256(raw.encode()).hexdigest()


def get_active_policy(org_id: str) -> Policy:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM payment_policies WHERE org_id = %s AND active", (org_id,)
        ).fetchone()
    if row is None:
        raise LookupError(f"no active payment policy for {org_id}")
    return Policy(row["policy_version"], float(row["auto_limit"]), float(row["senior_limit"]),
                  float(row["daily_limit"]), float(row["min_confidence"]))


def paid_today(worker_id: str, exclude_submission_id: str | None = None) -> float:
    """This worker's live payouts since midnight in Nairobi. Pending ones count, so a job can't be split."""
    with db() as conn:
        row = conn.execute(
            """SELECT COALESCE(SUM(amount), 0) AS total FROM payouts
               WHERE worker_id = %s AND status = ANY(%s)
                 AND submission_id IS DISTINCT FROM %s
                 AND created_at >= date_trunc('day', NOW() AT TIME ZONE 'Africa/Nairobi') AT TIME ZONE 'Africa/Nairobi'""",
            (worker_id, list(LIVE_STATUSES), exclude_submission_id),
        ).fetchone()
    return float(row["total"])


def budget_available(budget_id: str) -> float:
    with db() as conn:
        row = conn.execute("SELECT total - reserved - spent AS available FROM budgets WHERE budget_id = %s",
                           (budget_id,)).fetchone()
    return float(row["available"]) if row else 0.0


def get_payout(payout_id: int) -> dict | None:
    with db() as conn:
        row = conn.execute(
            """SELECT p.*, s.thread_id FROM payouts p JOIN submissions s USING (submission_id)
               WHERE p.payout_id = %s""", (payout_id,)
        ).fetchone()
    return _clean(row) if row else None


def _clean(row: dict) -> dict:
    """Decimals -> floats and timestamps -> strings, so the result can live in graph state (JSON)."""
    out = dict(row)
    out["amount"] = float(out["amount"])
    for k in ("decided_at", "created_at", "updated_at"):
        if out.get(k) is not None:
            out[k] = str(out[k])
    return out


def _audit(payout: dict, step: str, **detail) -> None:
    record_event(payout["thread_id"], step, {"payout_id": payout["payout_id"], **detail},
                 submission_id=payout["submission_id"], actor="payment_service")


def _reserve(conn, budget_id: str, amount: float) -> bool:
    """Atomic reservation: one conditional UPDATE. It succeeds only if the money is really there."""
    row = conn.execute(
        """UPDATE budgets SET reserved = reserved + %s
           WHERE budget_id = %s AND total - reserved - spent >= %s RETURNING budget_id""",
        (amount, budget_id, amount),
    ).fetchone()
    return row is not None


# --------------------------------------------------------------------------------------------------
# Create, approve, reject
# --------------------------------------------------------------------------------------------------
def create_payout(submission_id: str, approval_level: str, policy: Policy, purpose: str = "WORK") -> dict:
    """Create the payout for a submission. AUTO payouts start APPROVED and reserve the budget at once;
    the others wait for a reviewer. Safe to call twice (for example after a restart): the second call
    returns the existing payout and reserves nothing."""
    with db() as conn:
        sub = conn.execute(
            """SELECT s.submission_id, s.task_id, s.worker_id, s.thread_id, t.amount, t.currency, t.budget_id,
                      w.payout_phone
               FROM submissions s JOIN tasks t USING (task_id) JOIN workers w ON w.worker_id = s.worker_id
               WHERE s.submission_id = %s""", (submission_id,)
        ).fetchone()
        if sub is None:
            return fail("SUBMISSION_NOT_FOUND", "No such submission.")

        amount = float(sub["amount"])                       # always the task's amount, never the worker's claim
        key = payout_key(submission_id, amount, sub["payout_phone"], policy.version, purpose)
        auto = approval_level == "AUTO"
        try:
            with conn.transaction():
                row = conn.execute(
                    """INSERT INTO payouts (submission_id, purpose, task_id, worker_id, budget_id, beneficiary_phone,
                                            amount, currency, policy_version, approval_level, status, idempotency_key,
                                            decided_by, decided_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN NOW() END)
                       ON CONFLICT (idempotency_key) DO NOTHING RETURNING payout_id""",
                    (submission_id, purpose, sub["task_id"], sub["worker_id"], sub["budget_id"], sub["payout_phone"],
                     amount, sub["currency"], policy.version, approval_level,
                     "APPROVED" if auto else "PENDING_APPROVAL", key, "system:auto" if auto else None, auto),
                ).fetchone()
                if row is None:                              # replay: this exact payout already exists
                    existing = conn.execute("SELECT payout_id FROM payouts WHERE idempotency_key = %s", (key,)).fetchone()
                    return ok(code="PAYOUT_EXISTS", created=False, payout=get_payout(existing["payout_id"]))
                if auto and not _reserve(conn, sub["budget_id"], amount):
                    raise _BudgetExceeded()
        except _BudgetExceeded:
            return fail("BUDGET_EXCEEDED", "The budget cannot cover this payout.", amount=amount)
        except psycopg.errors.UniqueViolation:
            return fail("TASK_ALREADY_HAS_PAYOUT", "This task already has a live payout.")

    payout = get_payout(row["payout_id"])
    _audit(payout, "payout_created", status=payout["status"], amount=amount, approval_level=approval_level,
           purpose=purpose)
    return ok(code="PAYOUT_CREATED", created=True, payout=payout)


def decide_payout(payout_id: int, reviewer_id: str, approved: bool, idempotency_key: str, note: str = "") -> dict:
    """A reviewer's decision. Checked here, not trusted from the caller: the reviewer must exist, be active,
    have the right role, and approve exactly the payout they were shown (same idempotency key)."""
    with db() as conn, conn.transaction():
        reviewer = conn.execute("SELECT role, active FROM reviewers WHERE reviewer_id = %s", (reviewer_id,)).fetchone()
        payout = conn.execute("SELECT * FROM payouts WHERE payout_id = %s FOR UPDATE", (payout_id,)).fetchone()
        if payout is None:
            return fail("NOT_FOUND", "No such payout.")
        if reviewer is None or not reviewer["active"]:
            return fail("REVIEWER_NOT_ALLOWED", "Unknown or inactive reviewer.")
        if payout["idempotency_key"] != idempotency_key:
            return fail("APPROVAL_BINDING_MISMATCH", "The approval does not match this payout's amount, "
                                                     "beneficiary or policy version.")
        if payout["status"] != "PENDING_APPROVAL":
            return fail("ALREADY_DECIDED", "This payout was already decided.", status=payout["status"])
        if not can_approve(reviewer["role"], payout["approval_level"]):
            return fail("REVIEWER_NOT_ALLOWED", f"A {payout['approval_level']} approval needs a senior reviewer.")
        if approved and not _reserve(conn, payout["budget_id"], float(payout["amount"])):
            return fail("BUDGET_EXCEEDED", "The budget cannot cover this payout. Add budget, then approve again.")

        new_status = "APPROVED" if approved else "REJECTED"
        conn.execute(
            """UPDATE payouts SET status = %s, decided_by = %s, decision_note = %s, decided_at = NOW(), updated_at = NOW()
               WHERE payout_id = %s""",
            (new_status, reviewer_id, note, payout_id),
        )
    payout = get_payout(payout_id)
    _audit(payout, "payout_decided", status=new_status, reviewer_id=reviewer_id, note=note)
    return ok(code="DECISION_RECORDED", payout=payout)


# --------------------------------------------------------------------------------------------------
# Execute and reconcile
# --------------------------------------------------------------------------------------------------
def _set_status(payout_id: int, new_status: str, from_statuses: tuple) -> bool:
    with db() as conn:
        row = conn.execute(
            """UPDATE payouts SET status = %s, updated_at = NOW()
               WHERE payout_id = %s AND status = ANY(%s) RETURNING payout_id""",
            (new_status, payout_id, list(from_statuses)),
        ).fetchone()
    return row is not None


def _apply_provider_result(payout: dict, result: dict) -> dict:
    """Turn the provider's answer into our final state, moving the budget in the same transaction."""
    amount, payout_id = payout["amount"], payout["payout_id"]
    if result.get("status") == "COMPLETED":
        with db() as conn, conn.transaction():
            moved = conn.execute(
                """UPDATE payouts SET status = 'CONFIRMED', provider_ref = %s, updated_at = NOW()
                   WHERE payout_id = %s AND status IN ('SENT', 'UNKNOWN') RETURNING payout_id""",
                (result["provider_ref"], payout_id),
            ).fetchone()
            if moved:
                conn.execute("UPDATE budgets SET reserved = reserved - %s, spent = spent + %s WHERE budget_id = %s",
                             (amount, amount, payout["budget_id"]))
        _audit(payout, "payout_confirmed", provider_ref=result["provider_ref"],
               received_count=result.get("received_count"))
        return ok(code="PAID", payout=get_payout(payout_id))

    if result.get("status") == "FAILED":
        with db() as conn, conn.transaction():
            moved = conn.execute(
                """UPDATE payouts SET status = 'FAILED', updated_at = NOW()
                   WHERE payout_id = %s AND status IN ('SENT', 'UNKNOWN') RETURNING payout_id""", (payout_id,)
            ).fetchone()
            if moved:
                conn.execute("UPDATE budgets SET reserved = reserved - %s WHERE budget_id = %s",
                             (amount, payout["budget_id"]))
        _audit(payout, "payout_failed", provider=result)
        return fail("PAYMENT_FAILED", "The provider rejected the payout.", payout=get_payout(payout_id))

    return fail("PAYMENT_STATUS_UNKNOWN", f"Unexpected provider answer: {result}")


async def reconcile_payout(payout_id: int, provider) -> dict:
    """Ask the provider what happened to a SENT or UNKNOWN payout, and settle our record to match."""
    payout = get_payout(payout_id)
    if payout is None:
        return fail("NOT_FOUND", "No such payout.")
    if payout["status"] not in ("SENT", "UNKNOWN"):
        return ok(code="NOTHING_TO_RECONCILE", payout=payout)
    try:
        status = await asyncio.wait_for(provider.get_payout_status(payout["idempotency_key"]), PAYMENT_TIMEOUT_S)
    except Exception as exc:
        _audit(payout, "reconcile_failed", error=type(exc).__name__)
        return fail("STILL_UNKNOWN", "The provider could not be reached; the payout stays UNKNOWN.")

    if status.get("found"):
        _audit(payout, "reconciled", provider_status=status["status"], received_count=status.get("received_count"))
        return _apply_provider_result(payout, status)

    # The provider never received it, so sending is safe. Back to APPROVED; the caller decides when to send.
    _set_status(payout_id, "APPROVED", ("SENT", "UNKNOWN"))
    _audit(payout, "reconciled", provider_status="NOT_RECEIVED")
    return ok(code="NOT_RECEIVED", payout=get_payout(payout_id))


async def execute_payout(payout_id: int, provider) -> dict:
    """Send an APPROVED payout to the provider, at most once per call. SENT or UNKNOWN payouts are
    reconciled first. A timeout or error never triggers an automatic resend: the payout becomes UNKNOWN."""
    payout = get_payout(payout_id)
    if payout is None:
        return fail("NOT_FOUND", "No such payout.")
    if payout["status"] == "CONFIRMED":
        return ok(code="ALREADY_PAID", payout=payout)
    if payout["status"] in ("SENT", "UNKNOWN"):
        result = await reconcile_payout(payout_id, provider)
        if result.get("code") != "NOT_RECEIVED":
            return result                                   # settled (paid or failed) or still unknown
        payout = result["payout"]                           # back to APPROVED: safe to send below
    if payout["status"] != "APPROVED":
        return fail("NOT_APPROVED", f"Payout is {payout['status']}; only APPROVED payouts can be sent.")

    # Claim it. Only one caller can move APPROVED -> SENT; anyone else gets False and stops.
    if not _set_status(payout_id, "SENT", ("APPROVED",)):
        return fail("ALREADY_IN_PROGRESS", "Another process is sending this payout.")
    _audit(payout, "payout_sent", amount=payout["amount"], beneficiary=payout["beneficiary_phone"])

    try:
        result = await asyncio.wait_for(
            provider.initiate_payout(payout["idempotency_key"], payout["beneficiary_phone"], payout["amount"],
                                     payout["currency"]),
            PAYMENT_TIMEOUT_S,
        )
    except Exception as exc:                                # timeout, lost response, provider error
        _set_status(payout_id, "UNKNOWN", ("SENT",))
        _audit(payout, "payout_unknown", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        return fail("PAYMENT_STATUS_UNKNOWN", "No answer from the provider. Reconcile before any retry.",
                    payout=get_payout(payout_id))

    return _apply_provider_result(payout, result)
