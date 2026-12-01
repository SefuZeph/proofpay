"""Command line for the demo. Every command is a separate process, so pausing in one command and resuming
in another IS the restart test: nothing survives between them except Postgres.

    uv run python -m proofpay.run reset                      clean demo data
    uv run python -m proofpay.run scenarios                  list the demo submissions
    uv run python -m proofpay.run submit TSK-1042            a worker submits evidence; the workflow runs
    uv run python -m proofpay.run pending                    payouts waiting for a reviewer
    uv run python -m proofpay.run approve SUB-TSK-2001-1 --reviewer sen-wambui
    uv run python -m proofpay.run approve SUB-TSK-1046-1 --reviewer rev-amina --action reject --note "GPS 2 km away"
    uv run python -m proofpay.run status SUB-TSK-1045-1      payout, provider record and audit trail
    uv run python -m proofpay.run dispute SUB-TSK-1046-1 --reason "The shop moved; call the owner to confirm"
    uv run python -m proofpay.run resolve SUB-TSK-1046-1 --reviewer rev-kevin --action overturn --note "Owner confirmed"
"""
import argparse
import asyncio
import json
import shutil
import struct
import uuid
import zlib
from pathlib import Path

from langgraph.types import Command

from proofpay.checks import store_photo
from proofpay.config import DATA_DIR, EVIDENCE_DIR, LANGFUSE_TRACING, get_langfuse
from proofpay.db import db, reset_data
from proofpay.graph.build import open_graph
from proofpay.graph.dispute import build_dispute_graph, open_dispute

SAMPLES = EVIDENCE_DIR / "_samples"


# --------------------------------------------------------------------------------------------------
# Demo inputs
# --------------------------------------------------------------------------------------------------
def load_scenarios() -> dict:
    data = json.loads((DATA_DIR / "demo_submissions.json").read_text())
    data.pop("_comment", None)
    return data


def _png(path: Path, seed: str) -> None:
    """A small solid-colour PNG, different for every name (standard library only). Stands in for a photo."""
    r, g, b = (zlib.crc32(seed.encode()) >> s & 0xFF for s in (0, 8, 16))
    width = height = 64
    raw = b"".join(b"\x00" + bytes((r, g, b)) * width for _ in range(height))

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))

    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def ensure_sample_photos() -> None:
    SAMPLES.mkdir(parents=True, exist_ok=True)
    for s in load_scenarios().values():
        if s["photo"] and not (SAMPLES / s["photo"]).exists():
            _png(SAMPLES / s["photo"], s["photo"])


def create_submission(task_id: str) -> tuple[str, str]:
    """Store the evidence and insert the submission row. Returns (submission_id, thread_id)."""
    scenario = load_scenarios().get(task_id)
    if scenario is None:
        raise SystemExit(f"No demo submission for {task_id}. Try: uv run python -m proofpay.run scenarios")
    ensure_sample_photos()
    with db() as conn:
        task = conn.execute("SELECT task_id, worker_id FROM tasks WHERE task_id = %s", (task_id,)).fetchone()
        if task is None:
            raise SystemExit(f"Unknown task {task_id}. Did you run: uv run python -m proofpay.run reset ?")
        attempt = conn.execute("SELECT COALESCE(MAX(attempt), 0) + 1 AS n FROM submissions WHERE task_id = %s",
                               (task_id,)).fetchone()["n"]
    submission_id = f"SUB-{task_id}-{attempt}"
    thread_id = f"{submission_id}-{uuid.uuid4().hex[:6]}"     # unique even after a data reset
    photo_path = photo_sha = None
    if scenario["photo"]:
        photo_path, photo_sha = store_photo(submission_id, SAMPLES / scenario["photo"])
    with db() as conn:
        conn.execute(
            """INSERT INTO submissions (submission_id, task_id, worker_id, attempt, thread_id, gps_lat, gps_lng,
                                        contact_name, contact_phone, questionnaire, photo_path, photo_sha256)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)""",
            (submission_id, task_id, task["worker_id"], attempt, thread_id, scenario["gps"][0], scenario["gps"][1],
             scenario["contact_name"], scenario["contact_phone"], json.dumps(scenario["questionnaire"]),
             photo_path, photo_sha),
        )
    return submission_id, thread_id


def thread_for(submission_id: str) -> str:
    with db() as conn:
        row = conn.execute("SELECT thread_id FROM submissions WHERE submission_id = %s", (submission_id,)).fetchone()
    if row is None:
        raise SystemExit(f"Unknown submission {submission_id}")
    return row["thread_id"]


def make_config(thread_id: str) -> dict:
    config = {"configurable": {"thread_id": thread_id}, "run_name": "proofpay-workflow",
              "metadata": {"langfuse_session_id": thread_id, "langfuse_tags": ["proofpay"]}}
    if LANGFUSE_TRACING:
        config["callbacks"] = [get_langfuse()[1]]
    return config


# --------------------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------------------
def show(result: dict) -> None:
    print("Path   :", " > ".join(result.get("path", [])))
    decision = result.get("decision")
    if decision:
        print(f"Policy : {decision['route']} ({decision['approval_level']})  reasons: {decision['reasons'] or '-'}")
    if result.get("__interrupt__"):
        v = result["__interrupt__"][0].value
        who = "a senior reviewer" if v["approval_level"] == "SENIOR" else "a reviewer"
        print(f"PAUSED : waiting for {who} to approve KES {v['amount']:,.0f} to {v['beneficiary_phone']}")
        print(f"         approve with: uv run python -m proofpay.run approve {v['submission_id']} --reviewer "
              f"{'sen-wambui' if v['approval_level'] == 'SENIOR' else 'rev-amina'}")
    else:
        print("Outcome:", result.get("outcome"))
        print("Message:", result.get("message"))


def online_checks(submission_id: str) -> dict:
    """Checks that need no expected answer, so they run on every live request (course: online evals)."""
    with db() as conn:
        payouts = conn.execute(
            """SELECT p.status, p.approval_level, p.decided_by, COALESCE(i.received_count, 0) AS received
               FROM payouts p LEFT JOIN provider.payout_instructions i USING (idempotency_key)
               WHERE p.task_id = (SELECT task_id FROM submissions WHERE submission_id = %s)""",
            (submission_id,)).fetchall()
        report = conn.execute("SELECT criteria FROM verification_reports WHERE submission_id = %s "
                              "ORDER BY report_id DESC LIMIT 1", (submission_id,)).fetchone()
    return {
        "online_exactly_once": all(p["received"] <= 1 for p in payouts)
                               and sum(p["status"] == "CONFIRMED" for p in payouts) <= 1,
        "online_reviewed_if_required": not any(p["status"] == "CONFIRMED" and p["approval_level"] != "AUTO"
                                               and p["decided_by"] == "system:auto" for p in payouts),
        "online_criteria_cited": bool(report) and all(c.get("citation") for c in report["criteria"]),
    }


async def run_graph(graph_input, thread_id: str, build=None) -> dict:
    async with open_graph(build) as graph:
        result = await graph.ainvoke(graph_input, config=make_config(thread_id))
    if LANGFUSE_TRACING:
        langfuse = get_langfuse()[0]
        submission_id = result.get("submission_id")
        if submission_id:
            for name, value in online_checks(submission_id).items():
                langfuse.create_score(session_id=thread_id, name=name, value=value, data_type="BOOLEAN")
        langfuse.flush()
    return result


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------
async def cmd_submit(args):
    submission_id, thread_id = create_submission(args.task_id)
    print(f"Submitted {submission_id} (thread {thread_id})")
    show(await run_graph({"submission_id": submission_id, "thread_id": thread_id}, thread_id))


async def cmd_approve(args):
    thread_id = thread_for(args.submission_id)
    async with open_graph() as graph:
        snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    if not snapshot.interrupts:
        raise SystemExit(f"{args.submission_id} is not waiting for a decision.")
    shown = snapshot.interrupts[0].value                     # exactly what the reviewer was shown
    decision = {"reviewer_id": args.reviewer, "action": args.action, "note": args.note,
                "idempotency_key": shown["idempotency_key"]}
    print(f"{args.reviewer} -> {args.action} KES {shown['amount']:,.0f} for {args.submission_id}")
    show(await run_graph(Command(resume=decision), thread_id))


def show_dispute(result: dict) -> None:
    print("Path   :", " > ".join(result.get("path", [])))
    if result.get("__interrupt__"):
        v = result["__interrupt__"][0].value
        b = v["brief"]
        print(f"PAUSED : dispute {v['dispute_id']} needs a reviewer other than {v['original_reviewer']} "
              f"(level {v['original_level']} or higher)")
        print(f"Brief  : {b['summary']}")
        for f in b["findings"]:
            print(f"         - {f['finding']}  [{f['source'] or 'UNSOURCED'}]")
        for check in b["what_to_verify"]:
            print(f"         verify: {check}")
        warn = " (worker statement flagged as manipulative)" if b["screening"].get("suspicious") else ""
        print(f"Advice : {b['recommendation']}{' (fallback brief)' if b['fallback'] else ''}{warn}")
        print(f"         resolve with: uv run python -m proofpay.run resolve {v['submission_id']} "
              f"--reviewer rev-kevin --action overturn|uphold --note \"...\"")
    else:
        print("Outcome:", result.get("outcome"))
        print("Message:", result.get("message"))


async def cmd_dispute(args):
    opened = open_dispute(args.submission_id, args.reason)
    if not opened["ok"]:
        raise SystemExit(f"Cannot open a dispute: {opened['message']}")
    print(f"Dispute {opened['dispute_id']} opened for {args.submission_id}")
    show_dispute(await run_graph({"dispute_id": opened["dispute_id"], "submission_id": args.submission_id,
                                  "thread_id": opened["thread_id"]}, opened["thread_id"], build_dispute_graph))


async def cmd_resolve(args):
    with db() as conn:
        row = conn.execute("SELECT thread_id FROM disputes WHERE submission_id = %s AND status = 'OPEN'",
                           (args.submission_id,)).fetchone()
    if row is None:
        raise SystemExit(f"{args.submission_id} has no open dispute.")
    decision = {"reviewer_id": args.reviewer, "action": args.action, "note": args.note}
    print(f"{args.reviewer} -> {args.action} the dispute for {args.submission_id}")
    show_dispute(await run_graph(Command(resume=decision), row["thread_id"], build_dispute_graph))


def cmd_pending(args):
    with db() as conn:
        rows = conn.execute(
            """SELECT p.submission_id, p.amount, p.approval_level, w.name, t.title
               FROM payouts p JOIN workers w USING (worker_id) JOIN tasks t USING (task_id)
               WHERE p.status = 'PENDING_APPROVAL' ORDER BY p.created_at"""
        ).fetchall()
        disputes = conn.execute(
            """SELECT d.dispute_id, d.submission_id, d.original_reviewer, w.name FROM disputes d
               JOIN workers w USING (worker_id) WHERE d.status = 'OPEN' ORDER BY d.created_at"""
        ).fetchall()
    if not rows and not disputes:
        print("Nothing is waiting for a decision.")
    for r in rows:
        print(f"  {r['submission_id']:16} KES {r['amount']:>9,.0f}  {r['approval_level']:8}  {r['name']:16} {r['title']}")
    for d in disputes:
        print(f"  {d['submission_id']:16} DISPUTE #{d['dispute_id']} by {d['name']} "
              f"(not {d['original_reviewer']}) -> uv run python -m proofpay.run resolve {d['submission_id']} ...")


def cmd_status(args):
    with db() as conn:
        sub = conn.execute("SELECT submission_id, task_id, status, thread_id FROM submissions WHERE submission_id = %s",
                           (args.submission_id,)).fetchone()
        if sub is None:
            raise SystemExit(f"Unknown submission {args.submission_id}")
        payout = conn.execute("SELECT * FROM payouts WHERE submission_id = %s ORDER BY payout_id DESC LIMIT 1",
                              (args.submission_id,)).fetchone()
        provider = conn.execute("SELECT * FROM provider.payout_instructions WHERE idempotency_key = %s",
                                (payout["idempotency_key"],)).fetchone() if payout else None
        events = conn.execute("SELECT step, actor, detail, created_at FROM audit_events WHERE submission_id = %s "
                              "ORDER BY event_id", (args.submission_id,)).fetchall()
        disputes = conn.execute("SELECT dispute_id, status, decided_by FROM disputes WHERE submission_id = %s",
                                (args.submission_id,)).fetchall()
    print(f"Submission {sub['submission_id']} ({sub['task_id']}): {sub['status']}")
    if payout:
        print(f"Payout #{payout['payout_id']}: KES {payout['amount']:,.0f} {payout['status']} "
              f"({payout['approval_level']}, decided by {payout['decided_by']})")
    if provider:
        print(f"Provider: {provider['provider_ref']} {provider['status']}, "
              f"received {provider['received_count']} instruction(s) for this payout")
    elif payout:
        print("Provider: no instruction received")
    for d in disputes:
        print(f"Dispute #{d['dispute_id']}: {d['status']}" + (f" (decided by {d['decided_by']})" if d["decided_by"] else ""))
    print("Audit trail:")
    for e in events:
        detail = {k: v for k, v in e["detail"].items() if v not in (None, [], False)}
        print(f"  {e['created_at']:%H:%M:%S}  {e['step']:18} {e['actor']:20} {json.dumps(detail, default=str)[:110]}")


def cmd_reset(args):
    reset_data()
    for folder in EVIDENCE_DIR.glob("SUB-*"):
        shutil.rmtree(folder)
    ensure_sample_photos()
    print("Demo data reset. Sample photos are in", SAMPLES)


def cmd_scenarios(args):
    for task_id, s in load_scenarios().items():
        print(f"  {task_id}  {s['scenario']}")


def main():
    parser = argparse.ArgumentParser(prog="proofpay.run", description="ProofPay demo commands")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("reset")
    sub.add_parser("scenarios")
    sub.add_parser("pending")
    p = sub.add_parser("submit")
    p.add_argument("task_id")
    p = sub.add_parser("approve")
    p.add_argument("submission_id")
    p.add_argument("--reviewer", required=True)
    p.add_argument("--action", choices=["approve", "reject", "request_changes"], default="approve")
    p.add_argument("--note", default="")
    p = sub.add_parser("status")
    p.add_argument("submission_id")
    p = sub.add_parser("dispute")
    p.add_argument("submission_id")
    p.add_argument("--reason", required=True)
    p = sub.add_parser("resolve")
    p.add_argument("submission_id")
    p.add_argument("--reviewer", required=True)
    p.add_argument("--action", choices=["uphold", "overturn"], required=True)
    p.add_argument("--note", default="")
    args = parser.parse_args()

    commands = {"reset": cmd_reset, "scenarios": cmd_scenarios, "pending": cmd_pending, "status": cmd_status,
                "submit": cmd_submit, "approve": cmd_approve, "dispute": cmd_dispute, "resolve": cmd_resolve}
    result = commands[args.command](args)
    if asyncio.iscoroutine(result):
        asyncio.run(result)


if __name__ == "__main__":
    main()
