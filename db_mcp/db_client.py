"""
MCP Database Client
===================
Async interface that agents use to call DB tools via MCP.

The client automatically spawns db_server.py as a subprocess
via stdio transport, so no separate server process needs to be
started manually.

Usage (context manager — creates a fresh connection per call):
    async with DBClient() as db:
        await db.upsert_team(team_id="team_1", team_name="Risk Team", ...)
        records = await db.get_team_regulations(team_id="team_1")
"""

import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp.client.session import ClientSession
from mcp import StdioServerParameters
from mcp.client.stdio import stdio_client

logger = logging.getLogger(__name__)

# Absolute path to the MCP server script
_SERVER_SCRIPT = str(Path(__file__).parent / "db_server.py")


class DBClient:
    """
    Thin async wrapper around the MCP client session.
    Each `async with DBClient()` spawns db_server.py, executes the
    required calls, and tears everything down on exit.

    This keeps the SQLite writes serialised through a single server
    process per call-group — safe for concurrent asyncio agents.
    """

    def __init__(self):
        self._server_params = StdioServerParameters(
            command=sys.executable,
            args=[_SERVER_SCRIPT],
        )
        self._cm      = None
        self._session: Optional[ClientSession] = None

    async def __aenter__(self) -> "DBClient":
        self._cm = stdio_client(self._server_params)
        read, write = await self._cm.__aenter__()
        self._session = ClientSession(read, write)
        await self._session.__aenter__()
        await self._session.initialize()
        return self

    async def __aexit__(self, *args):
        if self._session:
            try:
                await self._session.__aexit__(*args)
            except Exception:
                pass
        if self._cm:
            try:
                await self._cm.__aexit__(*args)
            except Exception:
                pass

    # ─────────────────────────────────────────────────────────────
    # Internal call helper
    # ─────────────────────────────────────────────────────────────

    async def _call(self, tool_name: str, args: Dict[str, Any]) -> Any:
        """Call an MCP tool and return the parsed response."""
        result = await self._session.call_tool(tool_name, arguments=args)
        if result.content:
            text = result.content[0].text
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
        return None

    # ─────────────────────────────────────────────────────────────
    # Public API — mirrors the MCP tools defined in db_server.py
    # ─────────────────────────────────────────────────────────────

    async def upsert_regulation_record(self, **kwargs) -> str:
        """Create or update a regulation tracking record."""
        return await self._call("upsert_regulation_record", kwargs)

    async def update_regulation_status(self, **kwargs) -> str:
        """Update status, relevance summary, or impact analysis."""
        return await self._call("update_regulation_status", kwargs)

    async def get_team_regulations(self, team_id: str) -> List[Dict]:
        """Return all regulation records for a team."""
        result = await self._call("get_team_regulations", {"team_id": team_id})
        return result if isinstance(result, list) else []

    async def get_regulation_records(self, task_id: str) -> List[Dict]:
        """Return all team records for a regulation task."""
        result = await self._call("get_regulation_records", {"task_id": task_id})
        return result if isinstance(result, list) else []

    async def upsert_team(self, **kwargs) -> str:
        """Register or update a team."""
        return await self._call("upsert_team", kwargs)

    async def get_all_teams(self) -> List[Dict]:
        """Return all onboarded teams."""
        result = await self._call("get_all_teams", {})
        return result if isinstance(result, list) else []
