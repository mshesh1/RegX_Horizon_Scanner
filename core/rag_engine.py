"""
RAG Engine
==========
Provides ChromaDB-backed agentic RAG for all pipeline agents.

Each regulation document is stored in its own named collection.
Team knowledge bases are stored in persistent per-team collections.

Design:
  store_chunks()   — index document chunks into a ChromaDB collection
  query_chunks()   — pure retrieval (returns raw chunks)
  rag_query()      — full RAG: retrieve → augment prompt → generate answer
"""

import logging
import os
from typing import List, Optional

import chromadb
from chromadb.utils import embedding_functions
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────
# Singleton ChromaDB client (persistent, local)
# ─────────────────────────────────────────────────────────────────

_chroma_client: Optional[chromadb.PersistentClient] = None


def _get_client() -> chromadb.PersistentClient:
    global _chroma_client
    if _chroma_client is None:
        db_path = os.getenv("CHROMA_DB_PATH", "db/chroma")
        os.makedirs(db_path, exist_ok=True)
        _chroma_client = chromadb.PersistentClient(path=db_path)
        logger.info(f"[RAGEngine] ChromaDB initialised at: {db_path}")
    return _chroma_client


def _get_embedding_fn():
    """
    Use Sentence-Transformers for local, free embeddings.
    Downloads 'all-MiniLM-L6-v2' on first run (~90 MB).
    """
    return embedding_functions.SentenceTransformerEmbeddingFunction(
        model_name="all-MiniLM-L6-v2"
    )


# ─────────────────────────────────────────────────────────────────
# Store chunks
# ─────────────────────────────────────────────────────────────────

def store_chunks(collection_name: str, chunks: List[str], doc_id: str):
    """
    Upsert document chunks into a named ChromaDB collection.
    Safe to call multiple times — existing IDs are overwritten.
    """
    if not chunks:
        logger.warning(f"[RAGEngine] No chunks to store for {collection_name}")
        return

    client     = _get_client()
    collection = client.get_or_create_collection(
        name=collection_name,
        embedding_function=_get_embedding_fn(),
    )

    ids       = [f"{doc_id}_chunk_{i}" for i in range(len(chunks))]
    documents = chunks

    collection.upsert(documents=documents, ids=ids)
    logger.info(f"[RAGEngine] Stored {len(chunks)} chunks → collection '{collection_name}'")


# ─────────────────────────────────────────────────────────────────
# Query / retrieval
# ─────────────────────────────────────────────────────────────────

def query_chunks(collection_name: str, query: str, n_results: int = 6) -> List[str]:
    """
    Retrieve the top-N most relevant chunks for a query.
    Returns an empty list if the collection doesn't exist.
    """
    client = _get_client()
    try:
        collection = client.get_collection(
            name=collection_name,
            embedding_function=_get_embedding_fn(),
        )
        results = collection.query(query_texts=[query], n_results=n_results)
        return results["documents"][0] if results["documents"] else []
    except Exception as exc:
        logger.warning(f"[RAGEngine] Query failed for '{collection_name}': {exc}")
        return []


# ─────────────────────────────────────────────────────────────────
# Full agentic RAG: retrieve → generate
# ─────────────────────────────────────────────────────────────────

def rag_query(
    collection_name: str,
    question: str,
    llm: ChatAnthropic,
    system_prompt: str,
    n_results: int = 6,
) -> str:
    """
    Full RAG pipeline:
      1. Retrieve top-N chunks from ChromaDB
      2. Build [system, human] messages with context injected
      3. Call Claude and return the response text

    If no chunks are found, Claude still attempts an answer
    based on its own knowledge with a clear caveat.
    """
    chunks  = query_chunks(collection_name, question, n_results=n_results)
    context = "\n\n---\n\n".join(chunks) if chunks else "No document context available."

    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(
            content=(
                f"## Regulation Document Context\n\n{context}\n\n"
                f"## Question\n\n{question}"
            )
        ),
    ]

    response = llm.invoke(messages)
    return response.content
