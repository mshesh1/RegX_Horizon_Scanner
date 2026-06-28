"""
Onboarding Agent (LangGraph Version)
====================================
Conversational team registration with multi-turn dialogue.

LangGraph-like Structure with @traceable:
  1. User sends /onboard → start_conversation()
  2. For each message → handle_message():
     a. generate_response   → Claude with history (@traceable)
     b. check_completion    → Check if <ONBOARDING_COMPLETE> (@traceable)
     c. evaluate_response   → EVAL NODE: score response quality (@traceable)
     d. finalize_onboarding → Save YAML + MCP + confirmation (@traceable)

Maintains per-chat conversation history via _conversations dict.
"""

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langsmith import traceable
from telegram import Update

from db_mcp.db_client import DBClient

load_dotenv()
logger = logging.getLogger(__name__)

TEAMS_CONFIG_DIR = "config/teams"

_SYSTEM_PROMPT = """You are RegX's friendly onboarding assistant helping teams register for Regulatory Horizon Scanner.

Collect through natural conversation:
  1. team_id         — identifier like team_1 (no spaces)
  2. team_name       — full team name
  3. background      — 2-3 sentences about the team
  4. responsibilities — list of areas they handle
  5. jurisdictions   — EU, UK, US, APAC (can select multiple)
  6. contact_name    — contact person name

Guidelines:
  - Be warm, conversational, professional
  - Ask 1-2 things at a time
  - Confirm collected info naturally
  - For jurisdictions: ask "Which of these? (EU, UK, US, APAC)"

When ALL six fields confirmed, output:

<ONBOARDING_COMPLETE>
{
  "team_id": "team_1",
  "team_name": "Risk Team",
  "background": "Manages credit, market, operational risks.",
  "responsibilities": ["credit risk", "market risk", "operational risk"],
  "jurisdictions": ["EU", "UK"],
  "contact_name": "Jane Smith"
}
</ONBOARDING_COMPLETE>

Do NOT output the block until ALL details are confirmed."""


class OnboardingAgent:
    """LangGraph-style conversational agent with @traceable eval nodes."""

    def __init__(self):
        self.llm = ChatAnthropic(
            model=os.getenv("CLAUDE_MODEL", "claude-3-5-sonnet-20241022"),
            temperature=0.3,
        )
        self._conversations: Dict[str, List] = {}
        os.makedirs(TEAMS_CONFIG_DIR, exist_ok=True)

    async def start_conversation(self, chat_id: str, update: Update):
        """Initialize onboarding session."""
        self._conversations[chat_id] = []

        greeting = (
            "👋 Hi! I'm the RegX Onboarding Assistant.\n\n"
            "I'll help register your team for regulatory alerts in just a few minutes!\n\n"
            "Let's start — what's your team's name or identifier? (e.g. 'Risk Team' or 'team_1')"
        )
        await update.message.reply_text(greeting)

    @traceable(name="onboarding.handle_message")
    async def handle_message(self, chat_id: str, text: str, update: Update):
        """Process one message in the conversation."""
        if chat_id not in self._conversations:
            await update.message.reply_text("Session expired. Send /onboard to restart.")
            return

        # Node 1: Generate response
        ai_reply = await self._node_generate_response(chat_id, text)

        # Node 2: Check completion
        is_complete = await self._node_check_completion(ai_reply)

        # Node 3: Evaluate response quality
        quality_score = await self._node_evaluate_response(ai_reply, is_complete)

        # Node 4: Finalize if complete
        if is_complete:
            await self._node_finalize_onboarding(chat_id, ai_reply, update)
        else:
            await update.message.reply_text(ai_reply)

    @traceable(name="onboarding.node_generate_response")
    async def _node_generate_response(self, chat_id: str, user_text: str) -> str:
        """Node 1: Generate Claude response with conversation history."""
        # Append user message
        self._conversations[chat_id].append(HumanMessage(content=user_text))

        # Build message history
        messages = [SystemMessage(content=_SYSTEM_PROMPT)] + self._conversations[chat_id]

        # Call Claude
        response = self.llm.invoke(messages)
        ai_reply = response.content

        # Append AI response
        self._conversations[chat_id].append(AIMessage(content=ai_reply))

        logger.info(f"[OnboardingAgent] Response generated ({len(ai_reply)} chars)")
        return ai_reply

    @traceable(name="onboarding.node_check_completion")
    async def _node_check_completion(self, ai_reply: str) -> bool:
        """Node 2: Check if onboarding is complete."""
        is_complete = (
            "<ONBOARDING_COMPLETE>" in ai_reply
            and "</ONBOARDING_COMPLETE>" in ai_reply
        )
        logger.info(f"[OnboardingAgent] Completion check: {is_complete}")
        return is_complete

    @traceable(name="onboarding.node_evaluate_response")
    async def _node_evaluate_response(self, ai_reply: str, is_complete: bool) -> float:
        """Node 3: EVAL NODE - Score response quality."""
        score = 0.0

        # Length quality
        if 50 < len(ai_reply) < 500:
            score += 0.2
        elif len(ai_reply) >= 500:
            score += 0.3

        # Completeness check (questions asked)
        question_markers = ["?", "help", "please tell", "can you"]
        if any(m in ai_reply.lower() for m in question_markers):
            score += 0.3

        # Confirmation statements
        if any(w in ai_reply.lower() for w in ["confirm", "great", "perfect", "thank"]):
            score += 0.2

        # JSON validity if complete
        if is_complete:
            try:
                start = ai_reply.index("<ONBOARDING_COMPLETE>") + len("<ONBOARDING_COMPLETE>")
                end = ai_reply.index("</ONBOARDING_COMPLETE>")
                json_text = ai_reply[start:end].strip()
                json.loads(json_text)
                score += 0.2
            except:
                score = 0.0  # Invalid JSON

        score = min(1.0, score)
        logger.info(f"[OnboardingAgent] EVAL RESPONSE QUALITY SCORE: {score:.2f}")

        return score

    @traceable(name="onboarding.node_finalize_onboarding")
    async def _node_finalize_onboarding(self, chat_id: str, ai_reply: str, update: Update):
        """Node 4: Save team, register in DB, confirm to user."""
        try:
            start = ai_reply.index("<ONBOARDING_COMPLETE>") + len("<ONBOARDING_COMPLETE>")
            end = ai_reply.index("</ONBOARDING_COMPLETE>")
            json_text = ai_reply[start:end].strip()
            team_data = json.loads(json_text)
        except (ValueError, json.JSONDecodeError) as e:
            logger.error(f"[OnboardingAgent] JSON parse error: {e}")
            await update.message.reply_text("⚠️ Error saving. Please try again.")
            return

        # Enrich data
        team_data["telegram_chat_id"] = chat_id
        team_data["onboarded_at"] = datetime.now(timezone.utc).isoformat()

        team_id = team_data["team_id"]
        config_path = Path(TEAMS_CONFIG_DIR) / f"{team_id}.yaml"

        # Save YAML
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(team_data, f, default_flow_style=False, allow_unicode=True)
        logger.info(f"[OnboardingAgent] Saved config: {config_path}")

        # Register in DB
        try:
            async with DBClient() as db:
                await db.upsert_team(
                    team_id=team_id,
                    team_name=team_data.get("team_name", ""),
                    background=team_data.get("background", ""),
                    jurisdictions=", ".join(team_data.get("jurisdictions", [])),
                    telegram_chat_id=chat_id,
                    contact_name=team_data.get("contact_name", ""),
                    config_path=str(config_path),
                )
            logger.info(f"[OnboardingAgent] Registered in DB: {team_id}")
        except Exception as e:
            logger.error(f"[OnboardingAgent] DB registration error: {e}")

        # Confirmation message
        jurs = ", ".join(team_data.get("jurisdictions", []))
        resp = ", ".join(team_data.get("responsibilities", []))

        confirmation = (
            f"✅ *Onboarding Complete!*\n\n"
            f"*Team ID:* `{team_id}`\n"
            f"*Team Name:* {team_data.get('team_name', '')}\n"
            f"*Jurisdictions:* {jurs}\n"
            f"*Responsibilities:* {resp}\n"
            f"*Contact:* {team_data.get('contact_name', '')}\n\n"
            f"🔔 Your team will receive regulatory alerts here.\n"
            f"Reply 'give analysis' for full impact reports."
        )

        await update.message.reply_text(confirmation, parse_mode="Markdown")

        # Clean up
        del self._conversations[chat_id]
        logger.info(f"[OnboardingAgent] Session closed: {chat_id}")

    def has_active_session(self, chat_id: str) -> bool:
        """Check if chat has an active onboarding session."""
        return chat_id in self._conversations
