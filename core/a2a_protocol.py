"""
A2A Protocol — Agent-to-Agent Communication
============================================
Defines the message schema (Agent Cards, A2AMessage) and the in-process
async message bus used by all agents to communicate.

Design follows the A2A spec concept:
  - Each agent has an AgentCard describing its capabilities
  - Messages are typed, task-scoped, and versioned
  - The A2ABus routes messages to the correct agent queue
"""

import asyncio
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ─────────────────────────────────────────────────────────────────
# Agent Roles — used as routing keys on the bus
# ─────────────────────────────────────────────────────────────────

class AgentRole(str, Enum):
    SCANNING         = "scanning_agent"
    REGX_RELEVANCE   = "regx_relevance_agent"
    JURISDICTION     = "jurisdiction_agent"
    TEAM_RELEVANCE   = "team_relevance_agent"
    IMPACT_ANALYSIS  = "impact_analysis_agent"
    ONBOARDING       = "onboarding_agent"


# ─────────────────────────────────────────────────────────────────
# Message Status
# ─────────────────────────────────────────────────────────────────

class MessageStatus(str, Enum):
    PENDING    = "pending"
    PROCESSING = "processing"
    COMPLETED  = "completed"
    FAILED     = "failed"


# ─────────────────────────────────────────────────────────────────
# Agent Card — describes an agent's identity and capabilities
# ─────────────────────────────────────────────────────────────────

class AgentCard(BaseModel):
    """
    A2A Agent Card: publicly describes what an agent can do.
    Registered on the bus so other agents can discover capabilities.
    """
    agent_id:     str
    role:         AgentRole
    description:  str
    capabilities: List[str]
    accepts_from: List[AgentRole]


# ─────────────────────────────────────────────────────────────────
# A2A Message — the unit of communication between agents
# ─────────────────────────────────────────────────────────────────

class A2AMessage(BaseModel):
    """
    Standard A2A message.
    task_id groups all messages that belong to one regulation document.
    """
    message_id:  str = Field(default_factory=lambda: str(uuid.uuid4()))
    task_id:     str                              # Ties all agent hops together
    timestamp:   str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    from_agent:  AgentRole
    to_agent:    AgentRole
    status:      MessageStatus = MessageStatus.PENDING
    payload:     Dict[str, Any]                    # Arbitrary structured data
    error:       Optional[str] = None


# ─────────────────────────────────────────────────────────────────
# A2A Bus — async in-process message router
# ─────────────────────────────────────────────────────────────────

class A2ABus:
    """
    In-process async message bus.
    Each registered agent gets a dedicated asyncio.Queue.
    Senders call bus.send(); receivers call bus.receive().

    This is intentionally simple — the same message schema can be
    lifted to HTTP/gRPC later with no changes to agent code.
    """

    def __init__(self):
        self._queues:       Dict[str, asyncio.Queue] = {}
        self._agent_cards:  Dict[str, AgentCard]     = {}

    def register(self, role: AgentRole, card: AgentCard):
        """Register an agent and allocate its inbox queue."""
        self._queues[role.value]      = asyncio.Queue()
        self._agent_cards[role.value] = card

    async def send(self, message: A2AMessage):
        """Put a message onto the target agent's queue."""
        target = message.to_agent.value
        if target not in self._queues:
            raise ValueError(
                f"[A2ABus] Agent '{target}' is not registered. "
                f"Registered: {list(self._queues.keys())}"
            )
        await self._queues[target].put(message)

    async def receive(self, role: AgentRole) -> A2AMessage:
        """Block until the next message arrives for this agent."""
        return await self._queues[role.value].get()

    def get_agent_card(self, role: AgentRole) -> Optional[AgentCard]:
        return self._agent_cards.get(role.value)

    @property
    def registered_agents(self) -> List[str]:
        return list(self._queues.keys())
