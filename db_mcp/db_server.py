"""
MCP Database Server
===================
Exposes local SQLite operations as MCP tools.
Run directly or launched as a subprocess by DBClient.

    python mcp/db_server.py

Tables
------
regulation_tracking  — one row per (task_id, team_id) pair
teams                — onboarded team registry

Tools exposed
-------------
  upsert_regulation_record   create/update a regulation row
  update_regulation_status   update status, summary, or analysis
  get_team_regulations       all rows for one team
  get_regulation_records     all team rows for one regulation
  upsert_team                create/update team registry row
  get_all_teams              list all onboarded teams
"""

import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import mcp.types as types
from dotenv import load_dotenv
from mcp.server import Server
from mcp.server.stdio import stdio_server

load_dotenv()

logger  = logging.getLogger(__name__)
DB_PATH = os.getenv("DB_PATH", "db/regx_scanner.db")
app     = Server("regx-db-server")


# ─────────────────────────────────────────────────────────────────
# DB helpers
# ─────────────────────────────────────────────────────────────────

def _get_conn() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db():
    """Create tables on first run."""
    conn = _get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS regulation_tracking (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id           TEXT NOT NULL,
            regulation_id     TEXT NOT NULL,
            regulation_name   TEXT,
            source_file       TEXT,
            team_id           TEXT NOT NULL,
            jurisdiction      TEXT,
            is_relevant       INTEGER DEFAULT 0,
            relevance_summary TEXT,
            status            TEXT DEFAULT 'scanning',
            impact_analysis   TEXT,
            created_at        TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at        TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(task_id, team_id)
        );

        CREATE TABLE IF NOT EXISTS teams (
            team_id          TEXT PRIMARY KEY,
            team_name        TEXT,
            background       TEXT,
            jurisdictions    TEXT,
            telegram_chat_id TEXT,
            contact_name     TEXT,
            config_path      TEXT,
            onboarded_at     TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.commit()
    conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─────────────────────────────────────────────────────────────────
# MCP Tool definitions
# ─────────────────────────────────────────────────────────────────

@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="upsert_regulation_record",
            description="Create or update a regulation tracking record for a specific team.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id":           {"type": "string"},
                    "regulation_id":     {"type": "string"},
                    "regulation_name":   {"type": "string"},
                    "source_file":       {"type": "string"},
                    "team_id":           {"type": "string"},
                    "jurisdiction":      {"type": "string"},
                    "status":            {"type": "string"},
                    "is_relevant":       {"type": "boolean"},
                    "relevance_summary": {"type": "string"},
                },
                "required": ["task_id", "regulation_id", "team_id"],
            },
        ),
        types.Tool(
            name="update_regulation_status",
            description="Update status, relevance summary, or impact analysis for a record.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id":           {"type": "string"},
                    "team_id":           {"type": "string"},
                    "status":            {"type": "string"},
                    "relevance_summary": {"type": "string"},
                    "impact_analysis":   {"type": "string"},
                },
                "required": ["task_id", "team_id", "status"],
            },
        ),
        types.Tool(
            name="get_team_regulations",
            description="Get all regulation tracking records for a specific team.",
            inputSchema={
                "type": "object",
                "properties": {"team_id": {"type": "string"}},
                "required": ["team_id"],
            },
        ),
        types.Tool(
            name="get_regulation_records",
            description="Get all team records associated with a specific regulation task.",
            inputSchema={
                "type": "object",
                "properties": {"task_id": {"type": "string"}},
                "required": ["task_id"],
            },
        ),
        types.Tool(
            name="upsert_team",
            description="Register or update a team in the teams table.",
            inputSchema={
                "type": "object",
                "properties": {
                    "team_id":          {"type": "string"},
                    "team_name":        {"type": "string"},
                    "background":       {"type": "string"},
                    "jurisdictions":    {"type": "string"},
                    "telegram_chat_id": {"type": "string"},
                    "contact_name":     {"type": "string"},
                    "config_path":      {"type": "string"},
                },
                "required": ["team_id"],
            },
        ),
        types.Tool(
            name="get_all_teams",
            description="Return all onboarded teams from the teams table.",
            inputSchema={"type": "object", "properties": {}},
        ),
    ]


# ─────────────────────────────────────────────────────────────────
# MCP Tool execution
# ─────────────────────────────────────────────────────────────────

@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    conn = _get_conn()
    try:
        if name == "upsert_regulation_record":
            conn.execute(
                """
                INSERT INTO regulation_tracking
                    (task_id, regulation_id, regulation_name, source_file,
                     team_id, jurisdiction, status, is_relevant, relevance_summary, updated_at)
                VALUES
                    (:task_id, :regulation_id, :regulation_name, :source_file,
                     :team_id, :jurisdiction, :status, :is_relevant, :relevance_summary, :now)
                ON CONFLICT(task_id, team_id) DO UPDATE SET
                    status            = excluded.status,
                    is_relevant       = excluded.is_relevant,
                    relevance_summary = excluded.relevance_summary,
                    updated_at        = excluded.updated_at
                """,
                {
                    "task_id":           arguments["task_id"],
                    "regulation_id":     arguments["regulation_id"],
                    "regulation_name":   arguments.get("regulation_name", ""),
                    "source_file":       arguments.get("source_file", ""),
                    "team_id":           arguments["team_id"],
                    "jurisdiction":      arguments.get("jurisdiction", ""),
                    "status":            arguments.get("status", "scanning"),
                    "is_relevant":       1 if arguments.get("is_relevant") else 0,
                    "relevance_summary": arguments.get("relevance_summary", ""),
                    "now":               _now(),
                },
            )
            conn.commit()
            return [types.TextContent(type="text", text="OK")]

        elif name == "update_regulation_status":
            conn.execute(
                """
                UPDATE regulation_tracking
                SET status            = :status,
                    relevance_summary = COALESCE(:relevance_summary, relevance_summary),
                    impact_analysis   = COALESCE(:impact_analysis, impact_analysis),
                    updated_at        = :now
                WHERE task_id = :task_id AND team_id = :team_id
                """,
                {
                    "task_id":           arguments["task_id"],
                    "team_id":           arguments["team_id"],
                    "status":            arguments["status"],
                    "relevance_summary": arguments.get("relevance_summary"),
                    "impact_analysis":   arguments.get("impact_analysis"),
                    "now":               _now(),
                },
            )
            conn.commit()
            return [types.TextContent(type="text", text="OK")]

        elif name == "get_team_regulations":
            rows = conn.execute(
                "SELECT * FROM regulation_tracking WHERE team_id = ? ORDER BY created_at DESC",
                (arguments["team_id"],),
            ).fetchall()
            return [types.TextContent(type="text", text=json.dumps([dict(r) for r in rows]))]

        elif name == "get_regulation_records":
            rows = conn.execute(
                "SELECT * FROM regulation_tracking WHERE task_id = ? ORDER BY team_id",
                (arguments["task_id"],),
            ).fetchall()
            return [types.TextContent(type="text", text=json.dumps([dict(r) for r in rows]))]

        elif name == "upsert_team":
            conn.execute(
                """
                INSERT INTO teams
                    (team_id, team_name, background, jurisdictions,
                     telegram_chat_id, contact_name, config_path)
                VALUES
                    (:team_id, :team_name, :background, :jurisdictions,
                     :telegram_chat_id, :contact_name, :config_path)
                ON CONFLICT(team_id) DO UPDATE SET
                    team_name        = excluded.team_name,
                    background       = excluded.background,
                    jurisdictions    = excluded.jurisdictions,
                    telegram_chat_id = excluded.telegram_chat_id,
                    contact_name     = excluded.contact_name,
                    config_path      = excluded.config_path
                """,
                {
                    "team_id":          arguments["team_id"],
                    "team_name":        arguments.get("team_name", ""),
                    "background":       arguments.get("background", ""),
                    "jurisdictions":    arguments.get("jurisdictions", ""),
                    "telegram_chat_id": arguments.get("telegram_chat_id", ""),
                    "contact_name":     arguments.get("contact_name", ""),
                    "config_path":      arguments.get("config_path", ""),
                },
            )
            conn.commit()
            return [types.TextContent(type="text", text="OK")]

        elif name == "get_all_teams":
            rows = conn.execute("SELECT * FROM teams ORDER BY team_id").fetchall()
            return [types.TextContent(type="text", text=json.dumps([dict(r) for r in rows]))]

        else:
            return [types.TextContent(type="text", text=f"Unknown tool: {name}")]

    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────

async def main():
    _init_db()
    logger.info(f"[MCP DB Server] Serving DB at: {DB_PATH}")
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
