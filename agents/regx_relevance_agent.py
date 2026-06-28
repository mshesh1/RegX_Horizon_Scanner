"""
RegX Relevance Agent (LangGraph Version)
========================================
Determines whether regulation is relevant to RegX.

LangGraph Nodes with @traceable:
  1. receive_message     → extract A2A payload
  2. retrieve_context    → load RegX profile
  3. check_relevance     → RAG + LLM decision
  4. evaluate_confidence → EVAL NODE: confidence score
  5. route_decision      → route message or stop
"""

import logging
import os
from typing import Any, Dict, Optional

import yaml
from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langsmith import traceable
from langgraph.graph import StateGraph
from typing_extensions import TypedDict

from core.a2a_protocol import A2ABus, A2AMessage, AgentCard, AgentRole
from core.rag_engine import rag_query
from core.shared_state import StateStore

load_dotenv()
logger = logging.getLogger(__name__)

REGX_PROFILE_PATH = "config/regx_profile.yaml"


def _load_regx_profile() -> str:
    """Load RegX company profile."""
    with open(REGX_PROFILE_PATH, "r") as f:
        return f.read()


class RegXRelevanceState(TypedDict):
    """State for RegX Relevance graph."""
    task_id: str
    collection_name: str
    regulation_name: str
    summary: str
    is_relevant: bool
    reasoning: str
    confidence_score: float
    error: Optional[str]


class RegXRelevanceAgent:
    """LangGraph-based relevance gatekeeper with eval scoring."""

    AGENT_CARD = AgentCard(
        agent_id="regx_relevance_agent_01",
        role=AgentRole.REGX_RELEVANCE,
        description="Determines relevance to RegX using agentic RAG + eval scoring. LangGraph.",
        capabilities=["agentic_rag", "relevance_scoring", "confidence_eval"],
        accepts_from=[AgentRole.SCANNING],
    )

    def __init__(self, bus: A2ABus, state_store: StateStore):
        self.bus = bus
        self.state_store = state_store
        self.llm = ChatAnthropic(
            model=os.getenv("CLAUDE_MODEL", "claude-3-5-sonnet-20241022"),
            temperature=0,
        )
        self.graph = self._build_graph()

    def _build_graph(self) -> StateGraph:
        """Build LangGraph state machine."""
        graph = StateGraph(RegXRelevanceState)

        graph.add_node("receive_message", self._node_receive_message)
        graph.add_node("retrieve_context", self._node_retrieve_context)
        graph.add_node("check_relevance", self._node_check_relevance)
        graph.add_node("evaluate_confidence", self._node_evaluate_confidence)
        graph.add_node("route_decision", self._node_route_decision)

        graph.add_edge("receive_message", "retrieve_context")
        graph.add_edge("retrieve_context", "check_relevance")
        graph.add_edge("check_relevance", "evaluate_confidence")
        graph.add_edge("evaluate_confidence", "route_decision")

        graph.set_entry_point("receive_message")
        return graph.compile()

    @traceable(name="regx_relevance.node_receive_message")
    async def _node_receive_message(self, state: RegXRelevanceState) -> Dict[str, Any]:
        """Node 1: Receive and extract A2A message data."""
        message = await self.bus.receive(AgentRole.REGX_RELEVANCE)
        task_id = message.task_id
        payload = message.payload

        logger.info(f"[RegXRelevanceAgent] Received: {payload['regulation_name']}")

        return {
            "task_id": task_id,
            "collection_name": payload["collection_name"],
            "regulation_name": payload["regulation_name"],
            "summary": payload.get("summary", ""),
        }

    @traceable(name="regx_relevance.node_retrieve_context")
    async def _node_retrieve_context(self, state: RegXRelevanceState) -> Dict[str, Any]:
        """Node 2: Load RegX profile."""
        try:
            profile = _load_regx_profile()
            logger.info("[RegXRelevanceAgent] RegX profile loaded")
            return {"profile": profile}
        except Exception as e:
            logger.error(f"[RegXRelevanceAgent] Error loading profile: {e}")
            return {"error": str(e)}

    @traceable(name="regx_relevance.node_check_relevance")
    async def _node_check_relevance(self, state: RegXRelevanceState) -> Dict[str, Any]:
        """Node 3: RAG + LLM to determine relevance."""
        collection_name = state["collection_name"]
        regulation_name = state["regulation_name"]
        summary = state["summary"]

        if state.get("error"):
            return {"is_relevant": False, "reasoning": "Error loading profile"}

        try:
            profile = state.get("profile", "")

            system_prompt = (
                "You are a compliance officer at RegX — a global financial services company.\n\n"
                f"## RegX Profile\n{profile}\n\n"
                "Determine if this regulation is relevant to RegX."
            )

            question = (
                f"Regulation: '{regulation_name}'\n"
                f"Summary: {summary[:1000]}\n\n"
                "Is this relevant to RegX?\n\n"
                "Format:\nRELEVANT: yes or no\nREASONING: <explanation>"
            )

            response = rag_query(collection_name, question, self.llm, system_prompt)
            is_relevant = "relevant: yes" in response.lower()

            logger.info(f"[RegXRelevanceAgent] Decision: {'YES' if is_relevant else 'NO'}")

            return {
                "is_relevant": is_relevant,
                "reasoning": response,
            }

        except Exception as e:
            logger.error(f"[RegXRelevanceAgent] Error in check_relevance: {e}")
            return {"error": str(e), "is_relevant": False, "reasoning": f"Error: {e}"}

    @traceable(name="regx_relevance.node_evaluate_confidence")
    async def _node_evaluate_confidence(self, state: RegXRelevanceState) -> Dict[str, Any]:
        """Node 4: EVAL NODE - Score confidence in the relevance decision."""
        reasoning = state.get("reasoning", "")
        is_relevant = state.get("is_relevant", False)
        error = state.get("error")

        score = 0.0

        # Error present
        if error:
            score = 0.0
        else:
            # Reasoning quality (length)
            if len(reasoning) > 300:
                score += 0.4
            elif len(reasoning) > 150:
                score += 0.25
            elif len(reasoning) > 50:
                score += 0.15

            # Keyword presence for confidence
            high_conf_keywords = ["clearly", "definitely", "strong", "explicit", "direct"]
            low_conf_keywords = ["might", "possibly", "unclear", "ambiguous", "indirect"]

            reasoning_lower = reasoning.lower()

            if any(kw in reasoning_lower for kw in high_conf_keywords):
                score += 0.35
            elif any(kw in reasoning_lower for kw in low_conf_keywords):
                score += 0.1
            else:
                score += 0.2

            # Consistency check (if is_relevant, reasoning should mention relevance)
            if is_relevant and any(w in reasoning_lower for w in ["relevant", "applies", "comply"]):
                score += 0.25
            elif not is_relevant and any(w in reasoning_lower for w in ["not", "irrelevant", "doesn't apply"]):
                score += 0.25
            else:
                score += 0.1

        score = min(1.0, score)

        logger.info(
            f"[RegXRelevanceAgent] EVAL CONFIDENCE SCORE: {score:.2f} (decision={is_relevant})"
        )

        return {"confidence_score": score}

    @traceable(name="regx_relevance.node_route_decision")
    async def _node_route_decision(self, state: RegXRelevanceState) -> Dict[str, Any]:
        """Node 5: Route message or stop pipeline."""
        task_id = state["task_id"]
        is_relevant = state.get("is_relevant", False)
        reasoning = state.get("reasoning", "")
        confidence = state.get("confidence_score", 0.0)

        # Update shared state
        shared_state = self.state_store.get(task_id)
        if shared_state:
            shared_state.is_regx_relevant = is_relevant
            shared_state.regx_relevance_reason = reasoning

        if not is_relevant:
            logger.info(
                f"[RegXRelevanceAgent] NOT relevant → pipeline stopped (confidence={confidence:.2f})"
            )
            return {}

        # Forward to Jurisdiction Agent
        logger.info(
            f"[RegXRelevanceAgent] RELEVANT → forwarding to Jurisdiction (confidence={confidence:.2f})"
        )

        await self.bus.send(
            A2AMessage(
                task_id=task_id,
                from_agent=AgentRole.REGX_RELEVANCE,
                to_agent=AgentRole.JURISDICTION,
                payload={
                    "regulation_name": state["regulation_name"],
                    "summary": state["summary"],
                    "collection_name": state["collection_name"],
                    "regx_relevance_reasoning": reasoning,
                    "regx_confidence_score": confidence,
                },
            )
        )

        return {}

    async def run(self):
        """Main agent loop."""
        logger.info("[RegXRelevanceAgent] Listening...")
        while True:
            try:
                initial_state: RegXRelevanceState = {
                    "task_id": "",
                    "collection_name": "",
                    "regulation_name": "",
                    "summary": "",
                    "is_relevant": False,
                    "reasoning": "",
                    "confidence_score": 0.0,
                    "error": None,
                }
                await self.graph.ainvoke(initial_state)
            except Exception as e:
                logger.error(f"[RegXRelevanceAgent] Error: {e}")
