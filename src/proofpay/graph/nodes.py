"""The workflow's nodes. Same pattern as the course's notebook 4:
- data nodes load facts, check nodes find problems, ONE plain-Python node decides (policy_decision);
- money moves only through payments/service.py;
- a node that cannot do its job sets `handoff_reason` and the router sends the run to `handoff`;
- every node appends its name to `path` and writes one audit row.

The agents (agents/) only produce facts and words: screening (Jev), requirements (RAG + structured output)
and communication (rewording). Every one of them fails safe: if it is down, the case goes to a person.
"""
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal

from langgraph.types import interrupt

from proofpay.agents.communication import word_message
from proofpay.agents.requirements import _with_hard_controls, extract_requirements
from proofpay.agents.screening import screen_submission_text
from proofpay.checks import check_criteria, confidence_from, risk_signals
from proofpay.config import ORG_ID
from proofpay.db import db, record_event
from proofpay.graph.state import ProofPayState
from proofpay.payments.provider_client import PaymentProvider
from proofpay.payments.service import (budget_available, create_payout, decide_payout, execute_payout,
                                       get_active_policy, get_payout, paid_today)
from proofpay.policy import Facts, Policy, decide

MAX_REVIEW_ATTEMPTS = 3


# --------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------
def _jsonable(row: dict | None) -> dict | None:
    """Database row -> plain JSON types, so the checkpointer can save it."""
    if row is None:
        return None
    out = {}
    for k, v in row.items():
        if isinstance(v, Decimal):
            v = float(v)
        elif isinstance(v, (datetime, date)):
            v = v.isoformat()
        out[k] = v
    return out


def _audit(state: ProofPayState, step: str, actor: str = "system", **detail) -> list:
    record_event(state["thread_id"], step, detail, submission_id=state["submission_id"], actor=actor)
    return [step]


def _handoff(state: ProofPayState, node: str, reason: str, exc: Exception | None = None) -> dict:
    """What a node returns when it cannot continue: record why, and let the router send the run to handoff."""
    error = {"node": node, "reason": reason}
    if exc is not None:
        error["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return {"handoff_reason": reason, "errors": [error], "path": _audit(state, node, **error)}


def _set_status(submission_id: str, task_id: str, status: str) -> None:
    """Keep the submission and its task in step. Both tables share these status names."""
    with db() as conn:
        conn.execute("UPDATE submissions SET status = %s WHERE submission_id = %s", (status, submission_id))
        conn.execute("UPDATE tasks SET status = %s WHERE task_id = %s", (status, task_id))


# --------------------------------------------------------------------------------------------------
# Load and check
# --------------------------------------------------------------------------------------------------
def load_submission(state: ProofPayState):
    try:
        with db() as conn:
            sub = conn.execute("SELECT * FROM submissions WHERE submission_id = %s",
                               (state["submission_id"],)).fetchone()
            task = conn.execute("SELECT * FROM tasks WHERE task_id = %s", (sub["task_id"],)).fetchone() if sub else None
            worker = conn.execute("SELECT * FROM workers WHERE worker_id = %s",
                                  (sub["worker_id"],)).fetchone() if sub else None
    except Exception as exc:
        return _handoff(state, "load_submission", "SERVICE_UNAVAILABLE", exc)
    if not (sub and task and worker):
        return _handoff(state, "load_submission", "SUBMISSION_NOT_FOUND")
    with db() as conn:
        conn.execute("UPDATE submissions SET status = 'VERIFYING' WHERE submission_id = %s", (sub["submission_id"],))
        conn.execute("UPDATE tasks SET status = 'SUBMITTED' WHERE task_id = %s", (task["task_id"],))
    return {
        "submission": _jsonable(sub), "task": _jsonable(task), "worker": _jsonable(worker), "review_attempts": 0,
        "path": _audit(state, "load_submission", task_id=task["task_id"], worker_id=worker["worker_id"],
                       amount=float(task["amount"])),
    }


def screen_submission(state: ProofPayState):
    """Jev: is the submitted text manipulative, and are the answers plausible? Never authorizes anything."""
    screening = screen_submission_text(state["submission"], state["task"])
    return {"screening": screening, "path": _audit(state, "screen_submission", actor="jev", **screening)}


def load_requirements(state: ProofPayState):
    """Requirements agent: RAG over the contract, structured criteria with checked citations.
    Any failure (Qdrant down, weak evidence, bad model output) still returns the hard-control criteria,
    without citations, so the case goes to a person rather than being paid on unclear criteria."""
    try:
        requirements = extract_requirements(state["task"], ORG_ID)
    except Exception as exc:
        requirements = {"criteria": [], "abstained": True, "error": f"{type(exc).__name__}: {str(exc)[:150]}"}
        requirements = _with_hard_controls(state["task"], [], requirements)
    return {"requirements": requirements,
            "path": _audit(state, "load_requirements", actor="requirements_agent",
                           criteria=[(c["id"], c["citation"]) for c in requirements["criteria"]],
                           abstained=requirements.get("abstained"), best_score=requirements.get("best_score"),
                           added_by_code=requirements.get("added_by_code"),
                           unsupported_citations=requirements.get("unsupported_citations"),
                           error=requirements.get("error"), cached=requirements.get("cached"),
                           model_calls=requirements.get("model_calls"),
                           failures=requirements.get("failures") or requirements.get("attempt_failures"))}


def check_risk(state: ProofPayState):
    try:
        risk = risk_signals(state["submission"], state["task"], state["worker"])
    except Exception as exc:
        return _handoff(state, "check_risk", "SERVICE_UNAVAILABLE", exc)
    return {"risk": risk, "path": _audit(state, "check_risk", actor="fraud_checks", **risk)}


def verify_evidence(state: ProofPayState):
    """Runs after screening, requirements and risk have all finished (the join)."""
    if state.get("handoff_reason"):
        return {"path": ["verify_evidence"]}                  # a parallel node failed: let the router hand off
    results = check_criteria(state["submission"], state["requirements"]["criteria"])
    verification = {"criteria": results, "confidence": confidence_from(results)}
    return {"verification": verification,
            "path": _audit(state, "verify_evidence", actor="verification_agent",
                           passed=[r["id"] for r in results if r["passed"]],
                           failed=[r["id"] for r in results if not r["passed"]],
                           confidence=verification["confidence"])}


# --------------------------------------------------------------------------------------------------
# Decide
# --------------------------------------------------------------------------------------------------
def policy_decision(state: ProofPayState):
    """The only place a route is chosen. Plain Python: the policy module, fed with facts."""
    sub, task, worker = state["submission"], state["task"], state["worker"]
    risk, verification = state["risk"], state["verification"]
    try:
        policy = get_active_policy(ORG_ID)
        facts = Facts(
            amount=float(task["amount"]),
            paid_today=paid_today(worker["worker_id"], exclude_submission_id=sub["submission_id"]),
            budget_available=budget_available(task["budget_id"]),
            failed_criteria=[r["text"] for r in verification["criteria"] if r["passed"] is False],
            confidence=verification["confidence"],
            duplicate_photo=risk["duplicate_photo"],
            suspicious_text=state["screening"]["suspicious"],
            answers_implausible=state["screening"].get("answers_implausible", False),
            screening_unavailable=state["screening"].get("unavailable", False),
            worker_flagged=risk["worker_flagged"],
            gps_outside_radius=risk["gps_outside_radius"],
            payout_phone_changed_recently=risk["payout_phone_changed_recently"],
            requirements_changed=risk["requirements_changed"],
            unusual_frequency=risk["unusual_frequency"],
        )
        decision = decide(facts, policy)
        recommendation = {"PAY": "APPROVE", "REVIEW": "REVIEW", "HOLD": "HOLD", "CORRECT": "CORRECT"}[decision.route]
        with db() as conn:
            conn.execute(
                """INSERT INTO verification_reports (submission_id, criteria, risk_signals, all_passed, confidence,
                                                     recommendation)
                   VALUES (%s, %s::jsonb, %s::jsonb, %s, %s, %s)""",
                (sub["submission_id"], _json(verification["criteria"]), _json(risk),
                 not facts.failed_criteria, verification["confidence"], recommendation),
            )
    except Exception as exc:
        return _handoff(state, "policy_decision", "SERVICE_UNAVAILABLE", exc)

    result = {**asdict(decision), "policy": asdict(policy), "paid_today": facts.paid_today}
    return {"decision": result,
            "path": _audit(state, "policy_decision", route=decision.route, approval_level=decision.approval_level,
                           reasons=decision.reasons, policy_version=policy.version, paid_today=facts.paid_today)}


def _json(value) -> str:
    import json
    return json.dumps(value, default=str)


# --------------------------------------------------------------------------------------------------
# Act
# --------------------------------------------------------------------------------------------------
def request_correction(state: ProofPayState):
    sub, task = state["submission"], state["task"]
    _set_status(sub["submission_id"], task["task_id"], "NEEDS_CORRECTION")
    missing = [r["text"] for r in state["verification"]["criteria"] if r["passed"] is False]
    message = (f"Your submission for {task['title']} is incomplete. Please resubmit with: "
               + "; ".join(missing) + ".")
    return {"outcome": "CORRECTION_REQUESTED", "message": message,
            "path": _audit(state, "request_correction", missing=missing)}


def create_payout_node(state: ProofPayState):
    sub, task, decision = state["submission"], state["task"], state["decision"]
    policy = Policy(**decision["policy"])
    result = create_payout(sub["submission_id"], decision["approval_level"], policy)
    if not result["ok"]:
        return _handoff(state, "create_payout", result["code"])
    payout = result["payout"]
    status = {"HOLD": "ON_HOLD", "REVIEW": "UNDER_REVIEW"}.get(decision["route"], "APPROVED")
    _set_status(sub["submission_id"], task["task_id"], status)
    return {"payout": payout,
            "path": _audit(state, "create_payout", payout_id=payout["payout_id"], status=payout["status"],
                           approval_level=payout["approval_level"], replay=not result["created"])}


def human_review(state: ProofPayState):
    """LangGraph pauses here; the run is saved in Postgres and can be resumed by any process, any time later.
    No side effects before interrupt(): on resume this node runs again from the top."""
    payout, decision = state["payout"], state["decision"]
    answer = interrupt({
        "question": "Approve this payout?",
        "submission_id": state["submission_id"],
        "task": state["task"]["title"],
        "worker": state["worker"]["name"],
        "amount": payout["amount"],
        "beneficiary_phone": payout["beneficiary_phone"],
        "approval_level": payout["approval_level"],
        "route": decision["route"],
        "reasons": decision["reasons"],
        "criteria": [{"text": c["text"], "passed": c["passed"], "citation": c["citation"]}
                     for c in state["verification"]["criteria"]],
        "risk": state["risk"],
        "payout_id": payout["payout_id"],
        "idempotency_key": payout["idempotency_key"],      # the reviewer approves exactly these terms
        "actions": ["approve", "reject", "request_changes"],
    })
    return {"review": answer, "path": ["human_review"]}


def record_decision(state: ProofPayState):
    """Check and apply the reviewer's answer. The payment service re-checks role, activity and binding."""
    review = state.get("review") or {}
    attempts = state.get("review_attempts", 0) + 1
    action = review.get("action")
    if action not in ("approve", "reject", "request_changes"):
        update = {"review": None, "review_attempts": attempts,
                  "path": _audit(state, "record_decision", accepted=False, reason="UNKNOWN_ACTION", action=action)}
        if attempts >= MAX_REVIEW_ATTEMPTS:
            update["handoff_reason"] = "APPROVAL_FAILED"
        return update

    result = decide_payout(state["payout"]["payout_id"], str(review.get("reviewer_id", "")), action == "approve",
                           str(review.get("idempotency_key", "")), review.get("note", ""))
    if not result["ok"]:
        update = {"review": None, "review_attempts": attempts,
                  "path": _audit(state, "record_decision", actor=str(review.get("reviewer_id")), accepted=False,
                                 reason=result["code"])}
        if result["code"] in ("BUDGET_EXCEEDED", "NOT_FOUND") or attempts >= MAX_REVIEW_ATTEMPTS:
            update["handoff_reason"] = result["code"] if result["code"] != "REVIEWER_NOT_ALLOWED" else "APPROVAL_FAILED"
        return update

    payout = result["payout"]
    sub, task = state["submission"], state["task"]
    status, outcome = {"approve": ("APPROVED", None), "reject": ("REJECTED", "REJECTED"),
                       "request_changes": ("NEEDS_CORRECTION", "CORRECTION_REQUESTED")}[action]
    _set_status(sub["submission_id"], task["task_id"], status)
    update = {"payout": payout, "review_attempts": attempts}
    if outcome:
        update["outcome"] = outcome
    return {**update,
            "path": _audit(state, "record_decision", actor=review["reviewer_id"], accepted=True, action=action,
                           note=review.get("note", ""))}


async def execute_payout_node(state: ProofPayState):
    """Send the payout. If the answer is lost, reconcile once straight away (never a blind resend)."""
    payout_id = state["payout"]["payout_id"]
    try:
        provider = await PaymentProvider.connect()
        result = await execute_payout(payout_id, provider)
        if result.get("code") == "PAYMENT_STATUS_UNKNOWN":
            result = await execute_payout(payout_id, provider)     # reconciles first; resends only if never received
    except Exception as exc:
        return _handoff(state, "execute_payout", "PROVIDER_UNAVAILABLE", exc)

    paid = result.get("code") in ("PAID", "ALREADY_PAID")
    sub, task = state["submission"], state["task"]
    if paid:
        _set_status(sub["submission_id"], task["task_id"], "PAID")
    payout = get_payout(payout_id)
    return {"payout": payout, "payment": {"code": result.get("code"), "ok": result["ok"]},
            "outcome": "PAID" if paid else "PAYMENT_UNRESOLVED",
            "path": _audit(state, "execute_payout", actor="payment_service", code=result.get("code"),
                           status=payout["status"], provider_ref=payout.get("provider_ref"))}


# --------------------------------------------------------------------------------------------------
# Tell people, or hand off
# --------------------------------------------------------------------------------------------------
def notify_worker(state: ProofPayState):
    """Code decides WHAT to say (Step 9 lets a model reword it, as in the course's `respond` node)."""
    task, payout = state["task"], state.get("payout") or {}
    outcome = state.get("outcome") or "PROCESSING"
    message = state.get("message") or {
        "PAID": (f"We have paid you KES {payout.get('amount', 0):,.0f} for your survey of {task['shop_name']}. "
                 f"The money was sent to your mobile money number {payout.get('beneficiary_phone')}."),
        "REJECTED": f"Your submission for {task['title']} was reviewed and not approved.",
        "CORRECTION_REQUESTED": f"A reviewer asked for changes to your submission for {task['title']}. Please resubmit.",
        "PAYMENT_UNRESOLVED": f"Your payment for {task['title']} is being confirmed with the provider. No action needed.",
    }.get(outcome, f"Your submission for {task['title']} is being processed.")
    worded = word_message(message)                      # the model rewords; numbers are checked against the draft
    with db() as conn:
        conn.execute(
            """INSERT INTO notifications (recipient_type, recipient_id, submission_id, kind, message)
               VALUES ('WORKER', %s, %s, %s, %s)""",
            (state["worker"]["worker_id"], state["submission_id"], outcome, worded["text"]),
        )
    return {"outcome": outcome, "message": worded["text"],
            "path": _audit(state, "notify_worker", actor="communication_agent", outcome=outcome,
                           draft=message, reworded=worded["reworded"], fallback_reason=worded.get("reason"))}


def handoff(state: ProofPayState):
    """No model here on purpose: the failure path must not depend on another call that could fail."""
    reason = state.get("handoff_reason") or "SERVICE_UNAVAILABLE"
    with db() as conn:
        conn.execute(
            """INSERT INTO notifications (recipient_type, recipient_id, submission_id, kind, message)
               VALUES ('REVIEWER', 'ops-team', %s, 'HANDOFF', %s)""",
            (state["submission_id"], f"Submission {state['submission_id']} needs a person: {reason}."),
        )
    return {"outcome": "HANDED_OFF", "message": "Your submission needs a manual check. Our team will follow up.",
            "path": _audit(state, "handoff", reason=reason)}
