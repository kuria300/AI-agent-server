from typing import Literal
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from app.security import verify_api_key
from app.services.agent import generate_reply, CommandApprovalService
from app.routes.params import SessionId

# prefix puts /agent in route tags grooup all routes under this in swagger docs
# depends is for dependency injection in fastapi run a function and injet the results in the route here we run and verify apikey on this routes
chat_router = APIRouter(prefix="/api/agent", tags=["agent"], dependencies=[Depends(verify_api_key)])

class ChatReq(BaseModel):
    question: str
    mode: str = 'general'


class PendingCommand(BaseModel):
    id: str
    command: str


class CommandResult(BaseModel):
    command: str | None
    exit_code: int | None
    output: str
    rejected: bool
    timed_out: bool
    truncated: bool


class ChatRes(BaseModel):
    message: str
    pending_command: PendingCommand | None = None
    command_result: CommandResult | None = None


class ApprovalReq(BaseModel):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[a-f0-9]+$")
    mode: str = 'general'
    decision: Literal["approve", "deny"]

@chat_router.post('/chat', response_model=ChatRes)
async def chat(session_id: SessionId, request: ChatReq):
    ans = await generate_reply(
        question=request.question,
        mode=request.mode,
        session_id=session_id
    )

    return ans


@chat_router.post('/chat/approve', response_model=ChatRes)
async def approve_command(session_id: SessionId, request: ApprovalReq):
    return await CommandApprovalService.from_app_state().resume(
        session_id=session_id,
        mode=request.mode,
        run_id=request.id,
        decision=request.decision,
    )



