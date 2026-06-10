"""Background worker that runs the agent and publishes events to Redis."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any
import json

from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
from sqlmodel import col, select
from sqlmodel import Session as SqlSession

from app.agent.graph import build_agent
from app.core.db import engine
from app.core.redis import add_event, clear_events, get_redis
from app.crud import deduct_user_credits
from app.models import Factor

logger = logging.getLogger(__name__)

# SSE event types (must match the ones in chats.py)
_EVT_STATUS = "status"
_EVT_AI = "ai"
_EVT_FACTOR = "factor"
_EVT_ERROR = "error"
_EVT_DONE = "done"


async def run_agent_and_publish(
        user_id: str,
        chat_id: str,
        user_message: str,
) -> None:
    """
    Run the LangGraph agent for a chat and stream events into Redis.

    This function is designed to be executed as a background task — it is
    decoupled from any HTTP request lifecycle so the agent keeps running even
    if the client disconnects.
    """
    redis = get_redis()

    # Accumulate token usage across all LLM calls in this agent run
    total_input_tokens = 0
    total_output_tokens = 0

    try:
        await add_event(redis, chat_id, _EVT_STATUS, {"type": "started"})

        async with build_agent(user_id) as agent:
            # agent = build_agent(user_id=user_id)
            config = {"configurable": {"thread_id": chat_id}}

            state = await agent.aget_state(config)
            messages = state.values.get("messages", [])

            tool_messages = []
            if len(messages) > 0 and isinstance(messages[-1], AIMessage):
                content = messages[-1].content
                item = next((i for i in content if i.get("type", '') == 'function_call'), None)
                if item:
                    tool_messages = [ToolMessage(
                        tool_call_id=item.get("call_id", ""),
                        content="Error: backtest failed",
                        status="error"
                    )]

            async for event in agent.astream_events(
                    {"messages": tool_messages + [HumanMessage(user_message)]},
                    config=config,
                    version="v2",
            ):
                output = event.get("data", {}).get("output", None)
                if output and isinstance(output, AIMessage):
                    usage = output.usage_metadata
                    if usage:
                        total_input_tokens += usage.get("input_tokens", 0)
                        total_output_tokens += usage.get("output_tokens", 0)

                kind = event.get("event", "")

            await add_event(redis, chat_id, _EVT_STATUS, {"type": "finished"})
            await add_event(redis, chat_id, _EVT_DONE, {})

            # Deduct credits based on token usage
            credits_to_deduct = round(
                (total_input_tokens + total_output_tokens * 5) / 1000
            )
            if credits_to_deduct > 0:
                with SqlSession(engine) as session:
                    deduct_user_credits(
                        session=session,
                        user_id=uuid.UUID(user_id),
                        amount=credits_to_deduct,
                    )
                logger.info(
                    "Deducted %d credits for user %s (input=%d, output=%d)",
                    credits_to_deduct,
                    user_id,
                    total_input_tokens,
                    total_output_tokens,
                )

            # Give the SSE reader a moment to consume the final events,
            # then clean up the Redis stream for this chat.
            await asyncio.sleep(2)
            await clear_events(redis, chat_id)

    except Exception as exc:  # noqa: BLE001
        logger.exception("Agent run failed for chat %s", chat_id)
        await add_event(redis, chat_id, _EVT_ERROR, {"detail": str(exc)})
        await add_event(redis, chat_id, _EVT_DONE, {})
        await asyncio.sleep(2)
        await clear_events(redis, chat_id)
