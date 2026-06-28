"""
Impact Analysis Agent (LangGraph Version)
==========================================
Generates detailed regulatory impact reports on-demand.

LangGraph Nodes with @traceable:
  1. receive_message          → extract A2A payload
  2. generate_analysis        → Deep RAG (n=10 chunks)
  3. update_database          → MCP DB write
  4. evaluate_analysis_quality → EVAL NODE: score analysis quality
  5. send_report              → Telegram delivery
"""

import logging
import os
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langsmith import traceable
from langgraph.graph import StateGraph
from typing_extensions import TypedDict

from core.a2a_protocol import A2ABus, AgentCard, AgentRole
from core.rag_engine import rag_query
from core.shared_state import StateStore
from db_mcp.db_client import DBClient
from notifications.telegram_notifier import TelegramManager

load_dotenv()
logger = logging.getLogger(__name__)


class ImpactAnalysisState(TypedDict):
    """State for Impact Analysis graph."""
    task_id: str
    team_id: str
    collection_name: str
    regulation_name: str
    team_config: dict
    analysis: str
    analysis_len: int
    eval_score: float
    error: Optional[str]


class ImpactAnalysisAgent:
    """LangGraph-based impact analysis agent with eval scoring."""

    AGENT_CARD = AgentCard(
        agent_id="impact_analysis_agent_01",
        role=AgentRole.IMPACT_ANALYSIS,
        description="Generates deep impact analysis reports (LangGraph + eval scoring).",
        capabilities=["deep_rag", "impact_analysis", "mcp_db_write", "telegram_reporting", "eval_scoring"],
        accepts_from=[AgentRole.TEAM_RELEVANCE],
    )

    def __init__(self, bus: A2ABus, state_store: StateStore, telegram: TelegramManager):
        self.bus = bus
        self.state_store = state_store
        self.telegram = telegram
        self.llm = ChatAnthropic(
            model=os.getenv("CLAUDE_MODEL", "claude-3-5-sonnet-20241022"),
            temperature=0,
        )
        self.graph = self._build_graph()

    def _build_graph(self) -> StateGraph:
        """Build LangGraph state machine."""
        graph = StateGraph(ImpactAnalysisState)

        graph.add_node("receive_message", self._node_receive_message)
        graph.add_node("generate_analysis", self._node_generate_analysis)
        graph.add_node("update_database", self._node_update_database)
        graph.add_node("evaluate_analysis_quality", self._node_evaluate_analysis_quality)
        graph.add_node("send_report", self._node_send_report)

        graph.add_edge("receive_message", "generate_analysis")
        graph.add_edge("generate_analysis", "update_database")
        graph.add_edge("update_database", "evaluate_analysis_quality")
        graph.add_edge("evaluate_analysis_quality", "send_report")

        graph.set_entry_point("receive_message")
        return graph.compile()

    @traceable(name="impact_analysis.node_receive_message")
    async def _node_receive_message(self, state: ImpactAnalysisState) -> Dict[str, Any]:
        """Node 1: Receive and extract A2A message."""
        message = await self.bus.receive(AgentRole.IMPACT_ANALYSIS)
        payload = message.payload

        logger.info(f"[ImpactAnalysisAgent] Received: {payload['team_id']}")

        return {
            "task_id": payload["task_id"],
            "team_id": payload["team_id"],
            "collection_name": payload["collection_name"],
            "regulation_name": payload["regulation_name"],
            "team_config": payload["team_config"],
        }

    @traceable(name="impact_analysis.node_generate_analysis")
    async def _node_generate_analysis(self, state: ImpactAnalysisState) -> Dict[str, Any]:
        """Node 2: Deep RAG analysis."""
        collection_name = state["collection_name"]
        regulation_name = state["regulation_name"]
        team_config = state["team_config"]

        try:
            background = team_config.get("background", "")
            responsibilities = ", ".join(team_config.get("responsibilities", []))
            jurisdictions = ", ".join(team_config.get("jurisdictions", []))
            team_name = team_config.get("team_name", "the team")

            system_prompt = (
                "You are a senior regulatory compliance expert producing impact reports.\n\n"
                f"Team: {team_name}\n"
                f"Background: {background}\n"
                f"Responsibilities: {responsibilities}\n"
                f"Jurisdictions: {jurisdictions}\n\n"
                "Produce a structured, actionable impact analysis."
            )

            question = (
                f"Provide comprehensive impact analysis for '{regulation_name}' affecting {team_name}.\n\n"
                "Format:\n"
                "**1. Regulation Overview**\n   What are the requirements?\n\n"
                "**2. Impact on Team**\n   Which areas are affected?\n\n"
                "**3. Required Actions**\n   Concrete steps to take.\n\n"
                "**4. Key Deadlines**\n   Compliance dates.\n\n"
                "**5. Risk of Non-Compliance**\n   Potential penalties."
            )

            analysis = rag_query(collection_name, question, self.llm, system_prompt, n_results=10)

            logger.info(f"[ImpactAnalysisAgent] Analysis generated ({len(analysis)} chars)")

            return {"analysis": analysis, "analysis_len": len(analysis)}

        except Exception as e:
            logger.error(f"[ImpactAnalysisAgent] Error generating analysis: {e}")
            return {"error": str(e), "analysis": "", "analysis_len": 0}

    @traceable(name="impact_analysis.node_update_database")
    async def _node_update_database(self, state: ImpactAnalysisState) -> Dict[str, Any]:
        """Node 3: Persist analysis in DB via MCP."""
        task_id = state["task_id"]
        team_id = state["team_id"]
        analysis = state.get("analysis", "")
        error = state.get("error")

        if error or not analysis:
            logger.warning("[ImpactAnalysisAgent] Skipping DB update (no analysis)")
            return {}

        try:
            async with DBClient() as db:
                await db.update_regulation_status(
                    task_id=task_id,
                    team_id=team_id,
                    status="analysis_complete",
                    impact_analysis=analysis,
                )

            logger.info(f"[ImpactAnalysisAgent] DB updated: {task_id} → {team_id}")
            return {}

        except Exception as e:
            logger.error(f"[ImpactAnalysisAgent] DB error: {e}")
            return {"error": str(e)}

    @traceable(name="impact_analysis.node_evaluate_analysis_quality")
    async def _node_evaluate_analysis_quality(self, state: ImpactAnalysisState) -> Dict[str, Any]:
        """Node 4: EVAL NODE - Score analysis quality."""
        analysis = state.get("analysis", "")
        analysis_len = state.get("analysis_len", 0)
        error = state.get("error")

        score = 0.0

        if error:
            score = 0.0
        else:
            # Length scoring (optimal: 1000-3000 chars for good coverage)
            if 1000 <= analysis_len <= 3000:
                score += 0.3
            elif 500 <= analysis_len < 1000 or 3000 < analysis_len <= 5000:
                score += 0.2
            elif analysis_len > 300:
                score += 0.1

            # Structure scoring (look for required sections)
            required_sections = [
                "overview",
                "impact",
                "action",
                "deadline",
                "risk",
                "compliance",
            ]
            found_sections = sum(1 for s in required_sections if s.lower() in analysis.lower())

            if found_sections >= 5:
                score += 0.35
            elif found_sections >= 3:
                score += 0.25
            elif found_sections >= 1:
                score += 0.15

            # Detail scoring (presence of specifics)
            detail_markers = ["specific", "concrete", "team", "process", "system", "deadline"]
            found_details = sum(1 for m in detail_markers if m.lower() in analysis.lower())

            if found_details >= 4:
                score += 0.35
            elif found_details >= 2:
                score += 0.2

        score = min(1.0, score)

        logger.info(
            f"[ImpactAnalysisAgent] EVAL ANALYSIS QUALITY SCORE: {score:.2f} "
            f"(length={analysis_len})"
        )

        return {"eval_score": score}

    @traceable(name="impact_analysis.node_send_report")
    async def _node_send_report(self, state: ImpactAnalysisState) -> Dict[str, Any]:
        """Node 5: Send report via Telegram."""
        team_config = state["team_config"]
        analysis = state.get("analysis", "")
        regulation_name = state["regulation_name"]
        error = state.get("error")

        if error or not analysis:
            logger.warning("[ImpactAnalysisAgent] Skipping Telegram (no analysis)")
            return {}

        chat_id = team_config.get("telegram_chat_id")
        if not chat_id:
            logger.warning("[ImpactAnalysisAgent] No chat_id found")
            return {}

        try:
            team_name = team_config.get("team_name", "Team")
            header = (
                f"📊 *Impact Analysis Report*\n\n"
                f"*Team:* {team_name}\n"
                f"*Regulation:* {regulation_name}\n"
                f"{'─' * 32}\n\n"
            )

            full_message = header + analysis

            # Send in telegram-safe chunks
            for chunk in self._split_for_telegram(full_message, 4000):
                await self.telegram.send_message(chat_id, chunk)

            logger.info(f"[ImpactAnalysisAgent] Report sent to {team_name}")
            return {}

        except Exception as e:
            logger.error(f"[ImpactAnalysisAgent] Telegram error: {e}")
            return {"error": str(e)}

    def _split_for_telegram(self, text: str, max_len: int = 4000):
        """Split long messages into Telegram-safe chunks."""
        return [text[i:i + max_len] for i in range(0, len(text), max_len)]

    async def run(self):
        """Main agent loop."""
        logger.info("[ImpactAnalysisAgent] Listening...")
        while True:
            try:
                initial_state: ImpactAnalysisState = {
                    "task_id": "",
                    "team_id": "",
                    "collection_name": "",
                    "regulation_name": "",
                    "team_config": {},
                    "analysis": "",
                    "analysis_len": 0,
                    "eval_score": 0.0,
                    "error": None,
                }
                await self.graph.ainvoke(initial_state)
            except Exception as e:
                logger.error(f"[ImpactAnalysisAgent] Error: {e}")
