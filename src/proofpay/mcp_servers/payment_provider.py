"""Mock payment provider, as an MCP server (FastMCP, like the course's helper_server.py).

It stands in for an external sandbox payment API. It behaves like a careful real provider:
- it deduplicates by idempotency key, so the same instruction sent twice is paid once;
- it refuses a key that is reused with a different amount or beneficiary;
- it can answer "what happened to this key?" so the caller can reconcile after a timeout.

It only touches the `provider` schema. ProofPay's own tables are never visible to it.
Run on its own for a quick check: uv run python src/proofpay/mcp_servers/payment_provider.py
(it then waits for an MCP client on stdin; press Ctrl+C to stop).
"""
import re
import uuid

import psycopg
from mcp.server.fastmcp import FastMCP
from psycopg.rows import dict_row

from proofpay.config import DATABASE_URL, PROVIDER_LOSE_RESPONSE_FOR

mcp = FastMCP("mock-payment-provider", log_level="WARNING")     # no per-request INFO lines in the terminal

PHONE_RE = re.compile(r"^\+2547\d{8}$")            # Kenyan mobile format, fictional numbers only


def _connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=5)


def _public(row: dict) -> dict:
    """What the provider reports back: never more than the caller needs."""
    return {
        "found": True,
        "provider_ref": row["provider_ref"],
        "status": row["status"],
        "amount": float(row["amount"]),
        "currency": row["currency"],
        "received_count": row["received_count"],
    }


@mcp.tool()
def initiate_payout(idempotency_key: str, beneficiary_phone: str, amount: float, currency: str = "KES") -> dict:
    """Send money to a mobile number. Safe to retry: the same idempotency_key is only ever paid once."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    if not PHONE_RE.match(beneficiary_phone):
        raise ValueError("beneficiary_phone must look like +2547XXXXXXXX")

    with _connect() as conn:
        row = conn.execute(
            """INSERT INTO provider.payout_instructions
                   (provider_ref, idempotency_key, beneficiary_phone, amount, currency, status)
               VALUES (%s, %s, %s, %s, %s, 'COMPLETED')
               ON CONFLICT (idempotency_key) DO UPDATE
                   SET received_count = provider.payout_instructions.received_count + 1, updated_at = NOW()
               RETURNING *""",
            (f"PRV-{uuid.uuid4().hex[:10].upper()}", idempotency_key, beneficiary_phone, amount, currency),
        ).fetchone()

    if float(row["amount"]) != float(amount) or row["beneficiary_phone"] != beneficiary_phone:
        raise ValueError("IDEMPOTENCY_KEY_REUSED: this key was already used for a different payout")

    # The demo fault: the money moved, but the caller never hears back. Only the first time for each key.
    if beneficiary_phone in PROVIDER_LOSE_RESPONSE_FOR and row["received_count"] == 1:
        raise TimeoutError("504 Gateway Timeout: the payout was received but the response was lost")

    return _public(row)


@mcp.tool()
def get_payout_status(idempotency_key: str) -> dict:
    """Look up a payout by idempotency key. Returns {"found": false} if the provider never received it."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM provider.payout_instructions WHERE idempotency_key = %s", (idempotency_key,)
        ).fetchone()
    return _public(row) if row else {"found": False}


if __name__ == "__main__":
    mcp.run(transport="stdio")
