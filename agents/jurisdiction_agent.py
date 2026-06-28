"""
Jurisdiction Agent (LangGraph Version)
======================================
Identifies applicable jurisdictions and matches against teams.

LangGraph Nodes with @traceable:
  1. receive_message         → extract A2A payload
  2. extract_jurisdictions   → RAG + LLM
  3. load_teams              → load team configs
  4. match_teams             → match teams and create DB records
  5. evaluate_matching_quality → EVAL NODE: score quality
  6. send_notification       → forward to Team Relevance
"""

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langsmith import traceable
from langgraph.graph import StateGraph
from typing_extensions import TypedDict

from core.a2a_protocol import A2ABus, A2AMessage, AgentCard, AgentRole
from core.rag_engine import rag_query
from core.shared_state import StateStore
from db_mcp.db_client import DBClient
from notifications.telegram_notifier import TelegramManager

load_dotenv()
logger = logging.getLogger(__name__)

TEAMS_CONFIG_DIR = "config/teams"


def _load_all_teams() -> List[dict]:
    """Load all team_*.yaml configs."""
    teams = []
    config_dir = Path(TEAMS_CONFIG_DIR)
    if not config_dir.exists():
        return teams
    for f in sorted(config_dir.glob("team_*.yaml")):
        with open(f) as fp:
            team = yaml.safe_load(fp)
            if team and isinstance(team, dict) and "team_id" in team:
                teams.append(team)
    return teams


class JurisdictionState(TypedDict):
    """State for Jurisdiction graph."""
    task_id: str
    collection_name: str
    regulation_name: str
    summary: str
    regulation_id: str
    source_file: str
    jurisdictions: List[str]
    teams: List[dict]
    affected_teams: List[str]
    matched_count: int
    quality_score: float
    error: Optional[str]


class JurisdictionAgent:
    """LangGraph-based jurisdiction agent with eval scoring."""

    AGENT_CARD = AgentCard(
        agent_id="jurisdiction_agent_01",
        role=AgentRole.JURISDICTION,
        description="Extracts jurisdictions, matches teams, creates DB records. LangGraph with eval.",
        capabilities=["jurisdiction_extraction", "team_matching", "mcp_db_write", "telegram_notification", "eval_scoring"],
        accepts_from=[AgentRole.REGX_RELEVANCE],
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
        graph = StateGraph(JurisdictionState)

        graph.add_node("receive_message", self._node_receive_message)
        graph.add_node("extract_jurisdictions", self._node_extract_jurisdictions)
        graph.add_node("load_teams", self._node_load_teams)
        graph.add_node("match_teams", self._node_match_teams)
        graph.add_node("evaluate_matching_quality", self._node_evaluate_matching_quality)
        graph.add_node("send_notification", self._node_send_notification)

        graph.add_edge("receive_message", "extract_jurisdictions")
        graph.add_edge("extract_jurisdictions", "load_teams")
        graph.add_edge("load_teams", "match_teams")
        graph.add_edge("match_teams", "evaluate_matching_quality")
        graph.add_edge("evaluate_matching_quality", "send_notification")

        graph.set_entry_point("receive_message")
        return graph.compile()

    @traceable(name="jurisdiction.node_receive_message")
    async def _node_receive_message(self, state: JurisdictionState) -> Dict[str, Any]:
        """Node 1: Receive and extract A2A message."""
        message = await self.bus.receive(AgentRole.JURISDICTION)
        logger.info(f"[JurisdictionAgent] Received: {message.payload['regulation_name']}")

        return {
            "task_id": message.task_id,
            "collection_name": message.payload["collection_name"],
            "regulation_name": message.payload["regulation_name"],
            "summary": message.payload.get("summary", ""),
            "regulation_id": message.payload.get("regulation_id", ""),
            "source_file": message.payload.get("source_file", ""),
        }

    @traceable(name="jurisdiction.node_extract_jurisdictions")
    async def _node_extract_jurisdictions(self, state: JurisdictionState) -> Dict[str, Any]:
        """Node 2: Extract jurisdictions via RAG."""
        collection_name = state["collection_name"]
        reg_name = state["regulation_name"]
        summary = state["summary"]

        try:
            system_prompt = (
                "You are a regulatory expert. Extract jurisdictions.\n"
                "Use codes: EU, UK, US, APAC, MAS, SEC, FCA, ESMA, FINRA, EBA, PRA, CFTC.\n"
                "Return ONLY codes as comma-separated list."
            )
            question = f"What jurisdictions does '{reg_name}' apply to?\nSummary: {summary[:500]}\n\nCodes only:"

            response = rag_query(collection_name, question, self.llm, system_prompt, n_results=4)

            known = {"EU", "UK", "US", "APAC", "MAS", "SEC", "FCA", "ESMA", "FINRA", "EBA", "PRA", "CFTC"}
            found = []
            for token in response.replace("\n", ",").split(","):
                code = token.strip().upper().rstrip(".")
                if code in known and code not in found:
                    found.append(code)

            jurisdictions = found if found else ["GLOBAL"]
            logger.info(f"[JurisdictionAgent] Jurisdictions: {jurisdictions}")

            return {"jurisdictions": jurisdictions}

        except Exception as e:
            logger.error(f"[JurisdictionAgent] Error extracting jurisdictions: {e}")
            return {"error": str(e), "jurisdictions": ["GLOBAL"]}

    @traceable(name="jurisdiction.node_load_teams")
    async def _node_load_teams(self, state: JurisdictionState) -> Dict[str, Any]:
        """Node 3: Load all team configs."""
        try:
            teams = _load_all_teams()
            logger.info(f"[JurisdictionAgent] Loaded {len(teams)} teams")
            return {"teams": teams}
        except Exception as e:
            logger.error(f"[JurisdictionAgent] Error loading teams: {e}")
            return {"error": str(e), "teams": []}

    @traceable(name="jurisdiction.node_match_teams")
    async def _node_match_teams(self, state: JurisdictionState) -> Dict[str, Any]:
        """Node 4: Match teams with jurisdictions + DB records."""
        jurisdictions = state.get("jurisdictions", [])
        teams = state.get("teams", [])
        task_id = state["task_id"]
        regulation_name = state["regulation_name"]
        regulation_id = state.get("regulation_id", "")
        source_file = state.get("source_file", "")

        affected_teams = []

        try:
            async with DBClient() as db:
                for team in teams:
                    team_jurs = {j.strip().upper() for j in team.get("jurisdictions", [])}
                    reg_jurs = {j.upper() for j in jurisdictions}
                    overlap = team_jurs & reg_jurs

                    if not overlap:
                        continue

                    team_id = team["team_id"]
                    affected_teams.append(team_id)

                    # Create DB record
                    await db.upsert_regulation_record(
                        task_id=task_id,
                        regulation_id=regulation_id,
                        regulation_name=regulation_name,
                        source_file=source_file,
                        team_id=team_id,
                        jurisdiction=", ".join(sorted(overlap)),
                        status="jurisdiction_matched",
                    )

                    # Send Telegram notification
                    chat_id = team.get("telegram_chat_id")
                    if chat_id:
                        msg = (
                            f"🔔 New Regulation Alert\n\n"
                            f"Team: {team.get('team_name', team_id)}\n"
                            f"Regulation: {regulation_name}\n"
                            f"Your Jurisdiction(s): {', '.join(sorted(overlap))}\n\n"
                            f"⚠️ Checking applicability..."
                        )
                        await self.telegram.send_message(chat_id, msg)

                    logger.info(f"[JurisdictionAgent] Team '{team_id}' matched: {overlap}")

            return {"affected_teams": affected_teams, "matched_count": len(affected_teams)}

        except Exception as e:
            logger.error(f"[JurisdictionAgent] Error matching teams: {e}")
            return {"error": str(e), "affected_teams": [], "matched_count": 0}

    @traceable(name="jurisdiction.node_evaluate_matching_quality")
    async def _node_evaluate_matching_quality(self, state: JurisdictionState) -> Dict[str, Any]:
        """Node 5: EVAL NODE - Score matching quality."""
        jurisdictions = state.get("jurisdictions", [])
        affected_teams = state.get("affected_teams", [])
        teams = state.get("teams", [])
        error = state.get("error")

        score = 0.0

        if error:
            score = 0.0
        else:
            # Jurisdiction extraction quality
            if len(jurisdictions) >= 1:
                score += 0.3
            if len(jurisdictions) >= 2:
                score += 0.15

            # Team matching quality
            if len(teams) > 0 and len(affected_teams) > 0:
                match_rate = len(affected_teams) / len(teams)
                if 0.1 < match_rate < 0.9:  # Realistic match rate
                    score += 0.35
                elif match_rate > 0.05:
                    score += 0.2
            elif len(teams) == 0:
                score += 0.1  # No teams available

            # Bonus for specific jurisdictions (not just GLOBAL)
            if jurisdictions and "GLOBAL" not in jurisdictions:
                score += 0.1

        score = min(1.0, score)

        logger.info(
            f"[JurisdictionAgent] EVAL QUALITY SCORE: {score:.2f} "
            f"(jurisdictions={len(jurisdictions)}, matched_teams={len(affected_teams)})"
        )

        return {"quality_score": score}

    @traceable(name="jurisdiction.node_send_notification")
    async def _node_send_notification(self, state: JurisdictionState) -> Dict[str, Any]:
        """Node 6: Forward to Team Relevance Agent."""
        task_id = state["task_id"]
        affected_teams = state.get("affected_teams", [])
        error = state.get("error")

        # Update shared state
        shared_state = self.state_store.get(task_id)
        if shared_state:
            shared_state.matched_jurisdictions = state.get("jurisdictions", [])
            shared_state.affected_teams = affected_teams

        if not affected_teams:
            logger.info("[JurisdictionAgent] No teams matched. Pipeline stops.")
            return {}

        # Forward to Team Relevance
        logger.info(f"[JurisdictionAgent] → Team Relevance ({len(affected_teams)} teams)")

        await self.bus.send(
            A2AMessage(
                task_id=task_id,
                from_agent=AgentRole.JURISDICTION,
                to_agent=AgentRole.TEAM_RELEVANCE,
                payload={
                    "regulation_name": state["regulation_name"],
                    "summary": state["summary"],
                    "collection_name": state["collection_name"],
                    "regulation_id": state.get("regulation_id", ""),
                    "jurisdictions": state.get("jurisdictions", []),
                    "affected_teams": affected_teams,
                    "quality_score": state.get("quality_score", 0.0),
                },
            )
        )

        return {}
    async def run(self):
        """Main agent loop."""
        logger.info("[JurisdictionAgent] Listening...")
        while True:
            try:
                initial_state: JurisdictionState = {
                    "task_id": "",
                    "collection_name": "",
                    "regulation_name": "",
                    "summary": "",
                    "regulation_id": "",
                    "source_file": "",
                    "jurisdictions": [],
                    "teams": [],
                    "affected_teams": [],
                    "matched_count": 0,
                    "quality_score": 0.0,
                    "error": None,
                }
                await self.graph.ainvoke(initial_state)
            except Exception as e:
                logger.error(f"[JurisdictionAgent] Error: {e}")
