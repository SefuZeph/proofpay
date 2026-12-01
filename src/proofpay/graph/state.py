"""The shared state of one submission's workflow. Each node returns only the fields it changes.

`path` and `errors` use the operator.add reducer (as in the course), so parallel nodes can both append.
Everything here is JSON-friendly, because the Postgres checkpointer saves it after every step.
"""
import operator
from typing import Annotated, TypedDict


class ProofPayState(TypedDict, total=False):
    # Trusted inputs: set by the application, never by the worker or a model
    submission_id: str
    thread_id: str

    # Loaded from the database
    submission: dict
    task: dict
    worker: dict

    # What the checks and agents found
    screening: dict          # {"suspicious": bool, "probability": float}  (Jev, from Step 9)
    requirements: dict       # {"criteria": [{"id", "text", "citation"}], "sources": [...]}
    verification: dict       # {"criteria": [{"id", "passed", "evidence", "citation"}], "confidence": float}
    risk: dict               # duplicate photo, GPS distance, beneficiary change, frequency, ...

    # What the deterministic code decided and did
    decision: dict           # policy.Decision as a dict: route, approval_level, reasons
    payout: dict | None
    review: dict | None      # the reviewer's latest answer (from the interrupt)
    review_attempts: int
    payment: dict | None     # the payment service's result
    outcome: str             # PAID | REJECTED | CORRECTION_REQUESTED | PAYMENT_UNRESOLVED | HANDED_OFF
    message: str             # what the worker is told

    handoff_reason: str | None
    path: Annotated[list, operator.add]
    errors: Annotated[list, operator.add]
