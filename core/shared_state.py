"""
Shared State
============
RegulationState is the single mutable object that flows through the pipeline.
Jurisdiction Agent writes matched jurisdictions; Team Relevance Agent reads them
and writes team-level results. Both agents share the same state object via
the StateStore, keyed by task_id.
"""

from typing import Dict, List, Optional
from pydantic import BaseModel, Field


# ─────────────────────────────────────────────────────────────────
# Per-Team Relevance Result
# ─────────────────────────────────────────────────────────────────

class TeamRelevanceResult(BaseModel):
    """Outcome of Team Relevance Agent analysis for one team."""
    team_id:            str
    is_relevant:        bool
    relevance_summary:  str
    notification_sent:  bool = False
    analysis_requested: bool = False    # set to True when team replies "give analysis"


# ─────────────────────────────────────────────────────────────────
# Central State Object per Regulation
# ─────────────────────────────────────────────────────────────────

class RegulationState(BaseModel):
    """
    Shared mutable state for one regulation being processed.
    Created by Scanning Agent; enriched by every subsequent agent.
    """
    task_id:              str
    regulation_id:        str                            # SHA-based doc fingerprint
    regulation_name:      str
    source_file:          str
    collection_name:      str = ""                       # ChromaDB collection name

    # Extracted metadata (populated by Scanning Agent LLM call)
    issuing_body:         Optional[str] = None
    effective_date:       Optional[str] = None
    raw_summary:          Optional[str] = None

    # Set by RegX Relevance Agent
    is_regx_relevant:     bool = False
    regx_relevance_reason: Optional[str] = None

    # Set by Jurisdiction Agent
    matched_jurisdictions: List[str] = Field(default_factory=list)
    affected_teams:        List[str] = Field(default_factory=list)

    # Set by Team Relevance Agent (keyed by team_id)
    team_relevance:        Dict[str, TeamRelevanceResult] = Field(default_factory=dict)

    # Raw chunks from Docling (first 20 stored for quick context)
    chunks:                List[str] = Field(default_factory=list)


# ─────────────────────────────────────────────────────────────────
# In-Memory State Store — keyed by task_id
# ─────────────────────────────────────────────────────────────────

class StateStore:
    """
    Simple in-memory registry of RegulationState objects.
    All agents receive a reference to the same StateStore instance
    (injected by the Orchestrator), so updates are immediately visible
    to all agents without any extra messaging.
    """

    def __init__(self):
        self._store: Dict[str, RegulationState] = {}

    def set(self, state: RegulationState):
        self._store[state.task_id] = state

    def get(self, task_id: str) -> Optional[RegulationState]:
        return self._store.get(task_id)

    def all(self) -> List[RegulationState]:
        return list(self._store.values())

    def update(self, task_id: str, **kwargs):
        """Convenience: update fields on an existing state object."""
        state = self._store.get(task_id)
        if state:
            for key, value in kwargs.items():
                setattr(state, key, value)
