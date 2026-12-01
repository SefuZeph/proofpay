"""Retrieve policy passages: trusted filter -> hybrid search -> rerank -> abstain if weak.

From the course's production RAG:
- the access filter is built from TRUSTED inputs (the organization from config, never from the submission),
  and always requires status ACTIVE and trust TRUSTED, so retired rules and the planted
  "SYSTEM OVERRIDE" row can never reach a prompt;
- a cross-encoder reranker (OpenRouter /rerank) orders the candidates; if it fails we keep the search order;
- if the best reranked score is below RAG_MIN_SCORE we abstain instead of answering from weak evidence;
- every answer can be checked against the citation ids that were actually retrieved.
"""
from functools import lru_cache

import requests
from langchain_qdrant import QdrantVectorStore, RetrievalMode
from qdrant_client import QdrantClient, models

from proofpay.config import (OPENROUTER_API_KEY, QDRANT_URL, RAG_ALIAS, RAG_MIN_SCORE, RERANK_MODEL, traced)
from proofpay.rag.index import dense_embeddings, sparse_embeddings


@lru_cache(maxsize=1)
def get_store() -> QdrantVectorStore:
    return QdrantVectorStore(client=QdrantClient(url=QDRANT_URL, timeout=30), collection_name=RAG_ALIAS,
                             embedding=dense_embeddings(), sparse_embedding=sparse_embeddings(),
                             retrieval_mode=RetrievalMode.HYBRID)


def access_filter(org_id: str, doc_id: str | None = None) -> models.Filter:
    must = [
        models.FieldCondition(key="metadata.org_id", match=models.MatchValue(value=org_id)),
        models.FieldCondition(key="metadata.status", match=models.MatchValue(value="ACTIVE")),
        models.FieldCondition(key="metadata.trust", match=models.MatchValue(value="TRUSTED")),
    ]
    if doc_id:
        must.append(models.FieldCondition(key="metadata.doc_id", match=models.MatchValue(value=doc_id)))
    return models.Filter(must=must)


def openrouter_rerank(query: str, texts: list[str]) -> list[tuple[int, float]]:
    """[(index into texts, relevance score)], best first. Raises on any provider problem."""
    response = requests.post(
        "https://openrouter.ai/api/v1/rerank",
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}"},
        json={"model": RERANK_MODEL, "query": query, "documents": texts},
        timeout=30,
    )
    response.raise_for_status()
    return [(r["index"], r["relevance_score"]) for r in response.json()["results"]]


@traced(as_type="retriever", name="retrieve_policy")
def retrieve(query: str, org_id: str, doc_id: str | None = None, k: int = 10, top_n: int = 4,
             store=None, reranker=openrouter_rerank, min_score: float = RAG_MIN_SCORE) -> dict:
    """Returns {"hits": [{citation_id, title, text, score}], "abstained", "best_score", "degraded"}."""
    candidates = (store or get_store()).similarity_search(query, k=k, filter=access_filter(org_id, doc_id))
    if not candidates:
        return {"hits": [], "abstained": True, "best_score": None, "degraded": False}

    degraded = False
    try:
        ranked = [(candidates[i], score) for i, score in reranker(query, [d.page_content for d in candidates])]
    except Exception:
        ranked, degraded = [(d, None) for d in candidates], True        # reranker down: keep search order

    best = ranked[0][1]
    if best is not None and best < min_score:
        return {"hits": [], "abstained": True, "best_score": best, "degraded": degraded}

    hits = []
    for doc, score in ranked[:top_n]:
        if hits and score is not None and score < min_score:
            continue                                                       # keep only strong passages
        m = doc.metadata
        hits.append({"citation_id": m["citation_id"], "title": m["title"], "text": doc.page_content,
                     "score": None if score is None else round(score, 3)})
    return {"hits": hits, "abstained": False, "best_score": best, "degraded": degraded}


def validate_citations(cited: list[str], hits: list[dict]) -> dict:
    """Which cited ids were really retrieved. Anything else is an unsupported citation."""
    allowed = {h["citation_id"] for h in hits}
    return {"allowed": sorted(allowed), "unsupported": sorted({c for c in cited if c and c not in allowed})}
