import asyncio
import hmac
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from typing import Annotated, Literal

import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse

DB_PATH = os.getenv("DB_PATH", "tracker.db")
READ_TOKEN, WRITE_TOKEN = os.getenv("READ_TOKEN"), os.getenv("WRITE_TOKEN")
Status = Literal["applied", "interview", "offer", "rejected", "withdrawn"]
LIST_COLUMNS = "id, company, role, status, follow_up, applied_on"  # constant, never user input

SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
  id INTEGER PRIMARY KEY,
  company TEXT NOT NULL,
  role TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('applied','interview','offer','rejected','withdrawn')),
  follow_up TEXT,
  notes TEXT,
  applied_on TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY,
  ts TEXT DEFAULT CURRENT_TIMESTAMP,
  tool TEXT,
  scope TEXT,
  args TEXT,
  outcome TEXT
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""


def _run(sql: str, params: tuple = ()) -> list[dict]:
    with closing(sqlite3.connect(DB_PATH)) as con:
        con.row_factory = sqlite3.Row
        with con:  # commit on success, rollback on exception
            return [dict(r) for r in con.execute(sql, params).fetchall()]


async def db(sql: str, params: tuple = ()):
    return await asyncio.to_thread(_run, sql, params)  # don't block the event loop


def _write_audited(sql, params, tool, scope, args, ok="ok", empty=None):
    """Mutation + audit row in ONE transaction: both commit or neither does."""
    with closing(sqlite3.connect(DB_PATH)) as con:
        con.row_factory = sqlite3.Row
        with con:
            rows = [dict(r) for r in con.execute(sql, params).fetchall()]
            outcome = ok if rows else (empty or ok)
            con.execute(
                "INSERT INTO audit_log (tool, scope, args, outcome) VALUES (?,?,?,?)",
                (tool, scope, json.dumps(args), outcome),
            )
            return rows


def _scope_for(auth_header: str) -> str | None:
    # Compare bytes: compare_digest raises TypeError on non-ASCII str
    tok = auth_header.removeprefix("Bearer ").strip().encode("latin-1")
    for secret, scope in ((WRITE_TOKEN, "write"), (READ_TOKEN, "read")):
        if secret and hmac.compare_digest(tok, secret.encode("latin-1")):
            return scope
    return None


def scope_of(ctx: Context) -> str:
    req = ctx.request_context.request  # None under stdio
    if req is None:
        return "write" if os.getenv("ALLOW_WRITES") == "true" else "read"
    return _scope_for(req.headers.get("authorization", "")) or "none"


async def audit(tool: str, scope: str, args: dict, outcome: str):
    await db(
        "INSERT INTO audit_log (tool, scope, args, outcome) VALUES (?,?,?,?)",
        (tool, scope, json.dumps(args), outcome),
    )


def _validate_iso_date(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    return date.fromisoformat(value).isoformat()  # ValueError if invalid


mcp = FastMCP("job-tracker", stateless_http=True)
with closing(sqlite3.connect(DB_PATH)) as c:
    c.executescript(SCHEMA)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def list_applications(
    status: Status | None = None,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
) -> list[dict]:
    """List job applications, newest first, optionally filtered by status. Max 50 rows.
    Omits free-text notes to avoid untrusted text in list responses."""
    if status:
        return await db(
            f"SELECT {LIST_COLUMNS} FROM applications WHERE status=? ORDER BY id DESC LIMIT ?",
            (status, limit),
        )
    return await db(
        f"SELECT {LIST_COLUMNS} FROM applications ORDER BY id DESC LIMIT ?", (limit,)
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def followups_due() -> list[dict]:
    """Applications whose follow_up date is today or earlier and still active."""
    return await db(
        "SELECT id, company, role, follow_up FROM applications "
        "WHERE follow_up <= ? AND status IN ('applied','interview')",
        (date.today().isoformat(),),
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def weekly_summary() -> dict:
    """Count of applications from the last 7 days grouped by status, plus total count."""
    cutoff = (date.today() - timedelta(days=6)).isoformat()
    rows = await db(
        "SELECT status, COUNT(*) AS count FROM applications "
        "WHERE applied_on >= ? GROUP BY status ORDER BY count DESC",
        (cutoff,),
    )
    return {"total": sum(r["count"] for r in rows), "by_status": rows}


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    )
)
async def add_application(
    company: Annotated[str, Field(min_length=1, max_length=120)],
    role: Annotated[str, Field(min_length=1, max_length=120)],
    ctx: Context,
    status: Status = "applied",
    follow_up: str | None = None,
    notes: Annotated[str | None, Field(max_length=1000)] = None,
) -> dict:
    """Add a new job application. Requires write scope. follow_up must be ISO date (YYYY-MM-DD)."""
    scope = scope_of(ctx)
    args = {"company": company, "role": role, "status": status, "follow_up": follow_up}
    if scope != "write":  # 1) authorize first
        await audit("add_application", scope, args, "denied")
        raise PermissionError("write scope required")
    try:  # 2) then validate
        fu = _validate_iso_date(follow_up)
    except ValueError:
        await audit("add_application", scope, args, "invalid_input")
        raise ValueError("follow_up must be YYYY-MM-DD") from None
    today_str = date.today().isoformat()
    rows = await asyncio.to_thread(  # 3) then write + audit atomically
        _write_audited,
        "INSERT INTO applications (company, role, status, follow_up, notes, applied_on) "
        "VALUES (?,?,?,?,?,?) RETURNING *",
        (company, role, status, fu, notes, today_str),
        "add_application",
        scope,
        args,
    )
    return rows[0]


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    )
)
async def update_status(application_id: int, new_status: Status, ctx: Context) -> str:
    """Change one application's status. Requires write scope."""
    scope = scope_of(ctx)
    args = {"id": application_id, "status": new_status}
    if scope != "write":
        await audit("update_status", scope, args, "denied")
        raise PermissionError("write scope required")
    rows = await asyncio.to_thread(
        _write_audited,
        "UPDATE applications SET status=? WHERE id=? RETURNING id",
        (new_status, application_id),
        "update_status",
        scope,
        args,
        "ok",
        "not_found",
    )
    return "updated" if rows else "not found"


class BearerAuth:  # pure ASGI middleware: reject before MCP parsing
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            # dict() keeps the LAST value if Authorization is duplicated; latin-1 can't raise
            h = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            if _scope_for(h) is None:
                return await JSONResponse({"error": "unauthorized"}, status_code=401)(
                    scope, receive, send
                )
        await self.app(scope, receive, send)


if __name__ == "__main__":
    if os.getenv("TRANSPORT") == "http":
        uvicorn.run(BearerAuth(mcp.streamable_http_app()), host="127.0.0.1", port=8000)
    else:
        mcp.run()  # stdio