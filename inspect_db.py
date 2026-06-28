"""
Quick database inspection script
Shows what's currently stored in the MCP SQLite database
"""

import sqlite3
import json
from pathlib import Path

DB_PATH = "db/regx_scanner.db"

def inspect_db():
    if not Path(DB_PATH).exists():
        print(f"❌ Database not found at: {DB_PATH}")
        return

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # ── Teams Table ──────────────────────────────────────────────
    print("\n" + "="*80)
    print("TEAMS REGISTRY")
    print("="*80)
    teams = cursor.execute("SELECT * FROM teams").fetchall()
    if teams:
        for team in teams:
            print(f"\n▪ Team ID: {team['team_id']}")
            print(f"  Name: {team['team_name']}")
            print(f"  Background: {team['background']}")
            print(f"  Jurisdictions: {team['jurisdictions']}")
            print(f"  Telegram Chat ID: {team['telegram_chat_id']}")
            print(f"  Contact: {team['contact_name']}")
            print(f"  Onboarded: {team['onboarded_at']}")
    else:
        print("❌ No teams registered yet")

    # ── Regulation Tracking Table ────────────────────────────────
    print("\n" + "="*80)
    print("REGULATION TRACKING")
    print("="*80)
    regs = cursor.execute(
        "SELECT * FROM regulation_tracking ORDER BY created_at DESC"
    ).fetchall()
    
    if regs:
        for reg in regs:
            print(f"\n▪ Task ID: {reg['task_id']}")
            print(f"  Regulation: {reg['regulation_name']} (ID: {reg['regulation_id']})")
            print(f"  Team: {reg['team_id']}")
            print(f"  Source: {reg['source_file']}")
            print(f"  Jurisdiction: {reg['jurisdiction']}")
            print(f"  Status: {reg['status']}")
            print(f"  Is Relevant: {bool(reg['is_relevant'])}")
            if reg['relevance_summary']:
                summary = reg['relevance_summary'][:150] + "..." if len(reg['relevance_summary']) > 150 else reg['relevance_summary']
                print(f"  Summary: {summary}")
            if reg['impact_analysis']:
                analysis = reg['impact_analysis'][:150] + "..." if len(reg['impact_analysis']) > 150 else reg['impact_analysis']
                print(f"  Analysis: {analysis}")
            print(f"  Created: {reg['created_at']}")
            print(f"  Updated: {reg['updated_at']}")
    else:
        print("❌ No regulations tracked yet")

    # ── Summary Stats ────────────────────────────────────────────
    print("\n" + "="*80)
    print("SUMMARY STATS")
    print("="*80)
    team_count = cursor.execute("SELECT COUNT(*) as cnt FROM teams").fetchone()['cnt']
    reg_count = cursor.execute("SELECT COUNT(*) as cnt FROM regulation_tracking").fetchone()['cnt']
    relevant_count = cursor.execute(
        "SELECT COUNT(*) as cnt FROM regulation_tracking WHERE is_relevant = 1"
    ).fetchone()['cnt']
    
    print(f"✓ Teams registered: {team_count}")
    print(f"✓ Total regulations tracked: {reg_count}")
    print(f"✓ Relevant regulations: {relevant_count}")

    conn.close()

if __name__ == "__main__":
    inspect_db()
