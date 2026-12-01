"""Talks to the mock payment provider over MCP (stdio), with MultiServerMCPClient as in the course.

The adapter returns tool results as text blocks and does NOT raise on tool errors: an error comes back as
text starting with "Error executing tool". `_call` turns that into a real exception, so a failed or lost
response can never be mistaken for a success.
"""
import json
import sys

from langchain_mcp_adapters.client import MultiServerMCPClient

from proofpay.config import PACKAGE_DIR

SERVER_FILE = PACKAGE_DIR / "mcp_servers" / "payment_provider.py"


class ProviderError(Exception):
    """The provider reported an error, or its answer could not be read. The outcome is unknown."""


def _parse(result) -> dict:
    """Tool output -> dict. Anything that is not clean JSON is treated as an error."""
    blocks = result if isinstance(result, list) else [result]
    text = "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in blocks).strip()
    if text.startswith("Error executing tool"):
        raise ProviderError(text)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"unreadable provider response: {text[:200]}") from exc


class PaymentProvider:
    """Two async calls, matching the provider's two tools. Load once with `await PaymentProvider.connect()`."""

    def __init__(self, tools: dict):
        self._tools = tools

    @classmethod
    async def connect(cls) -> "PaymentProvider":
        client = MultiServerMCPClient(
            {"payments": {"transport": "stdio", "command": sys.executable, "args": [str(SERVER_FILE)]}}
        )
        tools = {t.name: t for t in await client.get_tools()}
        missing = {"initiate_payout", "get_payout_status"} - set(tools)
        if missing:
            raise ProviderError(f"provider is missing tools: {missing}")
        return cls(tools)

    async def initiate_payout(self, idempotency_key: str, beneficiary_phone: str, amount: float,
                              currency: str = "KES") -> dict:
        return _parse(await self._tools["initiate_payout"].ainvoke({
            "idempotency_key": idempotency_key, "beneficiary_phone": beneficiary_phone,
            "amount": amount, "currency": currency,
        }))

    async def get_payout_status(self, idempotency_key: str) -> dict:
        return _parse(await self._tools["get_payout_status"].ainvoke({"idempotency_key": idempotency_key}))
