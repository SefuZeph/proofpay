"""Database helpers, following the course's database.py: short timeouts, retries for temporary errors,
ok()/fail() result dicts, and a reset that reloads the schema and the demo data.

Run `uv run python -m proofpay.db reset` for a clean demo state.
"""
import json
import sys
import time

import psycopg
from psycopg.rows import dict_row

from proofpay.config import DATABASE_URL, SQL_DIR

# A switch we can flip in tests to simulate a database outage (same idea as the course).
SIMULATE_DB_FAILURE = False


def ok(**data) -> dict:
    return {"ok": True, **data}


def fail(code: str, message: str, **data) -> dict:
    return {"ok": False, "code": code, "message": message, **data}


def db() -> psycopg.Connection:
    """A new connection that returns rows as dicts. Use it in a `with` block: it commits on success."""
    if SIMULATE_DB_FAILURE:
        raise psycopg.OperationalError("simulated outage")
    return psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
        connect_timeout=5,
        options="-c statement_timeout=5000",     # no query may hang a workflow step for long
    )


def run_with_retry(function, *args, attempts: int = 3, pause: float = 0.5, **kwargs):
    """Retry only connection problems and timeouts (often temporary). Data errors are raised at once."""
    for attempt in range(1, attempts + 1):
        try:
            return function(*args, **kwargs)
        except psycopg.OperationalError as error:
            print(f"   [log] attempt {attempt}/{attempts} failed: {type(error).__name__}")
            if attempt == attempts:
                raise
            time.sleep(pause * attempt)          # wait a little longer each time


def record_event(thread_id: str, step: str, detail: dict | None = None,
                 submission_id: str | None = None, actor: str = "system") -> None:
    """Append one row to the audit trail. Nodes call this as they run, so a paused run is audited too."""
    with db() as conn:
        conn.execute(
            "INSERT INTO audit_events (thread_id, submission_id, step, actor, detail) VALUES (%s, %s, %s, %s, %s)",
            (thread_id, submission_id, step, actor, json.dumps(detail or {}, default=str)),
        )


def reset_data() -> None:
    """Create the tables if needed and reload the demo data. Run this for a clean start."""
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute((SQL_DIR / "schema.sql").read_text())
        conn.execute((SQL_DIR / "seed.sql").read_text())


def summary() -> None:
    """Print what is in the database: a quick check after a reset."""
    with db() as conn:
        tasks = conn.execute(
            "SELECT task_id, worker_id, amount, shop_name FROM tasks WHERE status = 'ASSIGNED' ORDER BY task_id"
        ).fetchall()
        budget = conn.execute("SELECT budget_id, total, reserved, spent FROM budgets").fetchone()
        events = conn.execute("SELECT COUNT(*) AS n FROM audit_events").fetchone()["n"]
    print(f"{len(tasks)} assigned tasks:")
    for t in tasks:
        print(f"   {t['task_id']}  {t['worker_id']}  KES {t['amount']:>9,.2f}  {t['shop_name']}")
    print(f"Budget {budget['budget_id']}: total {budget['total']:,.2f} | reserved {budget['reserved']:,.2f} "
          f"| spent {budget['spent']:,.2f}")
    print(f"Audit events: {events}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "summary"
    if command == "reset":
        reset_data()
        print("Database reset.\n")
    summary()
