"""
LangSmith Tracer Setup
======================
Call setup_langsmith() once at application startup.
After that, all LangChain LLM calls AND any function decorated with
@traceable are automatically traced in LangSmith.
"""

import os
import logging

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


def setup_langsmith():
    """
    Configure environment variables required for LangSmith auto-tracing.
    LangChain reads LANGCHAIN_TRACING_V2 and LANGCHAIN_API_KEY at import time,
    so this must be called BEFORE importing any LangChain components in production.
    Here we call it early in main.py to ensure it takes effect.
    """
    api_key = os.getenv("LANGSMITH_API_KEY") or os.getenv("LANGCHAIN_API_KEY", "")
    project  = os.getenv("LANGSMITH_PROJECT") or os.getenv("LANGCHAIN_PROJECT", "reg-horizon-scanner")
    endpoint = os.getenv("LANGCHAIN_ENDPOINT", "https://api.smith.langchain.com")

    if not api_key:
        logger.warning(
            "[LangSmith] LANGSMITH_API_KEY not set — tracing DISABLED. "
            "Add it to .env to enable observability."
        )
        return

    # These env vars are read by LangChain's internal tracing callback
    os.environ["LANGCHAIN_TRACING_V2"] = "true"
    os.environ["LANGCHAIN_API_KEY"]    = api_key
    os.environ["LANGCHAIN_PROJECT"]    = project
    os.environ["LANGCHAIN_ENDPOINT"]   = endpoint

    logger.info(f"[LangSmith] Tracing ENABLED → project: '{project}'  endpoint: {endpoint}")
