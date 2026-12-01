"""The dispute workflow: a worker contests a rejected payout; a person decides with an agent-prepared brief.

    load_case -> prepare_brief -> dispute_review (interrupt) -> record_dispute_decision -+-> execute_payout -> notify_worker
                                        ^                              |                 +-> notify_worker   (upheld)
                                        +------- refused reviewer -----+                 +-> handoff

Durable like the main graph: the paused review lives in Postgres and is resumed by a new process.
Rules enforced in code (DISPUTE-01 §1): a dispute must be raised within 7 days of the rejection; the reviewer
must be active, must NOT be the one who rejected it, and needs at least the original approval level.
An overturn creates a DISPUTE payout through the payment service, so every money rule still applies:
budget reservation, approval binding, exactly-once execution, and at most one live payout per task.
"""
import operator
import uuid
from typing import Annotated, TypedDict

import psycopg
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from proofpay.agents.dispute import prepare_brief
from proofpay.config import ORG_ID
from proofpay.db import db, fail, ok, record_event
from proofpay.graph.nodes import _jsonable, execute_payout_node, handoff, notify_worker
from proofpay.payments.service import create_payout, decide_payout, get_active_policy
from proofpay.policy import can_approve

DISPUTE_WINDOW_DAYS = 7
MAX_REVIEW_ATTEMPTS = 3


class DisputeState(TypedDict, total=False):
    dispute_id: int
    submission_id: str
    thread_id: str
    submission: dict
    task: dict
    worker: dict
    case: dict
    brief: dict
    review: dict | None
    review_attempts: int
    payout: dict | None
    outcome: str
    message: str
    handoff_reason: str | None
    path: Annotated[list, operator.add]
    errors: Annotated[list, operator.add]


def _audit(state: DisputeState, step: str, actor: str = "system", **detail) -> list:
    record_event(state["thread_id"], step, {"dispute_id": state["dispute_id"], **detail},
                 submission_id=state["submission_id"], actor=actor)
    return [step]


# --------------------------------------------------------------------------------------------------
# Opening a dispute (called by the CLI before the graph starts)
# --------------------------------------------------------------------------------------------------
def open_dispute(submission_id: str, reason: str) -> dict:
    """Checks the dispute is allowed and creates it. Returns ok(dispute_id, thread_id) or fail(code)."""
    with db() as conn:
        payout = conn.execute(
            """SELECT p.payout_id, p.status, p.decided_by, p.decided_at > NOW() - make_interval(days => %s) AS in_window,
                      s.worker_id, s.status AS submission_status
               FROM payouts p JOIN submissions s USING (submission_id)
               WHERE p.submission_id = %s ORDER BY p.payout_id DESC LIMIT 1""",
            (DISPUTE_WINDOW_DAYS, submission_id),
        ).fetchone()
        if payout is None or payout["status"] != "REJECTED":
            return fail("NOT_DISPUTABLE", "Only a rejected payout can be disputed.")
        if not payout["in_window"]:
            return fail("DISPUTE_WINDOW_CLOSED", f"Disputes must be raised within {DISPUTE_WINDOW_DAYS} days.")
        thread_id = f"DSP-{submission_id}-{uuid.uuid4().hex[:6]}"
        try:
            row = conn.execute(
                """INSERT INTO disputes (submission_id, worker_id, reason, thread_id, original_payout_id, original_reviewer)
                   VALUES (%s, %s, %s, %s, %s, %s) RETURNING dispute_id""",
                (submission_id, payout["worker_id"], reason, thread_id, payout["payout_id"], payout["decided_by"]),
            ).fetchone()
        except psycopg.errors.UniqueViolation:
            return fail("DISPUTE_ALREADY_OPEN", "This submission already has an open dispute.")
        conn.execute("UPDATE submissions SET status = 'UNDER_REVIEW' WHERE submission_id = %s", (submission_id,))
        conn.execute("UPDATE tasks SET status = 'DISPUTED' WHERE task_id = (SELECT task_id FROM submissions "
                     "WHERE submission_id = %s)", (submission_id,))
    return ok(dispute_id=row["dispute_id"], thread_id=thread_id)


# --------------------------------------------------------------------------------------------------
# Nodes
# --------------------------------------------------------------------------------------------------
def load_case(state: DisputeState):
    """Everything the brief and the reviewer need, read from the records (not from the worker)."""
    with db() as conn:
        d = conn.execute("SELECT * FROM disputes WHERE dispute_id = %s", (state["dispute_id"],)).fetchone()
        sub = conn.execute("SELECT * FROM submissions WHERE submission_id = %s", (d["submission_id"],)).fetchone()
        task = conn.execute("SELECT * FROM tasks WHERE task_id = %s", (sub["task_id"],)).fetchone()
        worker = conn.execute("SELECT * FROM workers WHERE worker_id = %s", (sub["worker_id"],)).fetchone()
        payout = conn.execute("SELECT * FROM payouts WHERE payout_id = %s", (d["original_payout_id"],)).fetchone()
        report = conn.execute("SELECT criteria, risk_signals FROM verification_reports WHERE submission_id = %s "
                              "ORDER BY report_id DESC LIMIT 1", (sub["submission_id"],)).fetchone()
        decision = conn.execute("SELECT detail FROM audit_events WHERE submission_id = %s AND step = 'policy_decision' "
                                "ORDER BY event_id DESC LIMIT 1", (sub["submission_id"],)).fetchone()
    case = {
        "task_title": task["title"], "amount": float(task["amount"]), "radius_m": task["radius_m"],
        "original_reviewer": d["original_reviewer"], "original_level": payout["approval_level"],
        "reviewer_note": payout["decision_note"], "reasons": (decision or {}).get("detail", {}).get("reasons", []),
        "criteria": (report or {}).get("criteria", []), "risk": (report or {}).get("risk_signals", {}),
        "worker_reason": d["reason"],
    }
    return {"submission": _jsonable(sub), "task": _jsonable(task), "worker": _jsonable(worker), "case": case,
            "review_attempts": 0,
            "path": _audit(state, "load_case", original_reviewer=case["original_reviewer"], reasons=case["reasons"])}


def prepare_brief_node(state: DisputeState):
    brief = prepare_brief(state["case"], ORG_ID)
    with db() as conn:
        conn.execute("UPDATE disputes SET summary = %s WHERE dispute_id = %s", (brief["summary"], state["dispute_id"]))
    return {"brief": brief,
            "path": _audit(state, "prepare_brief", actor="dispute_agent", recommendation=brief["recommendation"],
                           sources=brief["sources"], unsupported_sources=brief["unsupported_sources"],
                           fallback=brief["fallback"], screening=brief["screening"])}


def dispute_review(state: DisputeState):
    """Pause for a person. No side effects before interrupt(): this node re-runs on resume."""
    case, brief = state["case"], state["brief"]
    answer = interrupt({
        "question": "Uphold or overturn this rejection?",
        "dispute_id": state["dispute_id"], "submission_id": state["submission_id"],
        "task": case["task_title"], "worker": state["worker"]["name"], "amount": case["amount"],
        "original_reviewer": case["original_reviewer"], "original_level": case["original_level"],
        "reasons": case["reasons"], "worker_statement": case["worker_reason"],
        "brief": brief, "actions": ["uphold", "overturn"],
    })
    return {"review": answer, "path": ["dispute_review"]}


def record_dispute_decision(state: DisputeState):
    review, case = state.get("review") or {}, state["case"]
    attempts = state.get("review_attempts", 0) + 1
    reviewer_id, action, note = str(review.get("reviewer_id", "")), review.get("action"), review.get("note", "")

    def refuse(reason: str):
        update = {"review": None, "review_attempts": attempts,
                  "path": _audit(state, "record_dispute_decision", actor=reviewer_id, accepted=False, reason=reason)}
        if attempts >= MAX_REVIEW_ATTEMPTS:
            update["handoff_reason"] = "DISPUTE_DECISION_FAILED"
        return update

    with db() as conn:
        reviewer = conn.execute("SELECT role, active FROM reviewers WHERE reviewer_id = %s", (reviewer_id,)).fetchone()
    if action not in ("uphold", "overturn"):
        return refuse("UNKNOWN_ACTION")
    if reviewer is None or not reviewer["active"]:
        return refuse("REVIEWER_NOT_ALLOWED")
    if reviewer_id == case["original_reviewer"]:
        return refuse("SAME_REVIEWER_AS_ORIGINAL")                  # DISPUTE-01 §1
    if not can_approve(reviewer["role"], case["original_level"]):
        return refuse("INSUFFICIENT_APPROVAL_LEVEL")

    update = {"review_attempts": attempts}
    if action == "overturn":
        # Pay through the payment service: same budget, binding and exactly-once rules as any payout.
        created = create_payout(state["submission_id"], case["original_level"], get_active_policy(ORG_ID), "DISPUTE")
        if not created["ok"]:
            return {**update, "handoff_reason": created["code"],
                    "path": _audit(state, "record_dispute_decision", actor=reviewer_id, accepted=False,
                                   reason=created["code"])}
        payout = created["payout"]
        if payout["status"] == "PENDING_APPROVAL":
            approved = decide_payout(payout["payout_id"], reviewer_id, True, payout["idempotency_key"],
                                     f"Dispute {state['dispute_id']} overturned: {note}")
            if not approved["ok"]:
                return {**update, "handoff_reason": approved["code"],
                        "path": _audit(state, "record_dispute_decision", actor=reviewer_id, accepted=False,
                                       reason=approved["code"])}
            payout = approved["payout"]
        update["payout"] = payout

    status = "OVERTURNED" if action == "overturn" else "UPHELD"
    with db() as conn:
        conn.execute("""UPDATE disputes SET status = %s, decided_by = %s, decision_note = %s, decided_at = NOW()
                        WHERE dispute_id = %s AND status = 'OPEN'""", (status, reviewer_id, note, state["dispute_id"]))
        if action == "uphold":
            conn.execute("UPDATE submissions SET status = 'REJECTED' WHERE submission_id = %s", (state["submission_id"],))
            conn.execute("UPDATE tasks SET status = 'REJECTED' WHERE task_id = %s", (state["task"]["task_id"],))
    if action == "uphold":
        update["outcome"] = "DISPUTE_UPHELD"
        update["message"] = (f"Your dispute about {case['task_title']} was reviewed by a second reviewer. "
                             f"The original decision stands.")
    return {**update, "path": _audit(state, "record_dispute_decision", actor=reviewer_id, accepted=True,
                                     decision=status, note=note)}


# --------------------------------------------------------------------------------------------------
# Routers and graph
# --------------------------------------------------------------------------------------------------
def route_after_record(state: DisputeState):
    if state.get("handoff_reason"):
        return "handoff"
    if state.get("review") is None:
        return "dispute_review"                                # refused: ask again
    if state.get("payout"):
        return "execute_payout"
    return "notify_worker"


def route_after_execute(state: DisputeState):
    return "handoff" if state.get("handoff_reason") else "notify_worker"


def build_dispute_graph(checkpointer):
    builder = StateGraph(DisputeState)
    for name, fn in [("load_case", load_case), ("prepare_brief", prepare_brief_node), ("dispute_review", dispute_review),
                     ("record_dispute_decision", record_dispute_decision), ("execute_payout", execute_payout_node),
                     ("notify_worker", notify_worker), ("handoff", handoff)]:
        builder.add_node(name, fn)
    builder.add_edge(START, "load_case")
    builder.add_edge("load_case", "prepare_brief")
    builder.add_edge("prepare_brief", "dispute_review")
    builder.add_edge("dispute_review", "record_dispute_decision")
    builder.add_conditional_edges("record_dispute_decision", route_after_record,
                                  ["dispute_review", "execute_payout", "notify_worker", "handoff"])
    builder.add_conditional_edges("execute_payout", route_after_execute, ["notify_worker", "handoff"])
    builder.add_edge("notify_worker", END)
    builder.add_edge("handoff", END)
    return builder.compile(checkpointer=checkpointer)
