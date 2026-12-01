"""Routers and the graph. `build_graph(checkpointer)` takes the checkpointer as an argument, so after a
restart a new process builds the same graph again and resumes any paused run from Postgres (as in the course).

    load_submission ──> screen_submission ─┐
                    ├─> load_requirements ─┼─> verify_evidence ─> policy_decision ─┬─> request_correction ─┐
                    └─> check_risk ────────┘                                       └─> create_payout       │
                                                                                         │   │             │
                          human_review <─> record_decision ──> execute_payout <──────────┘   │             │
                                ^              │                    │                        │             │
                                └──────────────┘                    └──> notify_worker <─────┴─────────────┘
    any node that fails ──> handoff
"""
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from proofpay.config import DATABASE_URL
from proofpay.graph import nodes
from proofpay.graph.state import ProofPayState


# --------------------------------------------------------------------------------------------------
# Routers: read the state, return the next node. No side effects.
# --------------------------------------------------------------------------------------------------
def route_after_load(state: ProofPayState):
    if state.get("handoff_reason"):
        return "handoff"
    return ["screen_submission", "load_requirements", "check_risk"]      # a list: all three run in parallel


def route_after_verify(state: ProofPayState):
    return "handoff" if state.get("handoff_reason") else "policy_decision"


def route_after_decision(state: ProofPayState):
    if state.get("handoff_reason"):
        return "handoff"
    return "request_correction" if state["decision"]["route"] == "CORRECT" else "create_payout"


def route_after_create(state: ProofPayState):
    if state.get("handoff_reason"):
        return "handoff"
    status = state["payout"]["status"]
    if status == "APPROVED":
        return "execute_payout"                       # AUTO: approved at creation
    if status == "PENDING_APPROVAL":
        return "human_review"
    if status in ("SENT", "UNKNOWN"):
        return "execute_payout"                       # replay after a restart: execute reconciles first
    return "notify_worker"                            # CONFIRMED / REJECTED already


def route_after_record(state: ProofPayState):
    if state.get("handoff_reason"):
        return "handoff"
    status = (state.get("payout") or {}).get("status")
    if state.get("review") is None and status == "PENDING_APPROVAL":
        return "human_review"                         # the answer was refused: ask again
    if status == "APPROVED":
        return "execute_payout"
    return "notify_worker"                            # REJECTED or changes requested


def route_after_execute(state: ProofPayState):
    return "handoff" if state.get("handoff_reason") else "notify_worker"


# --------------------------------------------------------------------------------------------------
# The graph
# --------------------------------------------------------------------------------------------------
def build_graph(checkpointer):
    builder = StateGraph(ProofPayState)
    for name, fn in [
        ("load_submission", nodes.load_submission),
        ("screen_submission", nodes.screen_submission),
        ("load_requirements", nodes.load_requirements),
        ("check_risk", nodes.check_risk),
        ("verify_evidence", nodes.verify_evidence),
        ("policy_decision", nodes.policy_decision),
        ("request_correction", nodes.request_correction),
        ("create_payout", nodes.create_payout_node),
        ("human_review", nodes.human_review),
        ("record_decision", nodes.record_decision),
        ("execute_payout", nodes.execute_payout_node),
        ("notify_worker", nodes.notify_worker),
        ("handoff", nodes.handoff),
    ]:
        builder.add_node(name, fn)

    builder.add_edge(START, "load_submission")
    builder.add_conditional_edges("load_submission", route_after_load,
                                  ["screen_submission", "load_requirements", "check_risk", "handoff"])
    # The join: verify_evidence waits for ALL three parallel nodes.
    builder.add_edge(["screen_submission", "load_requirements", "check_risk"], "verify_evidence")
    builder.add_conditional_edges("verify_evidence", route_after_verify, ["policy_decision", "handoff"])
    builder.add_conditional_edges("policy_decision", route_after_decision,
                                  ["request_correction", "create_payout", "handoff"])
    builder.add_edge("request_correction", "notify_worker")
    builder.add_conditional_edges("create_payout", route_after_create,
                                  ["execute_payout", "human_review", "notify_worker", "handoff"])
    builder.add_edge("human_review", "record_decision")       # whoever answers, we always check who they are
    builder.add_conditional_edges("record_decision", route_after_record,
                                  ["human_review", "execute_payout", "notify_worker", "handoff"])
    builder.add_conditional_edges("execute_payout", route_after_execute, ["notify_worker", "handoff"])
    builder.add_edge("notify_worker", END)
    builder.add_edge("handoff", END)
    return builder.compile(checkpointer=checkpointer)


@asynccontextmanager
async def open_graph(build=None):
    """A graph backed by the Postgres checkpointer. Use: `async with open_graph() as graph: ...`
    Pass `build=build_dispute_graph` for the dispute workflow."""
    pool = AsyncConnectionPool(DATABASE_URL, open=False, max_size=5,
                               kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    await pool.open()
    try:
        checkpointer = AsyncPostgresSaver(pool)
        await checkpointer.setup()                    # creates the checkpoint tables if they do not exist
        yield (build or build_graph)(checkpointer)
    finally:
        await pool.close()
