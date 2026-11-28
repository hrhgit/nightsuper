"""Local monitor. The feed streams the JSONL records the agent already writes."""
import asyncio
from contextlib import asynccontextmanager, closing
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .adapters.bank import BankAdapter
from .adapters.mail import Mailpit
from .audit import ACCOUNT_LIKE
from .control import CONTROL_PORT
from .intake import decode
from .world import Property, read_yaml

STATIC = Path(__file__).with_name("static")
CONTACTS = Path("config/property.yml")
DATA = Path("data")
TRACE_DIR = Path("traces")
REPLAYS = Path("/app/replays")
session_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(app):
    yield
    await asyncio.gather(*app.state.children)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.state.children = set()
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])


@app.middleware("http")
async def secure(request, call_next):
    result = await call_next(request)
    result.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    result.headers["X-Content-Type-Options"] = "nosniff"
    result.headers["Cache-Control"] = "no-store"
    return result


def wire(value):
    return (json.dumps(value, ensure_ascii=True, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def response(value):
    return Response(wire(value), media_type="application/json")


def property_config():
    return Property.model_validate(read_yaml(CONTACTS))


def active():
    markers = [DATA / "latest-run", *REPLAYS.glob("*/state/latest-run")]
    replay = None
    for marker in sorted((path for path in markers if path.is_file()),
                         key=lambda path: path.stat().st_mtime_ns, reverse=True):
        run_id = marker.read_text().strip()
        if re.fullmatch(r"[a-f0-9]{12}", run_id):
            primary = marker.parent == DATA
            trace = (TRACE_DIR if primary else marker.parent.parent) / f"{run_id}.jsonl"
            if trace.is_file():
                db = marker.parent / run_id / "state.sqlite3"
                selection = run_id, trace, db, primary
                if primary:
                    if replay is None:
                        return selection
                    with connect(db) as state:
                        runtime = state.execute("SELECT status FROM run_state WHERE id=1").fetchone()
                    if runtime and runtime["status"] in {"running", "stopping", "stopped"}:
                        return selection
                elif replay is None:
                    replay = selection
    return replay


def connect(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return closing(db)


@app.get("/")
def index():
    return FileResponse(STATIC / "monitor.html")


@app.get("/mailpit")
def mailbox():
    port = int(os.getenv("NIGHTSUPER_MAILPIT_PORT") or "8025")
    return RedirectResponse(f"http://127.0.0.1:{port}/")


@app.get("/monitor.js")
def javascript():
    return FileResponse(STATIC / "monitor.js")


@app.get("/monitor.css")
def stylesheet():
    return FileResponse(STATIC / "monitor.css")


@app.get("/api/contacts")
def contacts():
    return [contact.model_dump(include={"id", "role", "unit", "name", "email"})
            for contact in property_config().contacts if contact.role in {"tenant", "vendor"}]


def projection(current):
    if not current:
        return None
    run_id, trace, path, primary = current
    with trace.open() as file:
        start = json.loads(file.readline())
    with connect(path) as db:
        runtime = db.execute("SELECT * FROM run_state WHERE id=1").fetchone()
        if runtime is None:
            return None
        orders = [dict(row) for row in db.execute("""
            SELECT id, unit, category, urgency, state,
                (SELECT count(*) FROM events WHERE work_order=work_orders.id
                 AND kind IN ('invoice_held','owner_action_required')) AS touches
            FROM work_orders ORDER BY opened_at, id
        """)]
        for order in orders:
            order["timers"] = [dict(row) for row in db.execute("""
                SELECT reason,due_at FROM timers WHERE work_order=? AND NOT fired
                ORDER BY due_at LIMIT 1
            """, (order["id"],))]
            order["payments"] = [dict(row) for row in db.execute("""
                SELECT payments.id,payments.amount_cents FROM payments JOIN invoices
                ON payments.invoice_id=invoices.id WHERE invoices.work_order=?
                AND payments.status='pending'
            """, (order["id"],))]
        if primary:
            identifiers = [row["id"] for order in orders for row in order["payments"]]
            if identifiers:
                try:
                    statuses = BankAdapter().payment_statuses(identifiers)
                except (httpx.HTTPError, OSError, ValueError):
                    statuses = {}
                for order in orders:
                    order["payments"] = [row for row in order["payments"] if statuses.get(row["id"]) == "pending"]
        outbox = []
        for row in db.execute("""
            SELECT work_order,status,action,release_at,payload FROM outbox
            WHERE status IN ('queued','sending','in_doubt') ORDER BY release_at
        """):
            item = json.loads(row["payload"])
            outbox.append(dict(work_order=row["work_order"], status=row["status"], action=row["action"], release_at=row["release_at"],
                               template=item.get("template"),
                               recipient=item.get("recipient_id") or item.get("vendor_id")))
        last = db.execute("""
            SELECT data FROM events WHERE kind='model_usage' ORDER BY id DESC LIMIT 1
        """).fetchone()
        return dict(run_id=run_id, mode=start.get("mode", "scripted"), scenario=runtime["scenario"],
                    status=runtime["status"], sim_time=runtime["sim_time"], budget=start.get("run_budget_usd"),
                    cost=json.loads(last[0]).get("run_cost_usd", 0) if last else 0,
                    primary=primary, orders=orders, outbox=outbox)


@app.get("/api/state")
def state():
    return projection(active())


async def stream_events(request):
    previous, offset = None, 0
    cursor = request.headers.get("Last-Event-ID", "")
    while not await request.is_disconnected():
        selection = active()
        if selection:
            _, path, _, _ = selection
            identity = f"{path.parent.name}-{path.stem}"
            if previous != path:
                offset = (int(cursor.rsplit(":", 1)[1])
                          if re.fullmatch(re.escape(identity) + r":\d+", cursor) else 0)
                if not offset:
                    yield "event: reset\ndata: {}\n\n"
                cursor = ""
                previous = path
            with path.open("rb") as file:
                file.seek(offset)
                while line := file.readline():
                    if not line.endswith(b"\n"):
                        break
                    offset = file.tell()
                    yield f"id: {identity}:{offset}\ndata: {wire(json.loads(line))}\n\n"
        yield ": alive\n\n"
        await asyncio.sleep(0.5)


@app.get("/api/events")
async def events(request: Request):
    return StreamingResponse(stream_events(request), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no"})


def safe_body(raw, extension):
    if extension == ".eml":
        message = BytesParser(policy=policy.default).parsebytes(raw)
        part = message.get_body(preferencelist=("plain", "html"))
        text = part.get_content(errors="replace") if part else ""
    elif extension == ".pdf":
        text = decode(raw, extension).text
    else:
        text = raw.decode("utf-8", errors="replace")
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL"):
        if secret := os.getenv(key):
            text = text.replace(secret, "[redacted]")
    text = re.sub(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{12,}", "[redacted]", text)
    return ACCOUNT_LIKE.sub("[redacted account]", text)


@app.get("/api/input/{run_id}/{input_id}")
def input_body(run_id: str, input_id: int):
    current = active()
    if not current or current[0] != run_id:
        raise HTTPException(404)
    with connect(current[2]) as db:
        row = db.execute("SELECT sha256,extension FROM inputs WHERE id=?", (input_id,)).fetchone()
    if not row or not re.fullmatch(r"[a-f0-9]{64}", row["sha256"]):
        raise HTTPException(404)
    payload = current[2].parent / "raw" / row["sha256"]
    return response({"body": safe_body(payload.read_bytes(), row["extension"])})


def authorized(request):
    origin = request.headers.get("Origin")
    port = os.getenv("NIGHTSUPER_MONITOR_PORT", "8080")
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    if request.headers.get("X-NightSuper") != "monitor" or (origin and origin not in allowed_origins):
        raise HTTPException(403, "Use the local monitor.")


async def launch(arguments):
    process = await asyncio.create_subprocess_exec(sys.executable, "-m", "nightsuper", *arguments)
    task = asyncio.create_task(process.wait())
    app.state.children.add(task)
    task.add_done_callback(app.state.children.discard)


@app.post("/api/control/{action}")
async def control(action: str, request: Request):
    authorized(request)
    async with session_lock:
        selected = projection(active())
        if action in {"open", "resume"}:
            if (action == "open" and app.state.children or selected and selected["primary"]
                    and selected["status"] in {"running", "stopping"}):
                raise HTTPException(409, "An agent run is active.")
            if action == "resume" and (not selected or not selected["primary"]
                                       or selected["status"] != "stopped"):
                raise HTTPException(409, "There is no stopped live run to resume.")
            if not (os.getenv("ANTHROPIC_API_KEY") if os.getenv("LLM_PROVIDER") == "anthropic"
                    else os.getenv("OPENAI_API_KEY")):
                raise HTTPException(409, "Configure the selected model API key first.")
            await launch(["run", "OPEN"] if action == "open" else ["resume", selected["run_id"]])
            return {"requested": action}
        if action not in {"stop", "skip"}:
            raise HTTPException(404)
        if not selected or not selected["primary"] or selected["status"] != "running":
            raise HTTPException(409, "There is no active live run.")
        async with httpx.AsyncClient(trust_env=False) as client:
            try:
                result = await client.post(f"http://127.0.0.1:{CONTROL_PORT}/{action}")
            except httpx.RequestError:
                raise HTTPException(409, "The run control is not listening.") from None
        return Response(result.content, status_code=result.status_code, media_type="application/json")


class Draft(BaseModel):
    sender: str
    subject: str
    body: str


@app.post("/api/send")
async def send(draft: Draft, request: Request):
    authorized(request)
    selected = projection(active())
    if not selected or not selected["primary"] or selected["status"] != "running" or selected["mode"] != "open":
        raise HTTPException(409, "Start an open session before sending mail.")
    if not re.fullmatch(r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9.-]+\.test", draft.sender, re.I):
        raise HTTPException(422, "Use a single .test address.")
    if "\r" in draft.subject or "\n" in draft.subject:
        raise HTTPException(422, "The subject must be one line.")
    inbox = property_config().inbox
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = draft.sender, inbox, draft.subject
    message["Message-ID"] = f"<{uuid4().hex}@maple-street.test>"
    message["X-NightSuper-Run"] = selected["run_id"]
    message.set_content(draft.body)
    await asyncio.to_thread(Mailpit().send, message, inbox)
    return {"sent": True}


def watch():
    with httpx.stream("GET", "http://127.0.0.1:8080/api/events", timeout=None, trust_env=False) as feed:
        feed.raise_for_status()
        for line in feed.iter_lines():
            if line.startswith("data: ") and line != "data: {}":
                print(line[6:], flush=True)


if __name__ == "__main__":
    watch()
