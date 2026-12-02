"""Settings and shared clients. Every other module imports from here, so .env is read in exactly one place.

Clients are created lazily (on first use) and cached, so importing this module never makes a network call.
"""
import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI

PROJECT_ROOT = Path(__file__).resolve().parents[2]          # .../proofpay (the folder with pyproject.toml)
PACKAGE_DIR = Path(__file__).resolve().parent               # .../proofpay/src/proofpay

# override=True: values in .env win over anything already exported in the shell (we were bitten by this once).
load_dotenv(PROJECT_ROOT / ".env", override=True)

# --- OpenRouter: chat, embeddings, rerank and Jev all use one key ------------------------------------
OPENROUTER_API_KEY = os.environ["OPENROUTER_API_KEY"]
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_MODEL = os.environ["OPENROUTER_MODEL"]
EMBEDDING_MODEL = os.environ["OPENROUTER_EMBEDDING_MODEL"]
RERANK_MODEL = os.environ["OPENROUTER_RERANK_MODEL"]
JEV_MODEL = os.environ["JEV_MODEL"]
JEV_URL = "https://openrouter.ai/api/alpha/decisions"

# --- Local infrastructure --------------------------------------------------------------------------
DATABASE_URL = os.environ["DATABASE_URL"]
QDRANT_URL = os.environ["QDRANT_URL"]

# --- Project constants -----------------------------------------------------------------------------
ORG_ID = "savanna"                          # the single demo organization (trusted: never taken from input)
EVIDENCE_DIR = PROJECT_ROOT / "evidence"    # uploaded files, one folder per submission
SQL_DIR = PACKAGE_DIR / "sql"
DATA_DIR = PACKAGE_DIR / "data"

# --- Mock payment provider -------------------------------------------------------------------------
PAYMENT_TIMEOUT_S = float(os.getenv("PAYMENT_TIMEOUT_S", "10"))
# Demo fault: for these beneficiary numbers the provider accepts the payout but the response is "lost"
# (once per idempotency key). Used for the "payment API timeout -> reconcile, no double payment" scenario.
PROVIDER_LOSE_RESPONSE_FOR = {p.strip() for p in os.getenv("PROVIDER_LOSE_RESPONSE_FOR", "").split(",") if p.strip()}


LANGFUSE_TRACING = os.getenv("LANGFUSE_TRACING", "true").lower() != "false"

# --- RAG (Qdrant hybrid search, as in the course's production RAG) -------------------------------
RAG_COLLECTION = "proofpay_policies_v1"      # versioned physical collection
RAG_ALIAS = "proofpay_policies_live"         # every query goes through the alias
RAG_MIN_SCORE = float(os.getenv("RAG_MIN_SCORE", "0.30"))   # rerank score below this: abstain (calibrate it)


def traced(**kwargs):
    """Langfuse's @observe when tracing is on, a no-op otherwise. Use: @traced(as_type="retriever", name=...)"""
    if LANGFUSE_TRACING:
        from langfuse import observe
        return observe(**kwargs)
    return lambda fn: fn


# Always cap the answer length. Without a cap, OpenRouter reserves credit for the model's maximum (131k tokens)
# on every call and refuses it when the balance is low (402). Reasoning models spend part of this budget
# thinking before they answer, so it is generous compared with our short structured answers (as in the course).
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "4000"))


@lru_cache(maxsize=None)
def get_llm(temperature: float = 0.0) -> ChatOpenAI:
    """The chat model, through OpenRouter. Cached per temperature, so every node shares one client."""
    return ChatOpenAI(
        model=OPENROUTER_MODEL,
        base_url=OPENROUTER_BASE_URL,
        api_key=OPENROUTER_API_KEY,
        temperature=temperature,
        max_tokens=LLM_MAX_TOKENS,
        timeout=60,
        max_retries=1,
    )


@lru_cache(maxsize=1)
def get_langfuse():
    """Langfuse client and LangChain callback handler. They read the LANGFUSE_* variables that load_dotenv set."""
    from langfuse import get_client
    from langfuse.langchain import CallbackHandler

    return get_client(), CallbackHandler()
