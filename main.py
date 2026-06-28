"""
Main Entry Point — RegX Regulatory Horizon Scanner
===================================================
Start the system:

    python main.py

What happens on startup:
  1. LangSmith tracing is configured
  2. Telegram bot starts polling (handles onboarding + notifications)
  3. All 5 pipeline agents start their async listener loops
  4. Watchdog starts watching data/inbox/ for new regulation documents

To onboard a team:
    → Send /onboard to your Telegram bot

To trigger a regulation scan:
    → Drop a PDF, DOCX, EML, or TXT file into data/inbox/
"""

import asyncio
import logging
import sys

# Configure logging before anything else
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  [%(levelname)-8s]  %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

from orchestrator import Orchestrator


async def main():
    orchestrator = Orchestrator()
    await orchestrator.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
