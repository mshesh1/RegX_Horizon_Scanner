"""
Team Relevance Agent (LangGraph Version)
========================================
Checks if regulation applies to each affected team's responsibilities.

LangGraph Nodes with @traceable:
  1. receive_message       → extract A2A payload
  2. process_teams         → loop through teams, RAG check, DB updates, Telegrams
  3. register_callbacks    → register analysis callbacks
  4. evaluate_team_decisions → EVAL NODE: score quality of team relevance decisions
  5. finalize             → cleanup
"""

import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml
from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langsmith import traceable
from langgraph.graph import StateGraph
from typing_extensions import TypedDict

from core.a2a_protocol import A2ABus, A2AMessage, AgentCard, AgentRole
from core.rag_engine import rag_query
from core.shared_state import StateStore, TeamRelevanceResult
from db_mcp.db_client import DBClient
from notifications.telegram_notifier import TelegramManager

load_dotenv()
logger = logging.getLogger(__name__)

TEAMS_CONFIG_DIR = "config/teams"


class TeamRelevanceState(TypedDict):
    """State for Team Relevance graph."""
    task_id: str
    collection_name: str
    regulation_name: str
    affected_teams: List[str]
    team_results: Dict[str, Dict[str, Any]]  # team_id -> {is_relevant, summary}
    callbacks_registered: int
    eval_score: float
    error: Optional[str]


class TeamRelevanceAgent:
    """LangGraph-based team relevance agent with eval scoring."""

    AGENT_CARD = AgentCard(
        agent_id="team_relevance_agent_01",
        role=AgentRole.TEAM_RELEVANCE,
        description="Checks team-specific relevance with team RAG + eval scoring. LangGraph.",
        capabilities=["team_rag", "relevance_analysis", "mcp_db_write", "telegram_notification", "callback_registration", "eval_scoring"],
        accepts_from=[AgentRole.JURISDICTION],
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
        graph = StateGraph(TeamRelevanceState)

        graph.add_node("receive_message", self._node_receive_message)
        graph.add_node("process_teams", self._node_process_teams)
        graph.add_node("register_callbacks", self._node_register_callbacks)
        graph.add_node("evaluate_team_decisions", self._node_evaluate_team_decisions)
        graph.add_node("finalize", self._node_finalize)

        graph.add_edge("receive_message", "process_teams")
        graph.add_edge("process_teams", "register_callbacks")
        graph.add_edge("register_callbacks", "evaluate_team_decisions")
        graph.add_edge("evaluate_team_decisions", "finalize")

        graph.set_entry_point("receive_message")
        return graph.compile()

    @traceable(name="team_relevance.node_receive_message")
    async def _node_receive_message(self, state: TeamRelevanceState) -> Dict[str, Any]:
        """Node 1: Receive and extract A2A message."""
        message = await self.bus.receive(AgentRole.TEAM_RELEVANCE)
        payload = message.payload

        logger.info(f"[TeamRelevanceAgent] Received: {len(payload.get('affected_teams', []))} teams")

        return {
            "task_id": message.task_id,
            "collection_name": payload["collection_name"],
            "regulation_name": payload["regulation_name"],
            "affected_teams": payload.get("affected_teams", []),
        }

    @traceable(name="team_relevance.node_process_teams")
    async def _node_process_teams(self, state: TeamRelevanceState) -> Dict[str, Any]:
        """Node 2: Process all affected teams."""
        task_id = state["task_id"]
        collection_name = state["collection_name"]
        regulation_name = state["regulation_name"]
        affected_teams = state["affected_teams"]

        team_results = {}

        try:
            async with DBClient() as db:
                for team_id in affected_teams:
                    team_config = self._load_team_config(team_id)
                    if not team_config:
                        logger.warning(f"[TeamRelevanceAgent] Config not found: {team_id}")
                        continue

                    # RAG check
                    is_relevant, summary = await self._check_team_relevance(
                        collection_name, team_config, regulation_name
                    )

                    # Update DB
                    await db.update_regulation_status(
                        task_id=task_id,
                        team_id=team_id,
                        status="relevant" if is_relevant else "not_relevant",
                        relevance_summary=summary,
                    )

                    # Send Telegram
                    chat_id = team_config.get("telegram_chat_id")
                    if chat_id:
                        icon = "✅" if is_relevant else "❌"
                        status_text = "APPLIES" if is_relevant else "DOES NOT APPLY"
                        msg = (
                            f"📋 Relevance Analysis Complete\n\n"
                            f"Team: {team_config.get('team_name', team_id)}\n"
                            f"Regulation: {regulation_name}\n"
                            f"Status: {icon} {status_text}"
                        )
                        if is_relevant:
                            msg += "\n\n💬 Reply 'give analysis' for full impact analysis."

                        await self.telegram.send_message(chat_id, msg)

                    team_results[team_id] = {
                        "is_relevant": is_relevant,
                        "summary": summary,
                        "chat_id": chat_id,
                        "config": team_config,
                    }

                    logger.info(f"[TeamRelevanceAgent] {team_id}: {is_relevant}")

            # Update shared state
            shared_state = self.state_store.get(task_id)
            if shared_state:
                for team_id, result in team_results.items():
                    shared_state.team_relevance[team_id] = TeamRelevanceResult(
                        team_id=team_id,
                        is_relevant=result["is_relevant"],
                        relevance_summary=result["summary"],
                        notification_sent=True,
                    )

            return {"team_results": team_results}

        except Exception as e:
            logger.error(f"[TeamRelevanceAgent] Error processing teams: {e}")
            return {"error": str(e), "team_results": {}}

    @traceable(name="team_relevance.node_register_callbacks")
    async def _node_register_callbacks(self, state: TeamRelevanceState) -> Dict[str, Any]:
        """Node 3: Register analysis callbacks for relevant teams."""
        task_id = state["task_id"]
        collection_name = state.get("collection_name", "")
        regulation_name = state.get("regulation_name", "")
        team_results = state.get("team_results", {})

        callbacks_registered = 0

        for team_id, result in team_results.items():
            if result.get("is_relevant") and result.get("chat_id"):
                callback = self._build_analysis_trigger(
                    task_id,
                    team_id,
                    collection_name,
                    regulation_name,
                    result["config"],
                )
                self.telegram.register_analysis_callback(
                    task_id,
                    team_id,
                    result["chat_id"],
                    callback,
                )
                callbacks_registered += 1

        logger.info(f"[TeamRelevanceAgent] Registered {callbacks_registered} callbacks")

        return {"callbacks_registered": callbacks_registered}

    @traceable(name="team_relevance.node_evaluate_team_decisions")
    async def _node_evaluate_team_decisions(self, state: TeamRelevanceState) -> Dict[str, Any]:
        """Node 4: EVAL NODE - Score quality of team decision making."""
        team_results = state.get("team_results", {})
        error = state.get("error")

        score = 0.0

        if error:
            score = 0.0
        else:
            if len(team_results) > 0:
                # Process coverage
                score += 0.2

                # Decision quality (balance of relevant/not relevant)
                relevant_count = sum(1 for r in team_results.values() if r.get("is_relevant"))
                not_relevant_count = len(team_results) - relevant_count

                if 0 < relevant_count < len(team_results):
                    score += 0.3  # Good balance
                elif relevant_count > 0 or not_relevant_count > 0:
                    score += 0.15  # At least some decisions made

                # Summary quality
                avg_summary_len = sum(len(r.get("summary", "")) for r in team_results.values()) / max(1, len(team_results))
                if avg_summary_len > 200:
                    score += 0.3
                elif avg_summary_len > 100:
                    score += 0.15

                # Callback registration
                if state.get("callbacks_registered", 0) > 0:
                    if state["callbacks_registered"] == relevant_count:
                        score += 0.25
                    elif state["callbacks_registered"] > 0:
                        score += 0.15

        score = min(1.0, score)

        logger.info(
            f"[TeamRelevanceAgent] EVAL DECISION QUALITY SCORE: {score:.2f} "
            f"(teams={len(team_results)}, callbacks={state.get('callbacks_registered', 0)})"
        )

        return {"eval_score": score}

    @traceable(name="team_relevance.node_finalize")
    async def _node_finalize(self, state: TeamRelevanceState) -> Dict[str, Any]:
        """Node 5: Finalize (no A2A forwarding from here; Impact is callback-driven)."""
        score = state.get("eval_score", 0.0)
        logger.info(f"[TeamRelevanceAgent] Complete (eval_score={score:.2f})")
        return {}

    @traceable(name="team_relevance.check_team_relevance")
    async def _check_team_relevance(
        self, collection_name: str, team_config: dict, reg_name: str
    ):
        """RAG query: does this regulation apply to the team?"""
        background = team_config.get("background", "")
        responsibilities = ", ".join(team_config.get("responsibilities", []))

        system_prompt = (
            "You are a compliance analyst.\n\n"
            f"Team Background: {background}\n"
            f"Team Responsibilities: {responsibilities}\n\n"
            "Determine if this regulation applies to the team."
        )

        question = (
            f"Does '{reg_name}' apply to this team?\n\n"
            "Format:\nAPPLIES: yes or no\nSUMMARY: <2-3 sentences>"
        )

        response = rag_query(collection_name, question, self.llm, system_prompt)
        is_relevant = "applies: yes" in response.lower()

        return is_relevant, response

    def _build_analysis_trigger(
        self,
        task_id: str,
        team_id: str,
        collection_name: str,
        regulation_name: str,
        team_config: dict,
    ) -> Callable:
        """Factory for analysis trigger callback."""
        async def _trigger(triggered_task_id: str, triggered_team_id: str):
            await self.bus.send(
                A2AMessage(
                    task_id=task_id,
                    from_agent=AgentRole.TEAM_RELEVANCE,
                    to_agent=AgentRole.IMPACT_ANALYSIS,
                    payload={
                        "task_id": task_id,
                        "team_id": team_id,
                        "collection_name": collection_name,
                        "regulation_name": regulation_name,
                        "team_config": team_config,
                    },
                )
            )
            logger.info(f"[TeamRelevanceAgent] Analysis triggered: {team_id}")

        return _trigger

    def _load_team_config(self, team_id: str) -> dict:
        """Load team YAML config."""
        path = Path(TEAMS_CONFIG_DIR) / f"{team_id}.yaml"
        if not path.exists():
            return {}
        with open(path) as f:
            return yaml.safe_load(f) or {}

    async def run(self):
        """Main agent loop."""
        logger.info("[TeamRelevanceAgent] Listening...")
        while True:
            try:
                initial_state: TeamRelevanceState = {
                    "task_id": "",
                    "collection_name": "",
                    "regulation_name": "",
                    "affected_teams": [],
                    "team_results": {},
                    "callbacks_registered": 0,
                    "eval_score": 0.0,
                    "error": None,
                }
                await self.graph.ainvoke(initial_state)
            except Exception as e:
                logger.error(f"[TeamRelevanceAgent] Error: {e}")
