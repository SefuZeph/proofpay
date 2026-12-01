"""Communication agent: code decides WHAT to tell the worker, a model only decides HOW to say it
(the course's `respond` node). The model never sees the worker's own text, so nothing they typed can steer it,
and a reply that adds or changes any number (amount, phone, task) is thrown away in favour of the draft.
"""
import re

from proofpay.config import get_llm, traced

NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")

PROMPT = """You write short SMS-style messages from Savanna Field Research to one of its field agents.
The message is addressed to the agent ("you"). Payments always go to the AGENT's own mobile money number;
the shop is only the place the agent surveyed and never receives money.
You receive a DRAFT that is already correct. Rewrite it so it is warm, clear and polite, in at most 2 sentences.
Keep every fact and number exactly as in the draft, written the same way, and keep who did what to whom:
do not add, change or remove any amount, phone number, shop name, item or decision.
Do not promise anything the draft does not say. Reply with the rewritten message only."""


def numbers_in(text: str) -> set[float]:
    return {float(n.replace(",", "")) for n in NUMBER_RE.findall(text)}


@traced(name="communication_agent")
def word_message(draft: str, llm=None) -> dict:
    """Returns {"text", "reworded"}. Falls back to the draft on any problem."""
    try:
        reply = (llm or get_llm(0.3)).invoke([("system", PROMPT), ("human", draft)]).content.strip()
    except Exception:
        return {"text": draft, "reworded": False, "reason": "MODEL_UNAVAILABLE"}
    if not reply:
        return {"text": draft, "reworded": False, "reason": "EMPTY_REPLY"}
    if numbers_in(reply) - numbers_in(draft):
        return {"text": draft, "reworded": False, "reason": "CHANGED_NUMBERS"}
    return {"text": reply, "reworded": True}
