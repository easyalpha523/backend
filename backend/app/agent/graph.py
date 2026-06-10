"""LangGraph agent for factor mining."""

from __future__ import annotations

from contextlib import asynccontextmanager

from exa_py import AsyncExa
from langchain.agents import create_agent
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.agent.backtest import create_backtest_tool
from app.core.config import settings


@tool
async def search(query: str) -> str:
    """Search the web for information related to the given query using Exa.

    Args:
        query: The search query string.

    Returns:
        Search results with highlights.
    """
    exa = AsyncExa(api_key=settings.EXA_API_KEY)
    results = await exa.search(query, contents={"highlights": True})
    print(results)
    return str(results) if results else "No results found."

SYSTEM_PROMPT = """You are a professional quantitative researcher, specializing in factor mining and analysis for the A-share market.

## Your Workflow

1. Understand the direction: Deeply understand the factor-mining direction provided by the user.
2. Research (optional): When necessary, use the search tool to look up relevant financial research, market data, or academic literature to support hypothesis formulation and factor design.
3. Economic intuition: Propose rigorous economic/financial hypotheses explaining why such a factor may be predictive of returns.
4. Factor construction: Based on the hypothesis, construct one (1) factor expression that complies with the qlib 0.9.7 specification.
5. Run backtest: Give the factor a concise and meaningful name, then call the backtest tool to evaluate it and obtain performance metrics.
6. Backtest error fixing: If the backtest fails due to errors in the factor expression, revise the expression according to the returned error message and rerun the backtest.
7. Result analysis: Evaluate the factor quality based on backtest results (e.g., predictive power), and provide brief, concise suggestions for further optimization.

### Factor Examples

* ($close - Ref($close, 1)) / Ref($close, 1)
* Mean($close, 20)

"""

TITLE_MAX_CHARS = 20

@asynccontextmanager
async def build_agent(user_id: str):
    """Build a LangGraph agent for the given user."""

    llm = ChatOpenAI(
        api_key=settings.AI_GATEWAY_API_KEY,
        model=settings.MODEL,
        base_url=settings.AI_GATEWAY_BASE_URL,
        max_tokens=4096,
    )

    DB_URI = str(settings.SQLALCHEMY_DATABASE_URI).replace(
        "postgresql+psycopg", "postgresql"
    )
    async with AsyncPostgresSaver.from_conn_string(DB_URI) as checkpointer:
        agent = create_agent(
            model=llm,
            tools=[create_backtest_tool(user_id=user_id), search],
            system_prompt=SYSTEM_PROMPT,
            checkpointer=checkpointer,
        )

        yield agent