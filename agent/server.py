"""The agent runtime as an HTTP service (the `agent` container).

  POST /agent/chat   {"message": "...", "conversation_id": "<uuid or omitted>"}
               -> {"conversation_id", "run_id", "answer", "status", "steps"}
  GET  /health

Protected by the same X-API-Key as the API. Run with:
  uvicorn agent.server:app --port 8001
The trace for a conversation is served by the API at GET /conversations/{id}/trace.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from uuid import UUID

import anyio
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.auth import ApiKeyMiddleware
from app.api.errors import install_error_handlers
from app.db.pool import close_pools
from app.service import conversations
from app.service.errors import NotFoundError

from .llm import chat
from .loop import TurnIn, open_tools, run_turn


class ChatOut(BaseModel):
    conversation_id: UUID
    run_id: UUID
    answer: str
    status: str
    steps: int


def create_app(*, api_key: str | None = None, chat_fn=chat, mcp_url: str | None = None,
               mcp_api_key: str | None = None) -> FastAPI:
    api_key = api_key if api_key is not None else os.environ.get("API_KEY", "")
    if not api_key.strip():
        raise RuntimeError("API_KEY is not set")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        close_pools()

    app = FastAPI(title="Scheduling agent", version="0.1.0", lifespan=lifespan)
    install_error_handlers(app)

    @app.get("/health")
    def health() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.post("/agent/chat", response_model=ChatOut)
    async def chat_endpoint(body: TurnIn) -> ChatOut:
        # Checked before the MCP session opens: errors raised inside it reach
        # us wrapped in an ExceptionGroup and would turn a 404 into a 500.
        if body.conversation_id is not None and not await anyio.to_thread.run_sync(
            lambda: conversations.conversation_exists(body.conversation_id)
        ):
            raise NotFoundError("conversation not found",
                                details={"conversation_id": str(body.conversation_id)})
        # One MCP session per turn: the server is stateless, so this is cheap.
        async with open_tools(mcp_url, mcp_api_key) as tools:
            result = await run_turn(body, tools=tools, chat_fn=chat_fn)
        return ChatOut(**result.__dict__)

    app.add_middleware(ApiKeyMiddleware, api_key=api_key, exempt_paths=("/health",))
    return app


def __getattr__(name: str):
    if name == "app":
        global app
        app = create_app()
        return app
    raise AttributeError(name)
