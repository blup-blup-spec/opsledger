"""The web app. Run: python -m uvicorn opsledger.web:app

Every browser session gets its own copy of the sample database. Two visitors can then
refund the same test order without disturbing each other. All of it is sample data.
"""
import logging
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.types import Message as ASGIMessage

from opsledger.agent import Conversation, cited
from opsledger.backends import FAULTS, Backends
from opsledger.basic_mode import NAME, WithBasicMode
from opsledger.config import Settings
from opsledger.db import DEMO_TODAY, ROOT, connect
from opsledger.executor import Result, confirm, decline, recover_interrupted, resolve
from opsledger.llm import LLM, LLMUnavailable
from opsledger.search import SECTIONS
from opsledger.seed import build

logger = logging.getLogger(__name__)
settings = Settings()
MAX_SESSIONS = 300
MAX_BODY_BYTES = 10_000
NEW_SESSIONS = 40, 600  # for one visitor: how many, in how many seconds
MAX_MESSAGES = 60  # for one session, to protect the free AI limit


model = WithBasicMode(None)


def model_list() -> dict[str, Any]:
    """The models for the button on the page, and the one in use."""
    names = Settings().models if connect_ai() else []
    current = model.last_model or (names or [NAME])[0]
    return {"names": names if current in names else [*names, current], "current": current}


def connect_ai() -> bool:
    """Connects to Groq as soon as a key exists, so a key saved later works without a restart."""
    if model.ai is None:
        try:
            model.ai = LLM(Settings())
            logger.warning("The AI is connected")
        except LLMUnavailable:
            return False
    return True


class Session:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.account_id = "A-01"
        self.chat: Conversation | None = None
        self.messages = 0
        self.chat_lock = threading.Lock()

    @contextmanager
    def database(self) -> Iterator[sqlite3.Connection]:
        """A connection for one request. SQLite itself keeps parallel clicks apart."""
        try:
            conn = connect(self.path, must_exist=True)
        except sqlite3.OperationalError:
            raise HTTPException(404, RESET) from None
        try:
            yield conn
        finally:
            conn.close()


RESET = "The demo data was reset by the server. Please start again."
sessions: dict[str, Session] = {}
visits: dict[str, deque[float]] = defaultdict(deque)
sessions_lock = threading.Lock()


def new_session() -> str:
    settings.session_dir.mkdir(parents=True, exist_ok=True)
    with sessions_lock:
        files = sorted(settings.session_dir.glob("*.db"), key=lambda p: p.stat().st_mtime)
        for old in files[:max(0, len(files) - MAX_SESSIONS + 1)]:
            sessions.pop(old.stem, None)
            try:
                old.unlink()
            except OSError:
                logger.info("Session file is still in use: %s", old.name)
        session_id = secrets.token_hex(16)
        session = Session(settings.session_dir / f"{session_id}.db")
        conn = build(session.path)
        with conn:  # kept in the file, so that a restart does not change the customer
            conn.execute("CREATE TABLE current_customer (account_id TEXT NOT NULL)")
            conn.execute("INSERT INTO current_customer VALUES (?)", (session.account_id,))
        conn.close()
        sessions[session_id] = session
    return session_id


def current_session(x_session: Annotated[str, Header(pattern=r"^[0-9a-f]{32}$")]) -> Session:
    with sessions_lock:
        if x_session not in sessions:
            path = settings.session_dir / f"{x_session}.db"
            if not path.exists():
                raise HTTPException(404, RESET)
            # The server was restarted. Find work that was cut off in the middle.
            session = Session(path)
            try:
                with session.database() as conn:
                    recover_interrupted(conn)
                    session.account_id = conn.execute("SELECT account_id FROM current_customer").fetchone()[0]
            except sqlite3.OperationalError:  # the file was made by an older version of the app
                raise HTTPException(404, RESET) from None
            sessions[x_session] = session
        return sessions[x_session]


CurrentSession = Annotated[Session, Depends(current_session)]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Body):
    account_id: str = Field(pattern=r"^A-\d{2}$")


class ChatMessage(Body):
    message: str = Field(min_length=1, max_length=1000)


class Click(Body):
    chaos: bool = False


class LimitBody:
    """Stops reading a request that is too large. It counts the bytes, because the stated length can be missing."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        size = 0

        async def limited() -> ASGIMessage:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > MAX_BODY_BYTES:
                raise HTTPException(413, "The request is too large.")
            return message

        await self.app(scope, limited, send)


app = FastAPI(title="OpsLedger", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(LimitBody)


@app.middleware("http")
async def security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    response = await call_next(request)
    # frame-ancestors: another site cannot load this page invisibly and trick someone into the approval click
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
def page() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "ai": connect_ai()}


@app.post("/api/sessions")
def create_session(request: Request) -> dict[str, str]:
    """Limited for each visitor, because sessions cost disk space and AI requests."""
    host = request.client.host if request.client else ""
    visitor = request.headers.get("x-forwarded-for", host).split(",")[0].strip()  # Vercel sets this header itself
    most, seconds = NEW_SESSIONS
    with sessions_lock:
        recent = visits[visitor]
        while recent and recent[0] < time.monotonic() - seconds:
            recent.popleft()
        if len(recent) >= most:
            raise HTTPException(429, "Too many new sessions. Please wait a few minutes.")
        recent.append(time.monotonic())
    return {"session": new_session()}


@app.get("/api/state")
def state(session: CurrentSession) -> dict[str, Any]:
    """Everything the page shows: customers, orders with refunds, and cases for a person."""
    with session.database() as conn:
        return {
            "today": DEMO_TODAY.isoformat(), "account_id": session.account_id, "chaos_orders": sorted(FAULTS),
            "models": model_list(),
            "accounts": rows(conn, "SELECT id, name, tier, region FROM accounts ORDER BY id"),
            "orders": rows(conn, """
                SELECT o.id, o.account_id, o.item, o.price_paise, o.ordered_on, s.status AS shipment, s.delivered_on,
                       r.status AS refund, r.amount_paise AS refund_paise
                FROM orders o JOIN shipments s ON s.order_id = o.id
                LEFT JOIN refunds r ON r.id = (SELECT MAX(id) FROM refunds WHERE order_id = o.id)
                ORDER BY o.id"""),
            "actions": actions(conn, "a.account_id = ? AND a.status <> 'outdated'", session.account_id),
            "cases": rows(conn, """
                SELECT e.id, e.order_id, e.action_id, e.note, COALESCE(a.status = 'needs_human', 0) AS can_resolve
                FROM escalations e LEFT JOIN actions a ON a.id = e.action_id
                WHERE e.status = 'open' ORDER BY e.id DESC"""),
        }


@app.get("/api/policies")
def policies() -> list[dict[str, str]]:
    """The sections that customers may read. Internal sections, such as the fraud policy, are left out."""
    return [section.for_customer() for section in SECTIONS.values() if not section.internal]


@app.post("/api/login")
def login(body: Login, session: CurrentSession) -> dict[str, str]:
    """The demo has no passwords. Choosing a customer plays the part of a login and starts a new chat."""
    with session.database() as conn:
        if not conn.execute("SELECT 1 FROM accounts WHERE id = ?", (body.account_id,)).fetchone():
            raise HTTPException(404, "Unknown customer.")
    with one_at_a_time(session):  # the customer cannot change while an answer is being written
        session.account_id, session.chat = body.account_id, None
        with session.database() as conn, conn:
            conn.execute("UPDATE current_customer SET account_id = ?", (body.account_id,))
    return {"account_id": body.account_id}


@app.post("/api/chat")
def chat(body: ChatMessage, session: CurrentSession) -> dict[str, Any]:
    with one_at_a_time(session):
        session.messages += 1
        if session.messages > MAX_MESSAGES:
            raise HTTPException(429, "This demo session has reached its message limit. Use Reset to start again.")
        with session.database() as conn:
            if session.chat is None:
                session.chat = Conversation(conn, session.account_id, model)
            session.chat.conn = conn
            turn = session.chat.send(body.message)
            approval = actions(conn, "a.id = ?", turn.action_id)[0] if turn.action_id else None
        return {"reply": turn.reply, "decision": turn.decision, "approval": approval, "trace": turn.trace,
                "input_tokens": turn.input_tokens, "output_tokens": turn.output_tokens}


@app.post("/api/actions/{action_id}/confirm")
def confirm_action(action_id: str, body: Click, session: CurrentSession) -> dict[str, Any]:
    """The approval click. The AI cannot reach this."""
    with session.database() as conn:
        return finish(conn, session, confirm(conn, session.account_id, action_id, Backends(conn, body.chaos)))


@app.post("/api/actions/{action_id}/decline")
def decline_action(action_id: str, session: CurrentSession) -> dict[str, Any]:
    with session.database() as conn:
        return finish(conn, session, decline(conn, session.account_id, action_id))


@app.post("/api/actions/{action_id}/resolve")
def resolve_action(action_id: str, body: Click, session: CurrentSession) -> dict[str, Any]:
    """Staff button. In a real shop this needs a staff login."""
    with session.database() as conn:
        return finish(conn, session, resolve(conn, action_id, Backends(conn, body.chaos)))


def finish(conn: sqlite3.Connection, session: Session, result: Result) -> dict[str, Any]:
    message = cited(result)
    owner = conn.execute("SELECT account_id FROM actions WHERE id = ?", (result.action_id,)).fetchone()
    # Staff can finish a case of another customer. That result does not belong in this chat.
    if session.chat and session.chat.history and owner and owner["account_id"] == session.chat.account_id \
            and session.chat.history[-1]["content"] != message:  # a double click adds it once
        session.chat.note_result(message)
    return {"status": result.status, "message": message, "action_id": result.action_id}


def actions(conn: sqlite3.Connection, condition: str, value: str) -> list[dict[str, Any]]:
    """The newest action for each order, with every call that was made for it."""
    found = rows(conn, f"""
        SELECT a.id, a.order_id, a.action, a.amount_paise, a.idempotency_key, a.status, o.item
        FROM actions a JOIN orders o ON o.id = a.order_id
        WHERE a.rowid IN (SELECT MAX(rowid) FROM actions GROUP BY order_id) AND {condition}
        ORDER BY a.rowid DESC""", value)  # noqa: S608 (condition is fixed text in this file)
    for action in found:
        action["steps"] = rows(
            conn, "SELECT step, attempt, result FROM events WHERE action_id = ? ORDER BY id", action["id"])
    return found


@contextmanager
def one_at_a_time(session: Session) -> Iterator[None]:
    if not session.chat_lock.acquire(blocking=False):
        raise HTTPException(409, "Please wait for the last answer.")
    try:
        yield
    finally:
        session.chat_lock.release()


def rows(conn: sqlite3.Connection, sql: str, *values: object) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, values)]


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
