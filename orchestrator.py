"""
Orchestrator
============
Wires all agents together.

Responsibilities:
  1. Initialise the A2A bus and register all agents
  2. Instantiate the shared StateStore and TelegramManager
  3. Instantiate all pipeline agents (inject shared dependencies)
  4. Start the Telegram bot (single Application instance)
  5. Start all agent listener loops as concurrent asyncio tasks
  6. Start the folder watcher (watchdog thread) + file consumer task

Every agent receives:
  - bus          → A2ABus      (inter-agent messaging)
  - state_store  → StateStore  (shared mutable regulation state)
  - telegram     → TelegramManager (outbound notifications + callbacks)
"""

import asyncio
import logging
import os

from dotenv import load_dotenv

from agents.impact_analysis_agent import ImpactAnalysisAgent
from agents.jurisdiction_agent import JurisdictionAgent
from agents.onboarding_agent import OnboardingAgent
from agents.regx_relevance_agent import RegXRelevanceAgent
from agents.scanning_agent import ScanningAgent
from agents.team_relevance_agent import TeamRelevanceAgent
from core.a2a_protocol import A2ABus, AgentRole
from core.langsmith_tracer import setup_langsmith
from core.shared_state import StateStore
from notifications.telegram_notifier import TelegramManager

load_dotenv()
logger = logging.getLogger(__name__)


class Orchestrator:
    """
    Bootstraps and coordinates the entire multi-agent system.
    """

    def __init__(self):
        # ── LangSmith tracing (must be before any LangChain imports) ──
        setup_langsmith()

        # ── Shared infrastructure ─────────────────────────────────────
        self.bus         = A2ABus()
        self.state_store = StateStore()
        self.telegram    = TelegramManager(
            bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "")
        )

        # ── Onboarding agent (standalone, no bus needed) ──────────────
        self.onboarding = OnboardingAgent()
        self.telegram.set_onboarding_agent(self.onboarding)

        # ── Pipeline agents ───────────────────────────────────────────
        self.scanning    = ScanningAgent(self.bus, self.state_store)
        self.regx        = RegXRelevanceAgent(self.bus, self.state_store)
        self.jurisdiction = JurisdictionAgent(self.bus, self.state_store, self.telegram)
        self.team_rel    = TeamRelevanceAgent(self.bus, self.state_store, self.telegram)
        self.impact      = ImpactAnalysisAgent(self.bus, self.state_store, self.telegram)

        # ── Register all agents on the A2A bus ───────────────────────
        for agent in [self.scanning, self.regx, self.jurisdiction, self.team_rel, self.impact]:
            self.bus.register(agent.AGENT_CARD.role, agent.AGENT_CARD)

        logger.info(
            f"[Orchestrator] Registered agents: {self.bus.registered_agents}"
        )

    async def run(self):
        """
        Main async entry point.
        Starts all components and runs until interrupted.
        """
        logger.info("[Orchestrator] Starting system...")

        # ── Start Telegram bot ────────────────────────────────────────
        await self.telegram.start()

        # ── Start watchdog folder observer ────────────────────────────
        loop     = asyncio.get_event_loop()
        observer = self.scanning.start_watching()

        # ── Gather all concurrent async tasks ─────────────────────────
        tasks = [
            asyncio.create_task(self.scanning.consume_queue(),    name="scanning_consumer"),
            asyncio.create_task(self.regx.run(),                  name="regx_relevance"),
            asyncio.create_task(self.jurisdiction.run(),          name="jurisdiction"),
            asyncio.create_task(self.team_rel.run(),              name="team_relevance"),
            asyncio.create_task(self.impact.run(),                name="impact_analysis"),
        ]

        logger.info(
            "[Orchestrator] All agents running. "
            f"Drop regulation documents into: {os.path.abspath('data/inbox')}"
        )

        try:
            await asyncio.gather(*tasks)
        except (asyncio.CancelledError, KeyboardInterrupt):
            logger.info("[Orchestrator] Shutting down...")
        finally:
            for task in tasks:
                task.cancel()
            observer.stop()
            observer.join()
            await self.telegram.stop()
            logger.info("[Orchestrator] Shutdown complete.")
