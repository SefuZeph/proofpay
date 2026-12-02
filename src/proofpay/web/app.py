"""ProofPay web console: a thin JSON API over the functions the CLI already uses, plus four pages:
a landing page, the field agent page (/agent), the reviewer page (/review) and the finance page (/admin).

No business logic lives here. Every rule stays in policy.py and payments/service.py, every decision goes
through the same LangGraph workflows, so the UI cannot bypass a check and the evals still cover it.
There is no login in this sandbox: the pages are views, and the server re-checks every action anyway
(a reviewer's role and level, a dispute's original reviewer, which agent owns a task).
The graphs are built once at startup on the Postgres checkpointer: restart the server mid-approval,
reload the page, and the paused approval is still there.

Run: uv run python -m proofpay.web        then open http://127.0.0.1:8000
"""
import asyncio
import json
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from langgraph.types import Command
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from proofpay.agents.requirements import warm_up
from proofpay.config import EVIDENCE_DIR, LANGFUSE_TRACING, ORG_ID, get_langfuse
from proofpay.db import db, reset_data
from proofpay.graph.build import open_graph
from proofpay.graph.dispute import build_dispute_graph, open_dispute
from proofpay.policy import can_approve
from proofpay.run import create_submission, ensure_sample_photos, load_scenarios, make_config, online_checks

STATIC = Path(__file__).parent / "static"


def j(data, status: int = 200) -> JSONResponse:
    """JSON with dates and decimals turned into strings."""
    return JSONResponse(json.loads(json.dumps(data, default=str)), status_code=status)


def error(message: str, status: int = 400) -> JSONResponse:
    return j({"error": message}, status)


@asynccontextmanager
async def lifespan(app: Starlette):
    try:                                       # have every contract's criteria ready before the first submission
        for line in await asyncio.to_thread(warm_up, ORG_ID):
            print("Requirements:", line)
    except Exception as exc:                   # never block startup: submissions extract on demand instead
        print("Requirements warm-up skipped:", type(exc).__name__)
    async with open_graph() as graph, open_graph(build_dispute_graph) as dispute_graph:
        app.state.graph, app.state.dispute_graph = graph, dispute_graph
        yield


# --------------------------------------------------------------------------------------------------
# Running the workflows (same as the CLI, with online scores in Langfuse)
# --------------------------------------------------------------------------------------------------
async def invoke(graph, graph_input, thread_id: str, submission_id: str) -> dict:
    result = await graph.ainvoke(graph_input, config=make_config(thread_id))
    if LANGFUSE_TRACING:
        langfuse = get_langfuse()[0]
        for name, value in online_checks(submission_id).items():
            langfuse.create_score(session_id=thread_id, name=name, value=value, data_type="BOOLEAN")
        langfuse.flush()
    return result


def last_refusal(submission_id: str) -> str | None:
    """If the latest reviewer answer was refused, the reason code (e.g. SAME_REVIEWER_AS_ORIGINAL)."""
    with db() as conn:
        row = conn.execute(
            """SELECT detail FROM audit_events WHERE submission_id = %s
               AND step IN ('record_decision', 'record_dispute_decision') ORDER BY event_id DESC LIMIT 1""",
            (submission_id,)).fetchone()
    if row and not row["detail"].get("accepted", False):
        return row["detail"].get("reason")
    return None


def summarize(result: dict) -> dict:
    decision = result.get("decision") or {}
    waiting = result["__interrupt__"][0].value if result.get("__interrupt__") else None
    return {"path": result.get("path", []), "route": decision.get("route"),
            "approval_level": decision.get("approval_level"), "reasons": decision.get("reasons", []),
            "paused": waiting is not None, "waiting_for": waiting,
            "outcome": result.get("outcome"), "message": result.get("message")}


async def waiting_payload(graph, thread_id: str) -> dict | None:
    snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    return snapshot.interrupts[0].value if snapshot.interrupts else None


# --------------------------------------------------------------------------------------------------
# Read endpoints
# --------------------------------------------------------------------------------------------------
def page(name: str):
    async def handler(request: Request):
        return FileResponse(STATIC / name)
    return handler


async def workers(request: Request):
    """Agents who have demo tasks (for the "Sign in as" picker on the agent page)."""
    scenario_tasks = list(load_scenarios())
    with db() as conn:
        rows = conn.execute(
            """SELECT DISTINCT w.worker_id, w.name FROM workers w JOIN tasks t USING (worker_id)
               WHERE t.task_id = ANY(%s) ORDER BY w.name""", (scenario_tasks,)).fetchall()
    return j(rows)


async def agent_view(request: Request):
    """One agent's world: their tasks, their submissions, the messages they were sent."""
    worker_id = request.path_params["worker_id"]
    scenarios = load_scenarios()
    with db() as conn:
        worker = conn.execute("SELECT worker_id, name, payout_phone FROM workers WHERE worker_id = %s",
                              (worker_id,)).fetchone()
        if worker is None:
            return error("No such agent.", 404)
        tasks = conn.execute(
            """SELECT t.task_id, t.title, t.shop_name, t.amount, t.status, t.due_at,
                      EXISTS (SELECT 1 FROM payouts p WHERE p.task_id = t.task_id
                              AND p.status NOT IN ('REJECTED', 'FAILED')) AS has_live_payout
               FROM tasks t WHERE t.worker_id = %s AND t.task_id = ANY(%s) ORDER BY t.task_id""",
            (worker_id, list(scenarios))).fetchall()
        subs = conn.execute(
            """SELECT s.submission_id, s.task_id, s.status, s.submitted_at, t.shop_name, t.amount,
                      (SELECT status FROM payouts p WHERE p.submission_id = s.submission_id
                       ORDER BY payout_id DESC LIMIT 1) AS payout_status,
                      (SELECT detail FROM audit_events a WHERE a.submission_id = s.submission_id
                       AND a.step = 'policy_decision' ORDER BY event_id DESC LIMIT 1) AS decision,
                      (SELECT status FROM disputes d WHERE d.submission_id = s.submission_id
                       ORDER BY dispute_id DESC LIMIT 1) AS dispute_status
               FROM submissions s JOIN tasks t USING (task_id)
               WHERE s.worker_id = %s AND s.thread_id NOT LIKE 'hist-%%' ORDER BY s.submitted_at DESC""",
            (worker_id,)).fetchall()
        messages = conn.execute(
            """SELECT submission_id, kind, message, created_at FROM notifications
               WHERE recipient_type = 'WORKER' AND recipient_id = %s ORDER BY notification_id DESC""",
            (worker_id,)).fetchall()
    for t in tasks:
        t["scenario"] = scenarios[t["task_id"]]["scenario"]
        t["can_submit"] = not t["has_live_payout"] and t["status"] in ("ASSIGNED", "NEEDS_CORRECTION")
    return j({"worker": worker, "tasks": tasks, "submissions": subs, "messages": messages})


def why_not(reviewer: dict | None, item: dict) -> str | None:
    """Why this reviewer cannot decide this item, in plain words (None if they can). The server
    applies the same rules again when the decision arrives; this only explains them up front."""
    if reviewer is None:
        return "Choose who you are first."
    if not reviewer["active"]:
        return "Your reviewer account is inactive."
    if item["kind"] == "dispute":
        if reviewer["reviewer_id"] == item["original_reviewer"]:
            return "You rejected this payout, so a different reviewer must decide the dispute."
        if not can_approve(reviewer["role"], item["original_level"]):
            return "This dispute needs a senior reviewer."
        return None
    if not can_approve(reviewer["role"], item["approval_level"]):
        return "This payout needs a senior reviewer."
    return None


async def provider_ledger(request: Request):
    """What the (mock) payment provider received: one row per payout instruction, with its send count."""
    with db() as conn:
        rows = conn.execute(
            """SELECT i.provider_ref, i.amount, i.beneficiary_phone, i.status, i.received_count, i.created_at,
                      p.submission_id, p.purpose, w.name AS worker
               FROM provider.payout_instructions i LEFT JOIN payouts p USING (idempotency_key)
               LEFT JOIN workers w ON w.worker_id = p.worker_id
               ORDER BY i.created_at DESC""").fetchall()
    return j(rows)


async def overview(request: Request):
    with db() as conn:
        p = conn.execute(
            """SELECT COALESCE(SUM(amount) FILTER (WHERE status = 'CONFIRMED'), 0) AS disbursed,
                      COUNT(*) FILTER (WHERE status = 'CONFIRMED') AS paid,
                      COUNT(*) FILTER (WHERE status = 'CONFIRMED' AND decided_by = 'system:auto') AS paid_auto,
                      COUNT(*) FILTER (WHERE status = 'PENDING_APPROVAL') AS pending
               FROM payouts""").fetchone()
        disputes = conn.execute("SELECT COUNT(*) AS n FROM disputes WHERE status = 'OPEN'").fetchone()["n"]
        budget = conn.execute("SELECT name, total, reserved, spent FROM budgets LIMIT 1").fetchone()
        org = conn.execute("SELECT name FROM organizations LIMIT 1").fetchone()
    return j({"organization": org["name"] if org else "", "budget": budget, "disbursed": p["disbursed"],
              "paid": p["paid"], "paid_auto": p["paid_auto"], "waiting": p["pending"] + disputes})


async def submissions(request: Request):
    with db() as conn:
        rows = conn.execute(
            """SELECT s.submission_id, s.task_id, s.status, s.submitted_at, t.title, t.shop_name, t.amount,
                      w.name AS worker,
                      (SELECT status FROM payouts p WHERE p.submission_id = s.submission_id
                       ORDER BY payout_id DESC LIMIT 1) AS payout_status,
                      (SELECT detail FROM audit_events a WHERE a.submission_id = s.submission_id
                       AND a.step = 'policy_decision' ORDER BY event_id DESC LIMIT 1) AS decision,
                      (SELECT status FROM disputes d WHERE d.submission_id = s.submission_id
                       ORDER BY dispute_id DESC LIMIT 1) AS dispute_status
               FROM submissions s JOIN tasks t USING (task_id) JOIN workers w ON w.worker_id = s.worker_id
               WHERE s.thread_id NOT LIKE 'hist-%%' ORDER BY s.submitted_at DESC""").fetchall()
    return j(rows)


async def submission_detail(request: Request):
    sid = request.path_params["submission_id"]
    with db() as conn:
        sub = conn.execute(
            """SELECT s.*, t.title, t.shop_name, t.amount, t.radius_m, w.name AS worker, w.payout_phone
               FROM submissions s JOIN tasks t USING (task_id) JOIN workers w ON w.worker_id = s.worker_id
               WHERE s.submission_id = %s""", (sid,)).fetchone()
        if sub is None:
            return error("No such submission.", 404)
        report = conn.execute("SELECT criteria, risk_signals, confidence, recommendation FROM verification_reports "
                              "WHERE submission_id = %s ORDER BY report_id DESC LIMIT 1", (sid,)).fetchone()
        payouts = conn.execute(
            """SELECT p.payout_id, p.purpose, p.amount, p.status, p.approval_level, p.decided_by, p.decision_note,
                      p.beneficiary_phone, i.provider_ref, i.status AS provider_status,
                      COALESCE(i.received_count, 0) AS provider_received
               FROM payouts p LEFT JOIN provider.payout_instructions i USING (idempotency_key)
               WHERE p.submission_id = %s ORDER BY p.payout_id""", (sid,)).fetchall()
        disputes = conn.execute("SELECT dispute_id, reason, status, summary, decided_by, decision_note, thread_id "
                                "FROM disputes WHERE submission_id = %s ORDER BY dispute_id", (sid,)).fetchall()
        events = conn.execute("SELECT step, actor, detail, created_at FROM audit_events WHERE submission_id = %s "
                              "ORDER BY event_id", (sid,)).fetchall()
    decision = next((e["detail"] for e in reversed(events) if e["step"] == "policy_decision"), None)
    return j({"submission": sub, "report": report, "decision": decision, "payouts": payouts,
              "disputes": [{k: v for k, v in d.items() if k != "thread_id"} for d in disputes], "audit": events,
              "photo_url": f"/evidence/{sub['photo_path']}" if sub["photo_path"] else None})


async def pending(request: Request):
    graph, dispute_graph = request.app.state.graph, request.app.state.dispute_graph
    with db() as conn:
        approvals = conn.execute(
            """SELECT p.submission_id, s.thread_id FROM payouts p JOIN submissions s USING (submission_id)
               WHERE p.status = 'PENDING_APPROVAL' ORDER BY p.created_at""").fetchall()
        disputes = conn.execute("SELECT submission_id, thread_id FROM disputes WHERE status = 'OPEN' "
                                "ORDER BY created_at").fetchall()
    items = []
    for a in approvals:
        payload = await waiting_payload(graph, a["thread_id"])
        if payload:
            items.append({"kind": "approval", **payload})
    for d in disputes:
        payload = await waiting_payload(dispute_graph, d["thread_id"])
        if payload:
            items.append({"kind": "dispute", **payload})

    reviewer_id = request.query_params.get("reviewer_id")       # the reviewer page asks "what can I decide?"
    if reviewer_id:
        with db() as conn:
            reviewer = conn.execute("SELECT reviewer_id, role, active FROM reviewers WHERE reviewer_id = %s",
                                    (reviewer_id,)).fetchone()
        for it in items:
            it["why_not"] = why_not(reviewer, it)
            it["can_decide"] = it["why_not"] is None
    return j(items)


async def scenarios(request: Request):
    with db() as conn:
        tasks = {r["task_id"]: r for r in conn.execute(
            "SELECT task_id, title, amount, status, (SELECT name FROM workers w WHERE w.worker_id = t.worker_id) AS worker "
            "FROM tasks t WHERE status <> 'PAID' OR task_id IN (SELECT task_id FROM submissions "
            "WHERE thread_id NOT LIKE 'hist-%%')").fetchall()}
    out = []
    for task_id, s in load_scenarios().items():
        t = tasks.get(task_id)
        if t:
            out.append({"task_id": task_id, "scenario": s["scenario"], "title": t["title"], "worker": t["worker"],
                        "amount": t["amount"], "task_status": t["status"]})
    return j(out)


async def reviewers(request: Request):
    with db() as conn:
        return j(conn.execute("SELECT reviewer_id, name, role, active FROM reviewers ORDER BY role DESC, name").fetchall())


async def evidence(request: Request):
    """Serve a stored photo. Only files inside evidence/ can be read."""
    target = (EVIDENCE_DIR / request.path_params["path"]).resolve()
    if not target.is_relative_to(EVIDENCE_DIR.resolve()) or not target.is_file():
        return Response(status_code=404)
    return FileResponse(target)


# --------------------------------------------------------------------------------------------------
# Action endpoints
# --------------------------------------------------------------------------------------------------
def owns(worker_id: str | None, task_id: str | None = None, submission_id: str | None = None) -> bool:
    """When the agent page says who is acting, the task or submission must be theirs."""
    if not worker_id:
        return True                                  # the finance page and the CLI act as the operator
    with db() as conn:
        if task_id:
            row = conn.execute("SELECT 1 FROM tasks WHERE task_id = %s AND worker_id = %s", (task_id, worker_id))
        else:
            row = conn.execute("SELECT 1 FROM submissions WHERE submission_id = %s AND worker_id = %s",
                               (submission_id, worker_id))
        return row.fetchone() is not None


async def submit(request: Request):
    body = await request.json()
    task_id = str(body.get("task_id", ""))
    if task_id not in load_scenarios():
        return error(f"There is no demo submission for {task_id}.")
    if not owns(body.get("worker_id"), task_id=task_id):
        return error("This task is assigned to a different agent.", 403)
    try:
        submission_id, thread_id = create_submission(task_id)
    except SystemExit as exc:
        return error(str(exc))
    result = await invoke(request.app.state.graph, {"submission_id": submission_id, "thread_id": thread_id},
                          thread_id, submission_id)
    return j({"submission_id": submission_id, **summarize(result)})


async def approve(request: Request):
    body = await request.json()
    sid = str(body.get("submission_id", ""))
    with db() as conn:
        row = conn.execute("SELECT thread_id FROM submissions WHERE submission_id = %s", (sid,)).fetchone()
    if row is None:
        return error("No such submission.", 404)
    graph = request.app.state.graph
    shown = await waiting_payload(graph, row["thread_id"])
    if shown is None:
        return error("This submission is not waiting for a decision.", 409)
    answer = {"reviewer_id": body.get("reviewer_id"), "action": body.get("action"), "note": body.get("note", ""),
              "idempotency_key": shown["idempotency_key"]}          # bind the approval to what was shown
    result = await invoke(graph, Command(resume=answer), row["thread_id"], sid)
    summary = summarize(result)
    return j({"submission_id": sid, **summary, "refused": last_refusal(sid) if summary["paused"] else None})


async def dispute(request: Request):
    body = await request.json()
    sid, reason = str(body.get("submission_id", "")), str(body.get("reason", "")).strip()
    if not reason:
        return error("Say why the decision should be reviewed again.")
    if not owns(body.get("worker_id"), submission_id=sid):
        return error("Only the agent who made this submission can contest it.", 403)
    opened = open_dispute(sid, reason)
    if not opened["ok"]:
        return error(opened["message"], 409)
    result = await invoke(request.app.state.dispute_graph, {"dispute_id": opened["dispute_id"], "submission_id": sid,
                                                            "thread_id": opened["thread_id"]}, opened["thread_id"], sid)
    return j({"submission_id": sid, **summarize(result)})


async def resolve(request: Request):
    body = await request.json()
    sid = str(body.get("submission_id", ""))
    with db() as conn:
        row = conn.execute("SELECT thread_id FROM disputes WHERE submission_id = %s AND status = 'OPEN'",
                           (sid,)).fetchone()
    if row is None:
        return error("This submission has no open dispute.", 409)
    answer = {"reviewer_id": body.get("reviewer_id"), "action": body.get("action"), "note": body.get("note", "")}
    result = await invoke(request.app.state.dispute_graph, Command(resume=answer), row["thread_id"], sid)
    summary = summarize(result)
    return j({"submission_id": sid, **summary, "refused": last_refusal(sid) if summary["paused"] else None})


async def reset(request: Request):
    reset_data()
    for folder in EVIDENCE_DIR.glob("SUB-*"):
        shutil.rmtree(folder)
    ensure_sample_photos()
    return j({"ok": True})


app = Starlette(
    routes=[
        Route("/", page("index.html")),
        Route("/agent", page("agent.html")),
        Route("/review", page("review.html")),
        Route("/admin", page("admin.html")),
        Mount("/static", StaticFiles(directory=STATIC), name="static"),
        Route("/api/workers", workers),
        Route("/api/agent/{worker_id}", agent_view),
        Route("/api/provider", provider_ledger),
        Route("/api/overview", overview),
        Route("/api/submissions", submissions),
        Route("/api/submissions/{submission_id}", submission_detail),
        Route("/api/pending", pending),
        Route("/api/scenarios", scenarios),
        Route("/api/reviewers", reviewers),
        Route("/evidence/{path:path}", evidence),
        Route("/api/submit", submit, methods=["POST"]),
        Route("/api/approve", approve, methods=["POST"]),
        Route("/api/dispute", dispute, methods=["POST"]),
        Route("/api/resolve", resolve, methods=["POST"]),
        Route("/api/reset", reset, methods=["POST"]),
    ],
    lifespan=lifespan,
)
