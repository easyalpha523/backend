"""Chats router — create, list, inspect, and stream AI factor-mining chats."""

from __future__ import annotations

import json
import uuid
from typing import Any, AsyncGenerator

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import BaseModel
from sqlmodel import col, select

from app.agent.graph import TITLE_MAX_CHARS, build_agent
from app.agent.worker import run_agent_and_publish
from app.api.deps import CurrentUser, SessionDep
from app.core.redis import get_redis, read_events, clear_events
from app import crud
from app.models import (
    Chat,
    ChatMessage,
    ChatPublic,
    FactorMessageContent,
    Message,
)

router = APIRouter(prefix="/chats", tags=["chats"])

# SSE event types (must match worker.py)
_EVT_STATUS = "status"
_EVT_AI = "ai"
_EVT_FACTOR = "factor"
_EVT_ERROR = "error"
_EVT_DONE = "done"


def _sse(event: str, data: Any, event_id: str | None = None) -> str:
    """Format a single SSE message, optionally with an ``id`` field."""
    payload = json.dumps(data, ensure_ascii=False)
    parts: list[str] = []
    if event_id is not None:
        parts.append(f"id: {event_id}")
    parts.append(f"event: {event}")
    parts.append(f"data: {payload}")
    parts.append("")  # trailing newline
    parts.append("")  # blank line
    return "\n".join(parts)


# ── Endpoints ─────────────────────────────────────────────────────────────────


class _CreateChatBody(BaseModel):
    content: str


class _SendMessageBody(BaseModel):
    content: str


@router.post("", response_model=ChatPublic)
def create_chat(
    body: _CreateChatBody,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> Any:
    """
    Create a new chat and kick off the agent in the background.

    Returns the ``ChatPublic`` entity immediately.  The frontend should then
    connect to ``GET /chats/{chat_id}/events`` to receive the streaming
    response via SSE.
    """
    balance = crud.get_user_balance(session=session, user_id=current_user.id)
    if balance < 10:
        raise HTTPException(status_code=402, detail="Insufficient credits")

    title = body.content[:TITLE_MAX_CHARS]
    chat = Chat(
        user_id=current_user.id,
        title=title,
    )
    session.add(chat)
    session.commit()
    session.refresh(chat)

    # Start the agent in the background — it publishes events to Redis
    background_tasks.add_task(
        run_agent_and_publish,
        user_id=str(current_user.id),
        chat_id=str(chat.id),
        user_message=body.content,
    )

    return chat


@router.post("/{chat_id}/messages", response_model=Message)
def send_message(
    chat_id: uuid.UUID,
    body: _SendMessageBody,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> Any:
    """
    Send a user message to an existing chat and kick off the agent in the
    background.

    The frontend should connect to ``GET /chats/{chat_id}/events`` to receive
    the streaming response via SSE.
    """
    balance = crud.get_user_balance(session=session, user_id=current_user.id)
    if balance < 10:
        raise HTTPException(status_code=402, detail="Insufficient credits")

    chat = session.get(Chat, chat_id)
    if not chat or chat.is_deleted:
        raise HTTPException(status_code=404, detail="Chat not found")
    if chat.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not enough permissions")

    background_tasks.add_task(
        run_agent_and_publish,
        user_id=str(current_user.id),
        chat_id=str(chat_id),
        user_message=body.content,
    )

    return Message(message="Message sent successfully")


@router.get("/{chat_id}/events")
async def stream_chat_events(
    chat_id: uuid.UUID,
    request: Request,
    session: SessionDep,
    current_user: CurrentUser,
) -> StreamingResponse:
    """
    SSE endpoint that reads agent events from Redis and streams them to the
    client.

    Supports reconnection: the client should send the last received event id
    via the ``Last-Event-ID`` header (standard SSE mechanism) so that only
    events published after that point are delivered.
    """
    chat = session.get(Chat, chat_id)
    if not chat or chat.is_deleted:
        raise HTTPException(status_code=404, detail="Chat not found")
    if chat.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not enough permissions")

    # Standard SSE reconnection: browser sends Last-Event-ID automatically
    last_event_id = request.headers.get("Last-Event-ID")

    return StreamingResponse(
        _read_redis_and_stream(
            chat_id=str(chat_id),
            last_event_id=last_event_id,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


async def _read_redis_and_stream(
    chat_id: str,
    last_event_id: str | None = None,
) -> AsyncGenerator[str, None]:
    """
    Yield SSE frames by reading from the Redis stream for *chat_id*.

    If *last_event_id* is provided (via the ``Last-Event-ID`` header), reading
    starts just after that entry so the client can resume without missing
    events.
    """
    redis = get_redis()
    cursor = last_event_id or "0-0"
    done = False

    while not done:
        events = await read_events(redis, chat_id, last_id=cursor, block_ms=5000)

        if not events:
            # No new events within the block window — send a keep-alive comment
            yield ": keep-alive\n\n"
            continue

        for entry_id, event_type, data in events:
            cursor = entry_id
            yield _sse(event_type, data, event_id=entry_id)

            if event_type == _EVT_DONE:
                done = True
                break


@router.get("", response_model=list[ChatPublic])
def list_chats(session: SessionDep, current_user: CurrentUser) -> Any:
    """Return all non-deleted chats for the current user, newest first."""
    chats = session.exec(
        select(Chat)
        .where(Chat.user_id == current_user.id)
        .where(Chat.is_deleted == False)  # noqa: E712
        .order_by(col(Chat.created_at).desc())
    ).all()
    return chats


@router.get("/{chat_id}/messages", response_model=list[ChatMessage])
async def get_chat_messages(
    chat_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
) -> Any:
    """
    Return the message history for a specific chat in a frontend-friendly format.

    Message types:
    - "user"   — user's input message
    - "ai"     — assistant's text response
    - "factor" — factor expression + backtest result (extracted from tool messages)
    """
    chat = session.get(Chat, chat_id)
    if not chat or chat.is_deleted:
        raise HTTPException(status_code=404, detail="Chat not found")
    if chat.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not enough permissions")

    # redis = get_redis()
    # await clear_events(redis, chat_id)

    async with build_agent(user_id=str(current_user.id)) as agent:
        # agent = build_agent(user_id=str(current_user.id))
        config = {"configurable": {"thread_id": str(chat_id)}}

        latest = await agent.aget_state(config)
        # latest = await anext(history, None)
        if not latest:
            return []

        raw_messages = latest.values.get("messages", [])
        result: list[ChatMessage] = []

        # if len(raw_messages) > 0:
        #     last_msg = raw_messages[-1]
        #     print(last_msg)
        #     print(f"finish reason: {last_msg.response_metadata.get("finished_reason", None)}")
        #     finished = isinstance(last_msg, AIMessage) and last_msg.response_metadata.get("finished_reason", None) == "stop"
        #     print(finished)

        # index = next(
        #     (
        #         i for i in range(len(raw_messages) - 1, -1, -1)
        #         if isinstance(raw_messages[i], HumanMessage) or
        #            (isinstance(raw_messages[i], AIMessage)
        #            and raw_messages[i].response_metadata.get("finish_reason") == "stopstop")
        #     ),
        #     -1
        # )

        # if index < 0:
        #     return []

        # for msg in raw_messages[0: index + 1]:
        for msg in raw_messages:
            if isinstance(msg, HumanMessage):
                content = msg.content if isinstance(msg.content, str) else str(msg.content)
                result.append(ChatMessage(type="user", content=content, id=str(msg.id).replace("lc_run--", "")))

            elif isinstance(msg, AIMessage):
                # AIMessage may contain text and/or tool_calls
                text_content = msg.content if isinstance(msg.content, str) else ""
                if isinstance(msg.content, list):
                    text_parts = [
                        b["text"] for b in msg.content
                        if isinstance(b, dict) and b.get("type") == "text"
                    ]
                    text_content = "".join(text_parts)
                if text_content:
                    result.append(ChatMessage(type="ai", content=text_content, id=str(msg.id).replace("lc_run--", "")))

            elif isinstance(msg, ToolMessage):
                # ToolMessage carries the backtest tool output
                try:
                    raw = json.loads(msg.content) if isinstance(msg.content, str) else msg.content
                except (json.JSONDecodeError, TypeError):
                    raw = {}

                if isinstance(raw, dict) and "expr" in raw:
                    name = raw.get("name", "")
                    expr = raw.get("expr", "")
                    index = raw.get("index", -1)
                    backtest_result = raw.get("result")
                    result.append(
                        ChatMessage(
                            type="factor",
                            content=expr,
                            factor=FactorMessageContent(
                                name=name,
                                expr=expr,
                                index=index,
                                backtest_result=backtest_result,
                            ),
                            id=str(msg.id).replace("lc_run--", "")
                        )
                    )

        return result


@router.delete("/{chat_id}", response_model=Message)
def delete_chat(
    chat_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
) -> Any:
    """Soft-delete a chat by marking is_deleted as True."""
    chat = session.get(Chat, chat_id)
    if not chat or chat.is_deleted:
        raise HTTPException(status_code=404, detail="Chat not found")
    if chat.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not enough permissions")

    chat.is_deleted = True
    session.add(chat)
    session.commit()
    return Message(message="Chat deleted successfully")
