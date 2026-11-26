"""Smoke test for the ProofPay setup. Run: uv run python -m proofpay.check_setup

Checks each dependency on its own, so one failure does not hide the others.
"""
import os

import psycopg
import requests
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from qdrant_client import QdrantClient

load_dotenv()


def check(name, fn):
    try:
        detail = fn()
        print(f"  OK    {name}" + (f"  ({detail})" if detail else ""))
        return True
    except Exception as exc:
        print(f"  FAIL  {name}: {type(exc).__name__}: {str(exc)[:150]}")
        return False


def postgres():
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
        return conn.execute("SELECT version()").fetchone()[0].split(",")[0]


def qdrant():
    client = QdrantClient(url=os.environ["QDRANT_URL"], timeout=5)
    return f"{len(client.get_collections().collections)} collections"


def chat_model():
    llm = ChatOpenAI(model=os.environ["OPENROUTER_MODEL"], base_url="https://openrouter.ai/api/v1",
                     api_key=os.environ["OPENROUTER_API_KEY"], timeout=30, max_retries=1)
    return llm.invoke("Reply with the single word: ready").content.strip()[:40]


def embeddings():
    emb = OpenAIEmbeddings(model=os.environ["OPENROUTER_EMBEDDING_MODEL"], base_url="https://openrouter.ai/api/v1",
                           api_key=os.environ["OPENROUTER_API_KEY"], check_embedding_ctx_length=False)
    return f"{len(emb.embed_query('field agent survey'))} dimensions"


def jev():
    response = requests.post(
        "https://openrouter.ai/api/alpha/decisions",
        headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"},
        json={"model": os.environ["JEV_MODEL"], "state": {"text": "Shop photo and GPS submitted."},
              "questions": {"complete": {"type": "noul", "instructions": "Does the text describe a submission?",
                                         "criteria": {"true": "It does.", "false": "It does not."}}}},
        timeout=30,
    )
    response.raise_for_status()
    return f"complete={response.json()['answers']['complete']['noul']}"


def langfuse():
    from langfuse import get_client
    if not get_client().auth_check():
        raise RuntimeError("credentials rejected")


if __name__ == "__main__":
    print("ProofPay setup check")
    results = [check(n, f) for n, f in [
        ("Postgres", postgres), ("Qdrant", qdrant), ("OpenRouter chat", chat_model),
        ("OpenRouter embeddings", embeddings), ("Jev decisions", jev), ("Langfuse", langfuse),
    ]]
    print(f"\n{sum(results)}/{len(results)} checks passed")
