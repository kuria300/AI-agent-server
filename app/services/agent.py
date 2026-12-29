import asyncio
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Literal
import httpx
import ollama
from fastapi import HTTPException
from redis.exceptions import RedisError
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware, ModelCallLimitMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage, trim_messages
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command
from app.prompts.prompt import SYSTEM_PROMPT, CODING_PROMPT, RESEARCH_PROMPT
from app.state import app_state
# from langchain.core.prompts import PromptTemplate
from langchain_community.chat_message_histories import RedisChatMessageHistory
from app.tools.tools import (
    read_file,
    calculator,
    search,
    get_weather,
    fetch_url,
    get_datetime,
    run_command,
    build_search_documents_tool,
    build_list_documents_tool,
    build_summarize_document_tool,
)
from app.services.redis_service import redis_client, clear_history as clear_history_redis
from app.config import settings


PROMPTS= {
    "general": SYSTEM_PROMPT,
    "coding": CODING_PROMPT,
    "research":RESEARCH_PROMPT
}

MAX_MODEL_CALLS = 10
MAX_HISTORY_MESSAGES = 10
MAX_HISTORY_TOKENS = settings.ollama_num_ctx // 4

TOOL_DESCRIPTIONS = {
    "search": "Search the web (DuckDuckGo) for current events, news, or facts you don't know. Input: short keyword query.",
    "fetch_url": "Read the text of a public web page. Input: full http(s) URL from the user or a search result.",
    "calculator": "Evaluate a math expression, e.g. '17 * 23', 'sqrt(16) + 5', 'log(100)' (base 10), 'ln(5)'.",
    "get_datetime": "Get today's date and the current time. Input: optional IANA timezone like 'Africa/Nairobi'.",
    "get_weather": "Get current weather for a city. Input: city name, e.g. 'Nairobi' or 'Paris, FR'.",
    "read_file": "Read a project source file by path, e.g. 'app/services/agent.py'. Not for uploaded documents.",
    "search_documents": "Search the user's uploaded files and the shared knowledge base (Python, FastAPI, Django, React, PostgreSQL, Docker, Kubernetes, JavaScript docs, Wikipedia, arXiv). Input: short query about the content needed.",
    "list_documents": "List the user's uploaded files and the knowledge base sources. Use to find an exact filename.",
    "summarize_document": "Summarize one whole document by filename or part of it, e.g. 'background-tasks.md'. Optional focus.",
    "run_command": "Run one shell command in the sandbox folder /workspace (no internet); the user approves it first. Allowed: ls, cat, head, tail, grep, find, wc, python, git status/log/diff, pip list. No pipes, ;, &&, $, redirects or '..'.",
}

COMMAND_DENIED_REPLY = "Okay, I did not run {commands}. Nothing was executed in the sandbox."

logger = logging.getLogger(__name__)


class FollowUpRewriter:
    INSTRUCTIONS = (
        "You rewrite the user's latest message into one standalone question that makes sense without the conversation. "
        "Replace words like it, they, this, that and them with the thing they refer to. "
        "Keep the user's intent, language and level of detail. Do not answer the question. "
        "If the message is already standalone, or is not a question, return it unchanged. "
        "Keep commands, code, file names and quoted text exactly as written. "
        "Reply with only the rewritten message."
    )
    REFERENCE_WORDS = re.compile(
        r"\b(it|its|it's|they|them|their|this|that|these|those|he|she|him|her|there|same|above|previous|former|latter|one)\b",
        re.IGNORECASE,
    )
    MAX_HISTORY_MESSAGES = 6
    MAX_MESSAGE_CHARS = 400
    MAX_OUTPUT_TOKENS = 96

    def __init__(self, llm: BaseChatModel):
        self._llm = llm.model_copy(update={"num_predict": self.MAX_OUTPUT_TOKENS})

    async def rewrite(self, question: str, history: list[BaseMessage]) -> str:
        transcript = self._transcript(history)
        if not transcript or not self.REFERENCE_WORDS.search(question):
            return question

        response = await self._llm.ainvoke([
            SystemMessage(content=self.INSTRUCTIONS),
            HumanMessage(content=f"Conversation:\n{transcript}\n\nLatest message: {question}\n\nStandalone message:"),
        ])
        return self._clean(response.text, question)

    def _transcript(self, history: list[BaseMessage]) -> str:
        lines = []
        for message in history[-self.MAX_HISTORY_MESSAGES:]:
            if message.type not in ("human", "ai") or not message.text.strip():
                continue
            speaker = "User" if message.type == "human" else "Assistant"
            lines.append(f"{speaker}: {message.text.strip()[:self.MAX_MESSAGE_CHARS]}")
        return "\n".join(lines)

    def _clean(self, rewritten: str, question: str) -> str:
        candidate = rewritten.strip().strip('"').strip()
        if candidate.lower().startswith("standalone message:"):
            candidate = candidate.split(":", 1)[1].strip()
        if not candidate or "\n" in candidate or len(candidate) > max(300, len(question) * 4):
            return question
        return candidate

def _composite_session_id(session_id: str, mode: str) -> str:
    """
    scope each mode to its own redis history by folding mode into the session key
    e.g. 'abc123' + 'coding' -> 'abc123:coding'
    """
    return f"{session_id}:{mode}"

def get_tool_for_mode(mode: str, session_id: str) -> list:
    """
    each mode gets different tools 
    """
    search_documents = build_search_documents_tool(session_id)
    list_documents = build_list_documents_tool(session_id)
    summarize_document = build_summarize_document_tool(session_id)

    if mode == "coding":
        tools = [calculator, search, fetch_url, read_file, run_command, search_documents, list_documents, summarize_document]

    elif mode == "research":
        tools = [search, fetch_url, calculator, get_datetime, search_documents, list_documents, summarize_document]

    else:
        tools = [get_weather, search, fetch_url, calculator, get_datetime, read_file, run_command, search_documents, list_documents, summarize_document]

    return [_with_short_description(tool) for tool in tools]


def _with_short_description(tool: BaseTool) -> BaseTool:
    return tool.model_copy(update={"description": TOOL_DESCRIPTIONS.get(tool.name, tool.description)})


def get_prompt_for_mode(mode:str) -> str:
    """
    each mode gets its own personality 

    use different prompts for thinking
    """

    if mode == 'coding':
        prompt = CODING_PROMPT
    elif mode == 'research':
        prompt = RESEARCH_PROMPT
    else:
        prompt = SYSTEM_PROMPT

    return prompt


def build_memory_from_redis(session_id:str) -> RedisChatMessageHistory:
    """
    we use langchain_community.chat_message_histories.RedisChatMessageHistory to build memory from redis for given session_id
    so we can pass it to agent
    and we pass session_id, redis_client, ttl, key_prefix to RedisChatMessageHistory to build memory from redis
    """
    memory = RedisChatMessageHistory(
        session_id=session_id,
        url=settings.redis_url,
        ttl=settings.redis_ttl,
        key_prefix="kingslanding:"   
    )
    return memory


def clear_history(session_id: str, mode: str= "general"):
    """
    clear the history from redis for given session_id
    """
    try:
        clear_history_redis(_composite_session_id(session_id, mode))
    except Exception as e:
        print(f"error clearing history from redis: {e}")


def get_chat_history(session_id: str, mode: str = "general") -> list[dict]:
    """
    load existing messages for a session_id+mode pair, so the frontend can
    rehydrate a mode's chat when the user switches back to it
    """
    memory = build_memory_from_redis(_composite_session_id(session_id, mode))
    return [
        {"role": "user" if m.type == "human" else "ai", "text": m.content} for m in memory.messages
    ]

def list_sessions() -> list[dict]:
    """ 
    scan redis for all kingslanding: keys and turn them into a flat list of
    {session_id, mode, label} for the sidebar's Recents list

    keys() blocks the server, preventing it from satisfying other client requests. By contrast, 
    SCAN only returns a few results at a time, allowing the server to stay responsive to all clients.
    """

    sessions = []
    key_prefix = "kingslanding:"

    for key in redis_client.scan_iter(match=f"{key_prefix}*"):
        key_decode = key.decode() if isinstance(key, bytes) else key
        composite = key_decode[len(key_prefix):]  # "kingslanding:abc123:coding" -> "abc123:coding"

        if ":" not in composite:
            continue  # skip legacy keys

        session_id, mode = composite.rsplit(":", 1)
        if not session_id:
            continue

        memory = build_memory_from_redis(composite)
        messages = memory.messages
        if not messages:
            continue

        first_human = next((m.content for m in messages if m.type == 'human'), "New Chat")
        label = (first_human[:10] + "...") if len(first_human) > 10 else first_human

        sessions.append({
            "session_id": session_id,
            "mode": mode,
            "label": label,
        })

    return sessions



async def generate_reply(question: str,  session_id: str, mode: str = 'general') -> dict:
    """
    we send the request question user send from frontend 

    together with the prompt + reply from tools called

     then return reply back to user 
    """

    llm = _require_llm()

    tools= get_tool_for_mode(mode=mode, session_id=session_id)

    # build agent with right tools, instructioins and pass llm
    agent = _build_agent(llm, tools, mode)

    # build memory from redis for given session_id
    # This automatically writes to and reads from redis!
    memory = build_memory_from_redis(_composite_session_id(session_id, mode))
    loop = asyncio.get_running_loop()
    thread_pool = app_state.get('thread_pool')
    run_id = uuid.uuid4().hex
    approvals = CommandApprovalService.from_app_state()

    # Run with question using async execution
    try:
        history: list[BaseMessage] = await loop.run_in_executor(thread_pool, lambda: memory.messages)
        recent_history = _recent_history(history)
        standalone_question = await FollowUpRewriter(llm).rewrite(question, recent_history)
        if standalone_question != question:
            print(f"follow-up rewrite [{_composite_session_id(session_id, mode)}]: {question!r} -> {standalone_question!r}")
        # executor runs the agent 
        result = await agent.ainvoke(
            {"messages": [*recent_history, HumanMessage(content=standalone_question)]},
            config=_run_config(run_id),
        )
        return await approvals.complete_or_pause(result, run_id, session_id, mode, question, memory)
    except (httpx.HTTPError, ollama.ResponseError, ConnectionError) as e:
        await approvals.discard(run_id)
        logger.exception("LLM backend (Ollama) request failed")
        raise HTTPException(status_code=503, detail="The LLM backend (Ollama) is unavailable. Please try again later.") from e
    except RedisError as e:
        await approvals.discard(run_id)
        logger.exception("chat history store (Redis) request failed")
        raise HTTPException(status_code=503, detail="The chat history store (Redis) is unavailable. Please try again later.") from e
    except Exception as e:
        await approvals.discard(run_id)
        logger.exception("agent failed to generate a reply")
        raise HTTPException(status_code=500, detail="The agent failed to generate a reply.") from e


def _require_llm():
    llm = app_state.get('llm')
    if llm is None:
        raise HTTPException(status_code=503, detail="LLM is not initialized. The server has not finished starting up.")
    return llm


def _build_agent(llm, tools: list[BaseTool], mode: str):
    return create_agent(
        model=llm,
        tools=tools,
        system_prompt=get_prompt_for_mode(mode=mode),
        middleware=[
            ModelCallLimitMiddleware(run_limit=MAX_MODEL_CALLS, exit_behavior="end"),
            HumanInTheLoopMiddleware(interrupt_on={
                "run_command": {"allowed_decisions": ["approve", "reject"], "description": "Run this command in the sandbox?"},
            }),
        ],
        checkpointer=app_state.get('checkpointer'),
    )


def _run_config(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}}


@dataclass(frozen=True)
class PendingApproval:
    run_id: str
    session_id: str
    mode: str
    question: str
    commands: tuple[str, ...]
    tool_call_ids: tuple[str, ...]
    created_at: float


class PendingApprovalStore:
    TTL_SECONDS = 15 * 60
    MAX_PENDING = 100

    def __init__(self):
        self._pending: dict[str, PendingApproval] = {}

    def add(self, approval: PendingApproval) -> list[str]:
        dropped = self.expire()
        while len(self._pending) >= self.MAX_PENDING:
            oldest = min(self._pending.values(), key=lambda item: item.created_at)
            dropped.append(self._pending.pop(oldest.run_id).run_id)
        self._pending[approval.run_id] = approval
        return dropped

    def pop(self, run_id: str, session_id: str, mode: str) -> PendingApproval | None:
        approval = self._pending.get(run_id)
        if approval is None or approval.session_id != session_id or approval.mode != mode:
            return None
        if time.monotonic() - approval.created_at > self.TTL_SECONDS:
            self._pending.pop(run_id)
            return None
        return self._pending.pop(run_id)

    def expire(self) -> list[str]:
        now = time.monotonic()
        expired = [run_id for run_id, item in self._pending.items() if now - item.created_at > self.TTL_SECONDS]
        for run_id in expired:
            self._pending.pop(run_id)
        return expired


class CommandApprovalService:
    def __init__(self, store: PendingApprovalStore, checkpointer: BaseCheckpointSaver):
        self._store = store
        self._checkpointer = checkpointer

    @classmethod
    def from_app_state(cls) -> "CommandApprovalService":
        store = app_state.get('pending_approvals')
        checkpointer = app_state.get('checkpointer')
        if store is None or checkpointer is None:
            raise HTTPException(status_code=503, detail="The agent is not ready yet. The server has not finished starting up.")
        return cls(store, checkpointer)

    async def complete_or_pause(
        self,
        result: dict,
        run_id: str,
        session_id: str,
        mode: str,
        question: str,
        memory: RedisChatMessageHistory,
        decided_tool_call_ids: tuple[str, ...] = (),
    ) -> dict:
        command_result = _command_result(result["messages"], decided_tool_call_ids)
        interrupts = result.get("__interrupt__") or []
        if interrupts:
            approval = self._pending_from(interrupts, result["messages"], run_id, session_id, mode, question)
            for dropped_run_id in self._store.add(approval):
                await self.discard(dropped_run_id)
            return {
                "message": "I'd like to run this command in the sandbox. Approve or deny it.",
                "pending_command": {"id": run_id, "command": "\n".join(approval.commands)},
                "command_result": command_result,
            }

        answer = _final_answer(result["messages"])
        await asyncio.get_running_loop().run_in_executor(
            app_state.get('thread_pool'),
            partial(memory.add_messages, [HumanMessage(content=question), AIMessage(content=answer)]),
        )
        await self.discard(run_id)
        return {"message": answer, "pending_command": None, "command_result": command_result}

    async def resume(self, session_id: str, mode: str, run_id: str, decision: Literal["approve", "deny"]) -> dict:
        for expired_run_id in self._store.expire():
            await self.discard(expired_run_id)
        approval = self._store.pop(run_id, session_id, mode)
        if approval is None:
            raise HTTPException(status_code=404, detail="No pending command with this id. It may have expired or already been answered.")

        memory = build_memory_from_redis(_composite_session_id(session_id, mode))
        print(f"command {decision} [{_composite_session_id(session_id, mode)}]: {list(approval.commands)!r}")

        if decision == "deny":
            return await self._deny(approval, memory)

        llm = _require_llm()
        agent = _build_agent(llm, get_tool_for_mode(mode=mode, session_id=session_id), mode)
        decisions = [{"type": "approve"} for _ in approval.tool_call_ids]

        async with _agent_errors(self, run_id):
            result = await agent.ainvoke(Command(resume={"decisions": decisions}), config=_run_config(run_id))
            return await self.complete_or_pause(
                result, run_id, session_id, mode, approval.question, memory, decided_tool_call_ids=approval.tool_call_ids,
            )

    async def discard(self, run_id: str) -> None:
        await self._checkpointer.adelete_thread(run_id)

    async def _deny(self, approval: PendingApproval, memory: RedisChatMessageHistory) -> dict:
        commands = ", ".join(f"`{command}`" for command in approval.commands) or "the command"
        answer = COMMAND_DENIED_REPLY.format(commands=commands)
        await self.discard(approval.run_id)
        async with _agent_errors(self, approval.run_id):
            await asyncio.get_running_loop().run_in_executor(
                app_state.get('thread_pool'),
                partial(memory.add_messages, [HumanMessage(content=approval.question), AIMessage(content=answer)]),
            )
        return {"message": answer, "pending_command": None, "command_result": None}

    def _pending_from(
        self, interrupts: list, messages: list[BaseMessage], run_id: str, session_id: str, mode: str, question: str,
    ) -> PendingApproval:
        action_requests = [action for item in interrupts for action in item.value.get("action_requests", [])]
        last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage) and m.tool_calls), None)
        tool_call_ids = tuple(
            call["id"] for call in (last_ai.tool_calls if last_ai else []) if call["name"] == "run_command"
        )
        return PendingApproval(
            run_id=run_id,
            session_id=session_id,
            mode=mode,
            question=question,
            commands=tuple(str(action.get("args", {}).get("command", "")) for action in action_requests),
            tool_call_ids=tool_call_ids,
            created_at=time.monotonic(),
        )


@asynccontextmanager
async def _agent_errors(approvals: CommandApprovalService, run_id: str):
    try:
        yield
    except HTTPException:
        raise
    except (httpx.HTTPError, ollama.ResponseError, ConnectionError) as e:
        await approvals.discard(run_id)
        logger.exception("LLM backend (Ollama) request failed")
        raise HTTPException(status_code=503, detail="The LLM backend (Ollama) is unavailable. Please try again later.") from e
    except RedisError as e:
        await approvals.discard(run_id)
        logger.exception("chat history store (Redis) request failed")
        raise HTTPException(status_code=503, detail="The chat history store (Redis) is unavailable. Please try again later.") from e
    except Exception as e:
        await approvals.discard(run_id)
        logger.exception("agent failed to resume after a command decision")
        raise HTTPException(status_code=500, detail="The agent failed to generate a reply.") from e


def _command_result(messages: list[BaseMessage], tool_call_ids: tuple[str, ...]) -> dict | None:
    if not tool_call_ids:
        return None
    for message in reversed(messages):
        if isinstance(message, ToolMessage) and message.tool_call_id in tool_call_ids:
            if isinstance(message.artifact, dict):
                return message.artifact
            return {"command": None, "exit_code": None, "output": message.text, "rejected": True, "timed_out": False, "truncated": False}
    return None


def _recent_history(history: list[BaseMessage]) -> list[BaseMessage]:
    return trim_messages(
        history[-MAX_HISTORY_MESSAGES:],
        max_tokens=MAX_HISTORY_TOKENS,
        token_counter="approximate",
        strategy="last",
        start_on="human",
    )


def _final_answer(messages: list[BaseMessage]) -> str:
    if messages and isinstance(messages[-1], ToolMessage) and messages[-1].text.strip():
        return messages[-1].text.strip()
    for message in reversed(messages):
        if isinstance(message, AIMessage) and not message.tool_calls and message.text.strip():
            return message.text.strip()
    return "I couldn't finish answering within my step limit. Please try asking in a simpler or more specific way."

