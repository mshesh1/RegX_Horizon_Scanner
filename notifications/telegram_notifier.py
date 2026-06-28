"""
Telegram Manager (Unified Bot)
==============================
Single bot handles ALL Telegram interactions:
  - Outbound notifications to teams
  - Onboarding conversation routing
  - "give analysis" command detection

Message routing priority:
  1. If chat is in an active onboarding session → onboarding handler
  2. If message contains "give analysis" → impact analysis trigger
  3. Unknown → helpful reply

The OnboardingAgent registers itself here so this class can delegate
onboarding messages to it without circular imports.
"""

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from telegram import Bot, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logger = logging.getLogger(__name__)


class TelegramManager:
    """
    Centralised Telegram interface.
    Injected into agents that need to send messages or register callbacks.
    """

    def __init__(self, bot_token: str):
        self._token = bot_token
        self._app: Optional[Application] = None

        # chat_id → list of (task_id, team_id, async_callback)
        # Populated by TeamRelevanceAgent when a team is notified
        self._analysis_callbacks: Dict[str, List[Tuple[str, str, Callable]]] = {}

        # Tracks which chat_ids are currently in an onboarding flow
        self._onboarding_chats: set = set()

        # Set by Orchestrator after OnboardingAgent is created
        self._onboarding_agent = None

    def set_onboarding_agent(self, agent):
        """Wire in the OnboardingAgent after initialisation (avoids circular deps)."""
        self._onboarding_agent = agent

    # ─────────────────────────────────────────────────────────────
    # Outbound messages
    # ─────────────────────────────────────────────────────────────

    async def send_message(self, chat_id: str, text: str):
        """Send a plain text message to a chat (no markdown formatting)."""
        try:
            await self._app.bot.send_message(
                chat_id=int(chat_id),
                text=text,
            )
        except Exception as exc:
            logger.error(f"[Telegram] Failed to send to {chat_id}: {exc}")

    # ─────────────────────────────────────────────────────────────
    # Analysis callback registry
    # ─────────────────────────────────────────────────────────────

    def register_analysis_callback(
        self, task_id: str, team_id: str, chat_id: str, callback: Callable
    ):
        """
        Register a callback triggered when the team sends "give analysis".
        Multiple callbacks can be pending per chat (multiple regulations).
        """
        if chat_id not in self._analysis_callbacks:
            self._analysis_callbacks[chat_id] = []
        self._analysis_callbacks[chat_id].append((task_id, team_id, callback))
        logger.info(f"[Telegram] Analysis callback registered — team: {team_id}, task: {task_id}")

    # ─────────────────────────────────────────────────────────────
    # Onboarding session tracking
    # ─────────────────────────────────────────────────────────────

    def mark_onboarding_active(self, chat_id: str):
        self._onboarding_chats.add(chat_id)

    def mark_onboarding_done(self, chat_id: str):
        self._onboarding_chats.discard(chat_id)

    def is_onboarding(self, chat_id: str) -> bool:
        return chat_id in self._onboarding_chats

    # ─────────────────────────────────────────────────────────────
    # Telegram Application lifecycle
    # ─────────────────────────────────────────────────────────────

    async def start(self):
        """Build and start the Telegram Application."""
        self._app = Application.builder().token(self._token).build()

        # Register handlers
        self._app.add_handler(CommandHandler("onboard", self._cmd_onboard))
        self._app.add_handler(CommandHandler("start",   self._cmd_start))
        self._app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self._route_message)
        )

        await self._app.initialize()
        await self._app.start()
        await self._app.updater.start_polling(drop_pending_updates=True)
        logger.info("[Telegram] Bot polling started.")

    async def stop(self):
        if self._app:
            await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()

    # ─────────────────────────────────────────────────────────────
    # Command handlers
    # ─────────────────────────────────────────────────────────────

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "👋 Welcome to RegX Regulatory Horizon Scanner.\n\n"
            "Commands:\n"
            "  /onboard — Register your team to receive regulatory alerts\n\n"
            "Once onboarded, you'll receive notifications here when new "
            "regulations affect your jurisdiction."
        )

    async def _cmd_onboard(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Delegate /onboard to the OnboardingAgent."""
        if self._onboarding_agent is None:
            await update.message.reply_text("Onboarding agent is not available.")
            return
        chat_id = str(update.effective_chat.id)
        self.mark_onboarding_active(chat_id)
        await self._onboarding_agent.start_conversation(chat_id, update)

    # ─────────────────────────────────────────────────────────────
    # Message router
    # ─────────────────────────────────────────────────────────────

    async def _route_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Route incoming text messages to the correct handler."""
        chat_id = str(update.effective_chat.id)
        text    = update.message.text.strip()

        # 1 — Active onboarding session
        if self.is_onboarding(chat_id) and self._onboarding_agent:
            await self._onboarding_agent.handle_message(chat_id, text, update)
            return

        # 2 — "give analysis" command
        if "give analysis" in text.lower():
            pending = self._analysis_callbacks.get(chat_id, [])
            if pending:
                # Take the oldest pending callback for this chat
                task_id, team_id, callback = pending.pop(0)
                logger.info(f"[Telegram] 'give analysis' → task: {task_id}, team: {team_id}")
                asyncio.create_task(callback(task_id, team_id))
                await update.message.reply_text(
                    "⏳ Generating your impact analysis... we'll send it shortly."
                )
            else:
                await update.message.reply_text(
                    "No pending analysis requests found for your team."
                )
            return

        # 3 — Default
        await update.message.reply_text(
            "Use /onboard to register your team, or wait for regulatory alerts.\n"
            "Reply 'give analysis' when prompted after a relevance notification."
        )
