import asyncio
from functools import partial
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from app.security import verify_api_key
from ..services.agent import get_chat_history, clear_history, list_sessions
from ..state import app_state
from .params import SessionId

chat_hist_router = APIRouter(prefix="/api/agent", tags=['agent'], dependencies=[Depends(verify_api_key)])

@chat_hist_router.get('/chat-history')
async def history(session_id: SessionId, mode: str = "general"):
    """get history of a specific mode"""
    return await asyncio.get_running_loop().run_in_executor(app_state.get('thread_pool'), partial(get_chat_history, session_id, mode))


@chat_hist_router.delete("/history")
async def new_chat(session_id: SessionId, mode: str = "general"):
    await asyncio.get_running_loop().run_in_executor(app_state.get('thread_pool'), partial(clear_history, session_id, mode))
    return {"status": "cleared"}


@chat_hist_router.get('/summary')
async def session_summary():
    """get summary of sessions for that one user"""
    return await asyncio.get_running_loop().run_in_executor(app_state.get('thread_pool'), list_sessions)


