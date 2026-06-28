"""
Scanning Agent (LangGraph Version)
==================================
Watches data/inbox/ for new regulations, chunks with Docling,
indexes into ChromaDB, and sends A2A message to RegX Relevance Agent.

LangGraph Nodes with @traceable:
  1. receive_file       → detect and validate file
  2. process_document   → chunk & index
  3. extract_metadata   → LLM summary
  4. evaluate_quality   → EVAL NODE: score chunking/extraction quality
  5. send_message       → forward to next agent
"""

import asyncio
import hashlib
import logging
import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage
from langsmith import traceable
from langgraph.graph import StateGraph
from typing_extensions import TypedDict
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from core.a2a_protocol import A2ABus, A2AMessage, AgentCard, AgentRole
from core.document_processor import (
    SUPPORTED_EXTENSIONS,
    chunk_document,
    get_file_hash,
    prepare_file,
)
from core.rag_engine import store_chunks
from core.shared_state import RegulationState, StateStore

load_dotenv()
logger = logging.getLogger(__name__)

INBOX_DIR = os.getenv("INBOX_DIR", "data/inbox")
PROCESSED_DIR = os.getenv("PROCESSED_DIR", "data/processed")
SCRATCH_DIR = "data/scratch"


class ScanningAgentState(TypedDict):
    """State object for ScanningAgent graph."""
    task_id: str
    filepath: str
    filename: str
    file_hash: str
    chunks: list
    collection_name: str
    regulation_id: str
    regulation_name: str
    summary: str
    chunk_count: int
    quality_score: float
    error: Optional[str]


class _InboxEventHandler(FileSystemEventHandler):
    """Watchdog handler for inbox directory."""

    def __init__(self, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop):
        self._queue = queue
        self._loop = loop

    def on_created(self, event):
        if not event.is_directory:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, event.src_path)
            logger.info(f"[ScanningAgent] New file detected: {Path(event.src_path).name}")


class ScanningAgent:
    """
    LangGraph-based scanning agent with eval node for quality scoring.
    """

    AGENT_CARD = AgentCard(
        agent_id="scanning_agent_01",
        role=AgentRole.SCANNING,
        description="Monitors inbox, chunks documents, indexes ChromaDB. LangGraph with eval scoring.",
        capabilities=["file_monitoring", "document_chunking", "indexing", "quality_eval"],
        accepts_from=[],
    )

    def __init__(self, bus: A2ABus, state_store: StateStore):
        self.bus = bus
        self.state_store = state_store
        self.llm = ChatAnthropic(
            model=os.getenv("CLAUDE_MODEL", "claude-3-5-sonnet-20241022"),
            temperature=0,
        )
        self._file_queue = asyncio.Queue()
        self._processed_hashes = set()
        self.graph = self._build_graph()

        for d in [INBOX_DIR, PROCESSED_DIR, SCRATCH_DIR]:
            os.makedirs(d, exist_ok=True)

    def _build_graph(self) -> StateGraph:
        """Build LangGraph state machine."""
        graph = StateGraph(ScanningAgentState)

        graph.add_node("receive_file", self._node_receive_file)
        graph.add_node("process_document", self._node_process_document)
        graph.add_node("extract_metadata", self._node_extract_metadata)
        graph.add_node("evaluate_quality", self._node_evaluate_quality)
        graph.add_node("send_message", self._node_send_message)

        graph.add_edge("receive_file", "process_document")
        graph.add_edge("process_document", "extract_metadata")
        graph.add_edge("extract_metadata", "evaluate_quality")
        graph.add_edge("evaluate_quality", "send_message")

        graph.set_entry_point("receive_file")
        return graph.compile()

    @traceable(name="scanning.node_receive_file")
    async def _node_receive_file(self, state: ScanningAgentState) -> Dict[str, Any]:
        """Node 1: Receive and validate file."""
        filepath = state["filepath"]
        path = Path(filepath)

        if not path.exists():
            logger.error(f"[ScanningAgent] File not found: {filepath}")
            return {"error": f"File not found: {filepath}"}

        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            logger.info(f"[ScanningAgent] Unsupported type: {path.name}")
            return {"error": f"Unsupported file type: {path.suffix}"}

        file_hash = get_file_hash(filepath)
        if file_hash in self._processed_hashes:
            logger.info(f"[ScanningAgent] Duplicate skipped: {path.name}")
            return {"error": f"Duplicate: {filepath}"}

        self._processed_hashes.add(file_hash)

        return {
            "filename": path.name,
            "file_hash": file_hash,
        }

    @traceable(name="scanning.node_process_document")
    async def _node_process_document(self, state: ScanningAgentState) -> Dict[str, Any]:
        """Node 2: Prepare file and chunk with Docling."""
        filepath = state["filepath"]
        task_id = state["task_id"]

        try:
            prepared_file = prepare_file(filepath, SCRATCH_DIR)
            chunks, _ = chunk_document(prepared_file)

            collection_name = f"regulation_{task_id[:8]}"
            store_chunks(collection_name, chunks, task_id)

            logger.info(f"[ScanningAgent] Stored {len(chunks)} chunks")

            return {
                "chunks": chunks,
                "collection_name": collection_name,
                "chunk_count": len(chunks),
            }

        except Exception as e:
            logger.error(f"[ScanningAgent] Error processing: {e}")
            return {"error": str(e)}

    @traceable(name="scanning.node_extract_metadata")
    async def _node_extract_metadata(self, state: ScanningAgentState) -> Dict[str, Any]:
        """Node 3: Extract regulation name and summary via LLM."""
        chunks = state.get("chunks", [])
        filename = state["filename"]

        if not chunks:
            return {"error": "No chunks extracted"}

        try:
            combined_text = "\n".join(chunks[:5])
            summary = await self._extract_summary(combined_text, filename)

            regulation_id = hashlib.sha256(
                f"{filename}{chunks[0]}".encode()
            ).hexdigest()[:16]

            return {
                "regulation_id": regulation_id,
                "regulation_name": filename.replace(".pdf", "").replace("_", " "),
                "summary": summary,
            }

        except Exception as e:
            logger.error(f"[ScanningAgent] Error extracting metadata: {e}")
            return {"error": str(e)}

    @traceable(name="scanning.node_evaluate_quality")
    async def _node_evaluate_quality(self, state: ScanningAgentState) -> Dict[str, Any]:
        """Node 4: EVAL NODE - Score the output quality (0-1)."""
        chunk_count = state.get("chunk_count", 0)
        summary_len = len(state.get("summary", ""))
        error = state.get("error")

        score = 0.0

        # Optimal: 20-100 chunks
        if 20 <= chunk_count <= 100:
            score += 0.5
        elif 10 <= chunk_count < 20 or 100 < chunk_count <= 200:
            score += 0.3
        elif chunk_count > 5:
            score += 0.1

        # Summary quality
        if summary_len > 200:
            score += 0.35
        elif summary_len > 100:
            score += 0.25
        elif summary_len > 50:
            score += 0.15

        # No errors
        if not error:
            score += 0.15

        score = min(1.0, score)

        logger.info(
            f"[ScanningAgent] EVAL SCORE: {score:.2f} "
            f"(chunks={chunk_count}, summary_len={summary_len}, error={bool(error)})"
        )

        return {"quality_score": score}

    @traceable(name="scanning.node_send_message")
    async def _node_send_message(self, state: ScanningAgentState) -> Dict[str, Any]:
        """Node 5: Create RegulationState and send A2A message."""
        task_id = state["task_id"]
        error = state.get("error")

        if error:
            logger.warning(f"[ScanningAgent] Skipping due to error: {error}")
            return {}

        # Create and store RegulationState
        regulation_state = RegulationState(
            task_id=task_id,
            regulation_id=state["regulation_id"],
            regulation_name=state["regulation_name"],
            source_file=state["filepath"],
            collection_name=state["collection_name"],
            raw_summary=state["summary"],
            chunks=state["chunks"][:20],
        )
        self.state_store.set(regulation_state)

        # Move to processed
        path = Path(state["filepath"])
        dest = Path(PROCESSED_DIR) / path.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(state["filepath"], dest)

        # Send A2A message
        await self.bus.send(
            A2AMessage(
                task_id=task_id,
                from_agent=AgentRole.SCANNING,
                to_agent=AgentRole.REGX_RELEVANCE,
                payload={
                    "regulation_id": state["regulation_id"],
                    "regulation_name": state["regulation_name"],
                    "source_file": state["filepath"],
                    "collection_name": state["collection_name"],
                    "summary": state["summary"],
                    "chunk_count": state["chunk_count"],
                    "quality_score": state["quality_score"],
                },
            )
        )

        logger.info(
            f"[ScanningAgent] → RegX Relevance (score={state['quality_score']:.2f})"
        )

        return {}

    @traceable(name="scanning.extract_summary")
    async def _extract_summary(self, text: str, filename: str) -> str:
        """Extract regulation metadata via LLM."""
        response = self.llm.invoke([
            SystemMessage(content="You are a regulatory document analyst."),
            HumanMessage(content=(
                f"Extract: title, issuing body, effective date, key topics (2-3 sentences):\n\n{text[:2000]}"
            )),
        ])
        return response.content

    def start_watching(self) -> Observer:
        """Start watchdog observer."""
        loop = asyncio.get_event_loop()
        handler = _InboxEventHandler(self._file_queue, loop)
        observer = Observer()
        observer.schedule(handler, INBOX_DIR, recursive=False)
        observer.start()
        logger.info(f"[ScanningAgent] Watching: {INBOX_DIR}")
        return observer

    async def consume_queue(self):
        """Main loop: consume files and execute graph."""
        logger.info("[ScanningAgent] Consuming file queue...")
        while True:
            filepath = await self._file_queue.get()
            task_id = str(uuid.uuid4())

            initial_state: ScanningAgentState = {
                "task_id": task_id,
                "filepath": filepath,
                "filename": "",
                "file_hash": "",
                "chunks": [],
                "collection_name": "",
                "regulation_id": "",
                "regulation_name": "",
                "summary": "",
                "chunk_count": 0,
                "quality_score": 0.0,
                "error": None,
            }

            try:
                await self.graph.ainvoke(initial_state)
            except Exception as e:
                logger.error(f"[ScanningAgent] Error: {e}")
            finally:
                self._file_queue.task_done()
