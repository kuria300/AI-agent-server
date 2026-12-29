# read_file, calculator, search_news, get_weather
# docstrings are important to ai agents eg langchain
import os
import ast
import asyncio
import inspect
import ipaddress
import socket
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import httpx
import requests
from langchain.tools import tool
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool, StructuredTool
from sympy import sympify, N, SympifyError, sin, cos, tan, sqrt, log, exp, pi, E
from ddgs import DDGS
from app.services.vector_service import search_document as vector_search, list_documents as vector_list_documents, get_document_text, find_document_names
from app.config import settings
from app.db import get_session_factory
from app.state import app_state


@tool
def read_file(filepath: str)-> str:
    """
    Read the contents of a single text file from the local filesystem and return
    its full content along with the file path and line count.

    USE THIS WHEN:
    - The user wants you to read, review, analyze, explain, debug, or fix code
      or text that lives in a specific file on disk.
    - The user gives you a file path directly, or refers to "this file",
      "the file at ...", or a filename they've already told you about.

    DO NOT USE THIS FOR:
    - Documents the user uploaded through the chat interface (PDFs, .txt, .docx,
      etc.) — those are handled by search_documents instead, not read_file.
    - Fetching content from a URL or the web — use search instead.

    INPUT FORMAT:
    A file path as a string, absolute or relative to the server's working
    directory. Only files inside the server's allowed folders (by default
    the app source folder and the uploads folder) can be read.
    Examples:
    - 'app/services/agent.py'
    - '/app/app/services/agent.py'

    LIMITS:
    - Only works on files under 1MB. Larger files will be rejected — ask the
      user to paste the specific section they need help with instead.
    - Only works on plain text files. Binary files (images, executables, etc.)
      will return an error instead of their raw bytes.

    RETURNS:
    A string containing the file path, total line count, and the full file
    content — or a clear error message if the file doesn't exist, isn't
    readable, is a directory, is too large, or isn't valid text.
    """

    try:
        resolved_path = _resolve_readable_path(filepath)
        if resolved_path is None:
            allowed = ", ".join(settings.read_file_allowed_dirs)
            return f"Access denied: '{filepath}' is outside the folders this tool may read ({allowed})"
        filepath = str(resolved_path)

        # check file exists
        if not os.path.exists(filepath):
            return f"File not found: '{filepath}'"

        # check it is a file not a folder
        if not os.path.isfile(filepath):
            return f"'{filepath}' is a directory, not a file"

        # limit size — dont dump huge files into LLM context
        size_mb = os.path.getsize(filepath) / 1024 / 1024
        if size_mb > 1:
            return (f"File too large.Please paste the specific section you need help with.")

        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()

        line_count = content.count("\n") + 1 # count lines + 1

        return (
            f"File: {filepath}\n"
            f"Lines: {line_count}\n"
            f"{content}"
        )
    except PermissionError:
        return f"Permission denied reading '{filepath}'"
    except UnicodeDecodeError:
        return f"Cannot read '{filepath}' — file appears to be binary not text"
    except Exception as e:
        return f"File read error: {str(e)}"



def _resolve_readable_path(filepath: str) -> Path | None:
    candidate = Path(filepath).expanduser().resolve()
    if candidate.name.startswith(".env"):
        return None
    for allowed_dir in settings.read_file_allowed_dirs:
        if candidate.is_relative_to(Path(allowed_dir).resolve()):
            return candidate
    return None


async def search_documents(query: str, session_id: str) -> str:
    """
       Search content the user has uploaded through the chat (PDFs, .txt, .docx,
    and similar documents) and the shared knowledge base (official docs for
    Python, FastAPI, Django, React, PostgreSQL, Docker, Kubernetes, JavaScript,
    plus Wikipedia articles and arXiv AI/ML paper abstracts) using semantic
    vector search, and return the most relevant matching chunks of text.

    USE THIS WHEN:
    - The user asks a question about a document they uploaded.
    - The user just uploaded a document and you need to describe what it is
      or what it contains.
    - The user refers to "the file I uploaded", "the document", "this PDF",
      or similar, without pasting the content themselves.
    - The user asks a technical question that the official docs in the
      knowledge base can answer (e.g. a FastAPI, Django, React or Docker
      feature), so you can ground your answer in the real documentation.

    DO NOT USE THIS FOR:
    - Files on the local filesystem the user gives you a path to — use
      read_file instead.
    - General web knowledge or current events — use search instead.

    HOW TO WRITE THE QUERY:
    - Write your own query in your own words, based on what the user actually
      asked. Never copy any example text from this description verbatim —
      the examples below are illustrations of the STYLE of query to write,
      not literal text to reuse.
    - Keep it short and specific to the user's actual question.
    Examples of GOOD queries (write something like these, tailored to the
    real conversation, never copy them word-for-word):
    - "pricing and cost breakdown"
    - "key findings and conclusions"
    - "steps to set up the project"
    - "summarize the contents"

    IF THE USER UPLOADED A DOCUMENT WITHOUT ASKING A SPECIFIC QUESTION:
    - Do not invent a narrow or oddly specific question.
    - Instead, search broadly — something like "summary", "overview", "main
      topic", or "what is this document about" — so you can describe what
      the document is and what it generally contains in your answer.

    AVOID REPEATED CALLS:
    - Do not call this tool more than once with the same or a near-identical
      query. If a call already returned relevant results, use them to write
      your answer instead of searching again.
    - If a search genuinely returns nothing useful, try ONE reformulated
      query — do not repeat the exact same input.

    RETURNS:
    A string with the most relevant chunks of text found in the user's
    uploaded documents and the knowledge base, each labeled with its source
    filename and a rough match score — or a message saying nothing relevant
    was found.

    """
    try:
        session_factory = get_session_factory()
        
        # Open the database session safely
        async with session_factory() as db:
            # Call your vector search and pass the db session
            return await vector_search(
                query=query,
                session_id=session_id,
                db=db
            )
    except Exception as e:
        return f"error {str(e)}"


def build_search_documents_tool(session_id: str) -> BaseTool:
    async def search_documents_for_session(query: str) -> str:
        return await search_documents(query=query, session_id=session_id)

    return StructuredTool.from_function(
        coroutine=search_documents_for_session,
        name="search_documents",
        description=inspect.getdoc(search_documents) or "",
    )



_CALCULATOR_FUNCTIONS = {"sin", "cos", "tan", "sqrt", "log", "ln", "exp"}
_CALCULATOR_CONSTANTS = {"pi", "E", "e"}
_CALCULATOR_MAX_EXPONENT = 1000


def _validate_math_expression(expression: str) -> None:
    tree = ast.parse(expression.replace("^", "**"), mode="eval")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Load, ast.operator, ast.unaryop, ast.UnaryOp)):
            continue
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Pow):
                _validate_exponent(node.right)
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _CALCULATOR_FUNCTIONS and not node.keywords:
            continue
        if isinstance(node, ast.Name) and node.id in _CALCULATOR_FUNCTIONS | _CALCULATOR_CONSTANTS:
            continue
        raise ValueError(f"Unsupported element in expression: {ast.dump(node)[:60]}")


def _validate_exponent(exponent: ast.expr) -> None:
    if any(isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow) for n in ast.walk(exponent)):
        raise ValueError("Nested powers like a ** b ** c are not supported.")
    for n in ast.walk(exponent):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and abs(n.value) > _CALCULATOR_MAX_EXPONENT:
            raise ValueError(f"Exponent too large (max {_CALCULATOR_MAX_EXPONENT}).")


# we change to base 10 if one arg passed log(100)
def _log_base_10_default(value, base=10):
    return log(value, base)


def _format_number(result) -> str:
    if result.is_real and result.is_finite:
        as_float = float(result)
        if as_float.is_integer() and abs(as_float) < 1e15:
            return str(int(as_float))
        return f"{as_float:.10g}"
    return str(result)


@tool
def calculator(expression: str) -> str:
    """
        Evaluate a mathematical expression and return the numeric result.

    USE THIS WHEN:
    - The user asks any math question — arithmetic, algebra-style expressions,
      trigonometry, roots, logs, exponents, or constants like pi.
    - The user wants you to compute, calculate, or check a numeric result,
      rather than just explain a math concept in words.

    DO NOT USE THIS FOR:
    - Purely conceptual math questions with no expression to evaluate (e.g.
      "explain what a derivative is") — answer those directly instead.

    SUPPORTED OPERATIONS:
    - Basic arithmetic: +, -, *, /, ** (power)
    - Trig functions: sin, cos, tan (radians)
    - Other functions: sqrt, log, exp
    - Constants: pi, E

    IMPORTANT LOG BEHAVIOR:
    - log(x) with ONE argument defaults to base 10, e.g. log(100) = 2
    - For natural log (base e), use ln(x) or pass e explicitly: log(x, e)
    - For a custom base, pass it as the second argument: log(8, 2)

    INPUT FORMAT:
    A single math expression as a plain string, using standard notation.
    Examples:
    - '10 * 5 + 3'
    - 'sqrt(16) + 5'
    - 'log(100, 10)'
    - 'sin(pi / 2)'
    - '2 ** 10'

    RETURNS:
    A string with the computed result, e.g. 'Result: 53' — or a clear error
    message if the expression has invalid syntax or can't be evaluated.
    """
    try:
        _validate_math_expression(expression)

        local_dict = {
            "sin": sin, "cos": cos, "tan": tan,
            "sqrt": sqrt, "log": _log_base_10_default, "ln": log, "exp": exp,
            "pi": pi, "E": E, "e": E
        }

        # parse the expresssion to format understood log(100) -> sympy.log(Integer(100))
        expr = sympify(expression, locals=local_dict)

        result = N(expr)

        return f"Result: {_format_number(result)}"

    except (SympifyError, SyntaxError):
        return "Error: Invalid math expression. Check syntax."
    except ValueError as e:
        return f"Error: {str(e)}"
    except Exception as e:
        return f"Error: {str(e)}"

@tool
def search(query: str, timelimit: str= "m")-> str:
    """
    Search the general web using DuckDuckGo and return a summary of the most
    relevant recent results.

    USE THIS WHEN:
    - The user asks about general topics, technical documentation, tutorials,
      or articles you don't already know confidently.
    - The user wants websites, tools, or deeper research beyond recent headlines.
    - The user asks about current events, breaking news, or "what's happening"
      right now.
    - The user needs the latest updates in fields like:
      Technology (AI, software, hardware, tech news),
      Medicine (new treatments, drug approvals, health studies),
      Law (new regulations, court rulings, legal tech),
      or general news.
    - The user explicitly asks for "recent", "latest", or a specific
      current year's information.
    - The user wants to brainstorm a new idea and would benefit from real
      current material, examples, or real-world pros and cons.

    DO NOT USE THIS FOR:
    - Content the user already uploaded — use search_documents instead.
    - Simple math — use calculator instead.
    - Weather — use get_weather instead.
    - Anything you already know confidently and doesn't need current data —
      just answer directly.

    TIMELIMIT OPTIONS (second argument, optional):
    - 'd' — restrict results to the past day
    - 'w' — restrict results to the past week
    - 'm' — restrict results to the past month (default)
    - 'y' — restrict results to the past year
    - None — no time restriction, search all time

    INPUT FORMAT:
    A concise, specific search query describing the topic and any relevant
    context (do not pass a full sentence/question — pass keywords/phrases).
    Examples:
    - "AI developments in healthcare 2026"
    - "New FDA drug approvals June 2026"
    - "Recent legal changes for AI in Europe"
    - "Latest news on quantum computing"

    RETURNS:
    A string summarizing the top matching articles — titles, short excerpts,
    and source URLs — or a message saying no results were found.
    """

    try:
        results=[]

        with DDGS() as ddgs:
            web_results= ddgs.text(query, max_results=5, timelimit=timelimit) or []

            for item in web_results:
                results.append(
                    f"• {item.get('title')}\n"
                    f"  {item.get('body', '')[:200]}...\n"
                    f"  URL: {item.get('href', '')}"
                )
        if not results:
            return f"No web results found for '{query}'"
        # print on new line skip a blank line 
        return f"Web results for '{query}' (timelimit={timelimit}):\n\n" + "\n\n".join(results)

    except ImportError:
        return "ddgs search package not available"
    except Exception as e:
        return f"Search error: {str(e)}"

@tool
def get_weather(city: str)-> str:
    """
    Fetch current, real-time weather conditions for a specified location.

    USE THIS WHEN:
    - The user asks about the current weather, temperature, or conditions
      in any city or location.
    - The user asks something like "what's it like in ___ right now" or
      "do I need an umbrella in ___".

    DO NOT USE THIS FOR:
    - Historical weather data or long-range forecasts — this tool only
      returns current conditions.
    - General climate questions not tied to a specific place right now.

    LOCATION INPUT FORMAT:
    - City name alone: 'London', 'Nairobi'
    - City name with country code: 'Paris, FR'
    - City name with state and country code (USA locations only): 'Austin, TX, US'

    NOTE: State codes are only supported for locations inside the USA. Do
    not include a state code for cities in other countries.

    RETURNS:
    A string containing the location's country, general weather condition,
    a short description, temperature in °C, humidity percentage, wind speed,
    and visibility — or a clear error message if the city can't be found,
    the request times out, or there's no internet connection.
    """
    try:
        from app.config import settings

        api_key=settings.weather_api_key
        if not api_key:
            return "Weather service is not configured: WEATHER_API_KEY is missing, so current weather can't be fetched."

        url =f"https://api.openweathermap.org/data/2.5/weather?q={city}&appid={api_key}&units=metric"

        response = requests.get(url=url, timeout=5)
        data= response.json()

        if response.status_code != 200:
            return F"couldn't find weather for {city}- please check if city exists: {data.get('message', 'unknown error')}"

        temp = data["main"]["temp"]
        humidity= data["main"]["humidity"]
        main = data["weather"][0]["main"]
        description = data['weather'][0]["description"]
        wind_speed = data["wind"]["speed"]
        visibility = data['visibility']
        country= data["sys"]["country"]

        return (
            f"weather in {city} : {country}:\n"
            f"main: its {main}"
            F"description: {description}"
            f"Temperature:{temp}°C \n"
            f"Condition:{description}\n"
            f"Humidity:{humidity}%\n"
            f"Wind speed:{wind_speed} m/s"
            f"visibility: {visibility}"
        )
    except requests.Timeout:
        return "please try again, Timeout"
    except requests.ConnectionError:
        return "No internet connection, can't fetch weather, please try again"
    except Exception as e:
        return f"get waether error: {str(e)}"


_FETCH_MAX_BYTES = 2 * 1024 * 1024
_FETCH_MAX_CHARS = 4000
_FETCH_MAX_REDIRECTS = 3
_FETCH_USER_AGENT = "KingsLandingAgent/1.0"
_SUMMARY_SOURCE_MAX_CHARS = settings.ollama_num_ctx * 2


async def list_documents(session_id: str) -> str:
    """
    List the documents that search_documents and summarize_document can use:
    files the user uploaded in this chat, and the sources in the shared
    knowledge base.

    USE THIS WHEN:
    - The user asks what files they uploaded, what documents you have, or
      what you can search.
    - You need the exact filename before calling summarize_document.

    DO NOT USE THIS FOR:
    - Answering questions about a document's content — use search_documents.

    INPUT: none.

    RETURNS:
    The user's uploaded filenames with their chunk counts, and the knowledge
    base grouped by source with the number of files in each.
    """
    try:
        async with get_session_factory()() as db:
            documents = await vector_list_documents(db=db, session_id=session_id)
    except Exception as e:
        return f"error listing documents: {str(e)}"

    lines = ["Uploaded in this chat:"]
    if documents["session"]:
        lines += [f"- {filename} ({chunks} chunks)" for filename, chunks in documents["session"][:50]]
        if len(documents["session"]) > 50:
            lines.append(f"- ...and {len(documents['session']) - 50} more")
    else:
        lines.append("- (none)")

    sources: dict[str, int] = {}
    for filename, _ in documents["knowledge_base"]:
        source = filename.split("/", 1)[0] if "/" in filename else "other"
        sources[source] = sources.get(source, 0) + 1

    lines.append("")
    lines.append("Shared knowledge base:")
    if sources:
        lines += [f"- {source}: {count} files" for source, count in sorted(sources.items())]
    else:
        lines.append("- (empty)")
    return "\n".join(lines)


async def summarize_document(filename: str, session_id: str, focus: str = "") -> str:
    """
    Summarize one whole document the user uploaded, or one file from the
    knowledge base, by its filename.

    USE THIS WHEN:
    - The user asks to summarize, explain, or give an overview of a specific
      uploaded file or document.
    - The user asks "what does this document entail" or "what is this file
      about" about one specific file.

    DO NOT USE THIS FOR:
    - Finding an answer to a specific question across many documents — use
      search_documents instead.

    INPUT:
    - filename: the document's filename, or part of it (e.g. 'notes.txt' or
      'fastapi/tutorial/first-steps.md'). Call list_documents if unsure.
    - focus: optional, what the user wants the summary to concentrate on.

    RETURNS:
    A short summary of the document — or a message listing close filename
    matches if the name was not found exactly.
    """
    try:
        async with get_session_factory()() as db:
            text = await get_document_text(db=db, session_id=session_id, filename=filename)
            if text is None:
                matches = await find_document_names(db=db, session_id=session_id, name=filename)
                if len(matches) == 1:
                    filename = matches[0]
                    text = await get_document_text(db=db, session_id=session_id, filename=filename)
                elif matches:
                    return f"Several documents match '{filename}': " + ", ".join(matches) + ". Ask which one, or call again with the exact filename."
    except Exception as e:
        return f"error loading document: {str(e)}"

    if not text:
        return f"No document named '{filename}' was found. Call list_documents to see available filenames."

    llm = app_state.get("llm")
    if llm is None:
        return "error: the language model is not initialized"

    truncated = len(text) > _SUMMARY_SOURCE_MAX_CHARS
    source_text = text[:_SUMMARY_SOURCE_MAX_CHARS]
    instructions = "Summarize the document below in clear, simple language: its purpose, the main points, and any important steps, values, or conclusions. Use short bullet points."
    if focus:
        instructions += f" Concentrate on: {focus}."

    try:
        response = await llm.ainvoke([
            SystemMessage(content=instructions),
            HumanMessage(content=f"Document: {filename}\n\n{source_text}"),
        ])
    except (httpx.HTTPError, ConnectionError) as e:
        return f"error summarizing document: {str(e)}"

    note = f"\n\n(Summary covers the first {_SUMMARY_SOURCE_MAX_CHARS} of {len(text)} characters.)" if truncated else ""
    return f"Summary of {filename}:\n{response.content}{note}"


class _ReadableTextParser(HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript", "svg", "head", "nav", "footer", "form"}
    _BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "pre", "section", "article"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.title = ""
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self._in_title = True
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
        elif tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        lines = (" ".join(line.split()) for line in "".join(self.parts).splitlines())
        return "\n".join(line for line in lines if line)


async def _ensure_public_host(hostname: str) -> None:
    infos = await asyncio.get_running_loop().getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise ValueError(f"'{hostname}' resolves to a private or local address, which is not allowed")


@tool
async def fetch_url(url: str) -> str:
    """
    Download a public web page and return its readable text.

    USE THIS WHEN:
    - The user gives you a link and asks what it says, or to summarize or
      explain it.
    - A search result looks relevant and you need the full page content,
      not just the short snippet.

    DO NOT USE THIS FOR:
    - Finding pages in the first place — use search first.
    - Uploaded documents — use search_documents or summarize_document.

    INPUT:
    A full http or https URL, e.g. 'https://fastapi.tiangolo.com/tutorial/'.

    RETURNS:
    The page title and up to the first 4000 characters of its text — or an
    error message if the page can't be fetched.
    """
    try:
        current_url = url
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, headers={"User-Agent": _FETCH_USER_AGENT}) as client:
            for _ in range(_FETCH_MAX_REDIRECTS + 1):
                parsed = urlparse(current_url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    return f"error: '{current_url}' is not a valid http(s) URL"
                await _ensure_public_host(parsed.hostname)

                async with client.stream("GET", current_url) as response:
                    if response.is_redirect and "location" in response.headers:
                        current_url = urljoin(current_url, response.headers["location"])
                        continue
                    if response.status_code >= 400:
                        return f"error: {current_url} returned HTTP {response.status_code}"
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) >= _FETCH_MAX_BYTES:
                            break
                    content_type = response.headers.get("content-type", "")
                    encoding = response.encoding or "utf-8"
                    break
            else:
                return f"error: too many redirects for {url}"
    except ValueError as e:
        return f"error: {str(e)}"
    except (httpx.HTTPError, socket.gaierror) as e:
        return f"error fetching {url}: {str(e)}"

    raw_text = bytes(body).decode(encoding, errors="replace")
    if "html" in content_type:
        parser = _ReadableTextParser()
        parser.feed(raw_text)
        title, page_text = parser.title.strip(), parser.text()
    elif content_type.startswith("text/") or "json" in content_type:
        title, page_text = "", raw_text
    else:
        return f"error: {current_url} is '{content_type}', not a text page"

    truncated = len(page_text) > _FETCH_MAX_CHARS
    header = f"URL: {current_url}\n" + (f"Title: {title}\n" if title else "")
    return header + "\n" + page_text[:_FETCH_MAX_CHARS] + ("\n\n(truncated)" if truncated else "")


@tool
def get_datetime(timezone: str = "UTC") -> str:
    """
    Get the current date, time and weekday.

    USE THIS WHEN:
    - The user asks what day, date or time it is, or how long until a date.
    - You need today's date to judge whether information is recent.

    INPUT:
    An IANA timezone name (optional, default 'UTC'), e.g. 'Africa/Nairobi',
    'Europe/London', 'America/New_York'.

    RETURNS:
    The current date and time in that timezone.
    """
    try:
        now = datetime.now(ZoneInfo(timezone))
    except (ZoneInfoNotFoundError, ValueError):
        return f"Unknown timezone '{timezone}'. Use an IANA name like 'Africa/Nairobi' or 'UTC'."
    return f"{now:%A, %d %B %Y, %H:%M:%S} ({timezone}, UTC offset {now:%z})"


def _bind_session_tool(function, session_id: str, return_direct: bool = False) -> BaseTool:
    parameters = [p for p in inspect.signature(function).parameters.values() if p.name != "session_id"]

    async def bound(**kwargs):
        return await function(session_id=session_id, **kwargs)

    bound.__signature__ = inspect.Signature(parameters, return_annotation=str)
    bound.__annotations__ = {p.name: p.annotation for p in parameters} | {"return": str}
    bound.__name__ = function.__name__
    return StructuredTool.from_function(
        coroutine=bound,
        name=function.__name__,
        description=inspect.getdoc(function) or "",
        return_direct=return_direct,
    )


def build_list_documents_tool(session_id: str) -> BaseTool:
    return _bind_session_tool(list_documents, session_id)


def build_summarize_document_tool(session_id: str) -> BaseTool:
    return _bind_session_tool(summarize_document, session_id, return_direct=True)


class SandboxRunnerClient:
    TIMEOUT_SECONDS = 40

    def __init__(self, base_url: str, token: str | None):
        self._base_url = base_url.rstrip("/")
        self._token = token

    async def run(self, command: str) -> dict:
        if not self._token:
            raise RuntimeError("SANDBOX_TOKEN is not configured")
        async with httpx.AsyncClient(timeout=self.TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{self._base_url}/run",
                json={"command": command},
                headers={"Authorization": f"Bearer {self._token}"},
            )
            response.raise_for_status()
            return response.json()


sandbox_client = SandboxRunnerClient(settings.sandbox_url, settings.sandbox_token)


@tool(response_format="content_and_artifact")
async def run_command(command: str) -> tuple[str, dict | None]:
    """
    Run one shell command inside an isolated sandbox container and return its output.

    The sandbox has no internet access, a 20 second time limit and an 8 KB output limit.
    Commands run in /workspace, the only writable folder. The user must approve every
    command before it runs, and may deny it.

    ALLOWED: ls, cat, head, tail, grep, find, wc, python, git status, git log, git diff, pip list.
    NOT ALLOWED: pipes, ;, &&, $, backticks, redirects (> <), backslashes, '..' in paths,
    absolute paths outside /workspace, find -exec/-delete.

    Input: the full command as one string, e.g. "ls -la" or "grep -n TODO notes.txt".
    """
    try:
        result = await sandbox_client.run(command)
    except (httpx.HTTPError, RuntimeError) as error:
        return f"The sandbox is unavailable, so the command was not run: {error}", None

    if result.get("rejected"):
        return f"The sandbox refused this command: {result.get('error')}. Do not retry it unchanged.", {
            "command": command,
            "exit_code": None,
            "output": result.get("error", ""),
            "rejected": True,
            "timed_out": False,
            "truncated": False,
        }

    notes = []
    if result.get("timed_out"):
        notes.append("the command was stopped after 20 seconds")
    if result.get("truncated"):
        notes.append("the output was cut to the first 8 KB")
    note_text = f" ({'; '.join(notes)})" if notes else ""
    content = f"Command: {command}\nExit code: {result.get('exit_code')}{note_text}\nOutput:\n{result.get('output') or '(no output)'}"
    return content, {
        "command": command,
        "exit_code": result.get("exit_code"),
        "output": result.get("output", ""),
        "rejected": False,
        "timed_out": bool(result.get("timed_out")),
        "truncated": bool(result.get("truncated")),
    }
