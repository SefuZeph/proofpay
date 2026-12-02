"""Build the policy knowledge base in Qdrant: CSV -> Documents -> chunks -> hybrid collection -> alias.

Same pattern as the course's production RAG: dense embeddings (OpenAI model via OpenRouter) plus BM25 sparse
vectors (FastEmbed), a versioned physical collection, and an alias that every query goes through. Rebuilding
writes a new collection and moves the alias, so queries never see a half-built index.

Every row is indexed, including retired, untrusted and other-organization documents: they are kept OUT of
answers by the filter at query time (rag/retrieve.py), not by hoping they were never loaded.

Run: uv run python -m proofpay.rag.index
"""
import csv

from langchain_core.documents import Document
from langchain_openai import OpenAIEmbeddings
from langchain_qdrant import FastEmbedSparse, QdrantVectorStore, RetrievalMode
from langchain_text_splitters import RecursiveCharacterTextSplitter
from qdrant_client import models

from proofpay.config import (DATA_DIR, EMBEDDING_MODEL, OPENROUTER_API_KEY, OPENROUTER_BASE_URL, QDRANT_URL,
                             RAG_ALIAS, RAG_COLLECTION)


def dense_embeddings() -> OpenAIEmbeddings:
    return OpenAIEmbeddings(model=EMBEDDING_MODEL, base_url=OPENROUTER_BASE_URL, api_key=OPENROUTER_API_KEY,
                            check_embedding_ctx_length=False)


def sparse_embeddings() -> FastEmbedSparse:
    return FastEmbedSparse(model_name="Qdrant/bm25")       # downloads a small model on first use


def load_documents() -> list[Document]:
    """One Document per policy section, with the metadata the filters and citations need."""
    with open(DATA_DIR / "policy_kb.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return [
        Document(
            page_content=f"{r['title']}\n{r['text']}",
            metadata={
                "citation_id": f"{r['doc_id']} {r['section']}",     # what answers cite, e.g. "AGR-FIELD-01 §4.2"
                "doc_id": r["doc_id"], "section": r["section"], "title": r["title"],
                "org_id": r["org_id"], "version": int(r["version"]), "status": r["status"], "trust": r["trust"],
            },
        )
        for r in rows
    ]


def build_index(location: str | None = None, dense=None, sparse=None) -> QdrantVectorStore:
    """Index everything into RAG_COLLECTION and point RAG_ALIAS at it. `location=":memory:"` is for tests."""
    docs = load_documents()
    chunks = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=100).split_documents(docs)
    for i, chunk in enumerate(chunks):
        m = chunk.metadata
        m["chunk_id"] = f"{m['citation_id']} v{m['version']} #{i}"

    where = {"location": location} if location else {"url": QDRANT_URL}
    store = QdrantVectorStore.from_documents(
        chunks, embedding=dense or dense_embeddings(), sparse_embedding=sparse or sparse_embeddings(),
        retrieval_mode=RetrievalMode.HYBRID, collection_name=RAG_COLLECTION, force_recreate=True, **where,
    )
    # Index the payload fields we filter on, so filtered search stays fast as the collection grows.
    for field in ("metadata.org_id", "metadata.status", "metadata.trust", "metadata.doc_id"):
        store.client.create_payload_index(RAG_COLLECTION, field_name=field,
                                          field_schema=models.PayloadSchemaType.KEYWORD)
    # Move the alias in one operation: delete the old pointer (if any) and create the new one together.
    existing = {a.alias_name for a in store.client.get_aliases().aliases}
    operations = [models.CreateAliasOperation(create_alias=models.CreateAlias(collection_name=RAG_COLLECTION,
                                                                              alias_name=RAG_ALIAS))]
    if RAG_ALIAS in existing:
        operations.insert(0, models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=RAG_ALIAS)))
    store.client.update_collection_aliases(change_aliases_operations=operations)
    return store


if __name__ == "__main__":
    store = build_index()
    print(f"Indexed {len(load_documents())} policy sections into {RAG_COLLECTION}; alias {RAG_ALIAS} -> it.")
    from proofpay.agents.requirements import warm_up      # extract each contract's criteria once, now
    from proofpay.config import ORG_ID
    for line in warm_up(ORG_ID):
        print("Requirements:", line)
