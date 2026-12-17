import asyncio
import importlib
import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_tracker.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setenv("READ_TOKEN", "read-secret-token")
    monkeypatch.setenv("WRITE_TOKEN", "write-secret-token")
    monkeypatch.delenv("ALLOW_WRITES", raising=False)

    import server

    importlib.reload(server)
    return server, db_file


def _ctx(request=None):
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


def _req(auth_header: str | None = None):
    headers = {"authorization": auth_header} if auth_header else {}
    return SimpleNamespace(headers=headers)


def _parse_mcp_response(resp):
    assert resp.status_code == 200
    text = resp.text.strip()
    for line in text.splitlines():
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))
    return json.loads(text)


def test_stdio_defaults_to_read_and_audits_denial(app_env):
    server, db_file = app_env

    with pytest.raises(PermissionError, match="write scope required"):
        asyncio.run(server.update_status(1, "interview", _ctx(request=None)))

    with pytest.raises(PermissionError, match="write scope required"):
        asyncio.run(
            server.add_application(
                company="Acme",
                role="Backend Engineer",
                ctx=_ctx(request=None),
                follow_up="2026-12-24",
            )
        )

    with closing(sqlite3.connect(db_file)) as con:
        rows = con.execute(
            "SELECT tool, scope, outcome, args FROM audit_log ORDER BY id"
        ).fetchall()

    assert len(rows) == 2
    assert rows[0][:3] == ("update_status", "read", "denied")
    assert json.loads(rows[0][3]) == {"id": 1, "status": "interview"}
    assert rows[1][:3] == ("add_application", "read", "denied")


def test_scope_checked_before_date_validation_on_add(app_env):
    server, db_file = app_env
    read_ctx = _ctx(_req("Bearer read-secret-token"))

    with pytest.raises(PermissionError, match="write scope required"):
        asyncio.run(
            server.add_application(
                company="Acme",
                role="Backend Engineer",
                ctx=read_ctx,
                follow_up="not-a-date",
            )
        )

    with closing(sqlite3.connect(db_file)) as con:
        app_count = con.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
        audit_rows = con.execute(
            "SELECT tool, scope, outcome FROM audit_log ORDER BY id"
        ).fetchall()

    assert app_count == 0
    assert audit_rows == [("add_application", "read", "denied")]


def test_add_application_rejects_invalid_iso_date_and_audits_invalid_input(app_env):
    server, db_file = app_env
    write_ctx = _ctx(_req("Bearer write-secret-token"))

    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        asyncio.run(
            server.add_application(
                company="Acme",
                role="DevOps Engineer",
                ctx=write_ctx,
                follow_up="not-a-date",
            )
        )

    with closing(sqlite3.connect(db_file)) as con:
        app_count = con.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
        audit_rows = con.execute(
            "SELECT tool, scope, outcome FROM audit_log ORDER BY id"
        ).fetchall()

    assert app_count == 0
    assert audit_rows == [("add_application", "write", "invalid_input")]


def test_write_and_audit_are_atomic_on_audit_failure(app_env, monkeypatch):
    server, db_file = app_env
    real_connect = sqlite3.connect

    class FailingAuditConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "INSERT INTO audit_log" in sql:
                raise sqlite3.OperationalError("simulated audit failure")
            return super().execute(sql, *args, **kwargs)

    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda path, *a, **k: real_connect(path, *a, factory=FailingAuditConnection, **k),
    )

    with pytest.raises(sqlite3.OperationalError, match="simulated audit failure"):
        asyncio.run(
            server.add_application(
                company="AtomicCorp",
                role="Platform Engineer",
                ctx=_ctx(_req("Bearer write-secret-token")),
            )
        )

    with closing(real_connect(db_file)) as con:
        assert con.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_audit_log_is_append_only_via_triggers(app_env):
    server, db_file = app_env
    write_ctx = _ctx(_req("Bearer write-secret-token"))

    asyncio.run(
        server.add_application(
            company="TriggerCo",
            role="SRE",
            ctx=write_ctx,
        )
    )

    with closing(sqlite3.connect(db_file)) as con:
        audit_id = con.execute("SELECT id FROM audit_log LIMIT 1").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            con.execute(
                "UPDATE audit_log SET outcome = 'tampered' WHERE id = ?",
                (audit_id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            con.execute("DELETE FROM audit_log WHERE id = ?", (audit_id,))


def test_write_flow_summary_and_status_update(app_env):
    server, _ = app_env
    write_ctx = _ctx(_req("Bearer write-secret-token"))

    created = asyncio.run(
        server.add_application(
            company="CloudCorp",
            role="Cloud Engineer",
            ctx=write_ctx,
            status="applied",
            follow_up="2026-12-20",
            notes="Referral submitted",
        )
    )
    assert created["company"] == "CloudCorp"
    assert created["status"] == "applied"

    listed = asyncio.run(server.list_applications())
    assert "notes" not in listed[0]

    updated = asyncio.run(
        server.update_status(created["id"], "interview", write_ctx)
    )
    assert updated == "updated"

    summary = asyncio.run(server.weekly_summary())
    assert summary == {
        "total": 1,
        "by_status": [{"status": "interview", "count": 1}],
    }


def test_followups_due_and_weekly_summary_window_boundaries(app_env):
    server, db_file = app_env
    today_str = date.today().isoformat()
    yesterday_str = (date.today() - timedelta(days=1)).isoformat()
    tomorrow_str = (date.today() + timedelta(days=1)).isoformat()
    six_days_ago = (date.today() - timedelta(days=6)).isoformat()
    seven_days_ago = (date.today() - timedelta(days=7)).isoformat()

    with closing(sqlite3.connect(db_file)) as con:
        with con:
            con.executemany(
                "INSERT INTO applications (company, role, status, follow_up, notes, applied_on) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("DueToday", "DevOps", "applied", today_str, None, today_str),
                    ("DueYesterday", "Backend", "interview", yesterday_str, None, six_days_ago),
                    ("FutureFollowup", "Cloud", "applied", tomorrow_str, None, six_days_ago),
                    ("NullFollowup", "SRE", "applied", None, None, six_days_ago),
                    ("ClosedRejected", "FullStack", "rejected", yesterday_str, None, six_days_ago),
                    ("TooOldEntry", "Data", "applied", yesterday_str, None, seven_days_ago),
                ],
            )

    due = asyncio.run(server.followups_due())
    due_companies = {row["company"] for row in due}
    assert due_companies == {"DueToday", "DueYesterday", "TooOldEntry"}

    summary = asyncio.run(server.weekly_summary())
    assert summary["total"] == 5
    by_status = {row["status"]: row["count"] for row in summary["by_status"]}
    assert by_status == {"applied": 3, "interview": 1, "rejected": 1}


def test_bearer_auth_middleware_rejects_missing_invalid_or_weird_header(app_env):
    server, _ = app_env

    async def dummy_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    client = TestClient(server.BearerAuth(dummy_app), base_url="http://127.0.0.1:8000")

    assert client.get("/mcp").status_code == 401
    assert (
        client.get("/mcp", headers={"Authorization": "Bearer wrong-token"}).status_code
        == 401
    )

    statuses = []

    async def send(event):
        if event["type"] == "http.response.start":
            statuses.append(event["status"])

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/mcp",
        "headers": [(b"authorization", b"Bearer \xff\xfe")],
    }
    asyncio.run(server.BearerAuth(dummy_app)(scope, receive, send))
    assert statuses == [401]

    assert (
        client.get("/mcp", headers={"Authorization": "Bearer read-secret-token"}).status_code
        == 200
    )


def test_protocol_schema_validation_read_denial_and_write_positive_control(app_env):
    server, db_file = app_env
    read_headers = {
        "Authorization": "Bearer read-secret-token",
        "Accept": "application/json, text/event-stream",
    }
    write_headers = {
        "Authorization": "Bearer write-secret-token",
        "Accept": "application/json, text/event-stream",
    }

    with TestClient(
        server.BearerAuth(server.mcp.streamable_http_app()),
        base_url="http://127.0.0.1:8000",
    ) as client:
        init_res = client.post(
            "/mcp",
            headers=read_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert "result" in _parse_mcp_response(init_res)

        bad_limit_res = client.post(
            "/mcp",
            headers=read_headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "list_applications",
                    "arguments": {"limit": 100},
                },
            },
        )
        bad_limit_payload = _parse_mcp_response(bad_limit_res)
        assert bad_limit_payload["result"]["isError"] is True
        bad_limit_text = bad_limit_payload["result"]["content"][0]["text"].lower()
        assert "validation" in bad_limit_text or "less than or equal to 50" in bad_limit_text

        bad_status_res = client.post(
            "/mcp",
            headers=read_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "add_application",
                    "arguments": {
                        "company": "TestCo",
                        "role": "Engineer",
                        "status": "Applied!!",
                    },
                },
            },
        )
        bad_status_payload = _parse_mcp_response(bad_status_res)
        assert bad_status_payload["result"]["isError"] is True
        bad_status_text = bad_status_payload["result"]["content"][0]["text"].lower()
        assert "validation" in bad_status_text or "input should be" in bad_status_text

        denied_write_res = client.post(
            "/mcp",
            headers=read_headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "add_application",
                    "arguments": {
                        "company": "TestCo",
                        "role": "Engineer",
                        "status": "applied",
                    },
                },
            },
        )
        denied_write_payload = _parse_mcp_response(denied_write_res)
        assert denied_write_payload["result"]["isError"] is True
        assert (
            "write scope required"
            in denied_write_payload["result"]["content"][0]["text"].lower()
        )

        allowed_write_res = client.post(
            "/mcp",
            headers=write_headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "add_application",
                    "arguments": {
                        "company": "AllowedCo",
                        "role": "Backend Engineer",
                        "status": "applied",
                    },
                },
            },
        )
        allowed_write_payload = _parse_mcp_response(allowed_write_res)
        assert allowed_write_payload["result"].get("isError") is not True

    with closing(sqlite3.connect(db_file)) as con:
        denied_rows = con.execute(
            "SELECT tool, scope, outcome FROM audit_log WHERE outcome = 'denied'"
        ).fetchall()
        app_rows = con.execute(
            "SELECT company, role, status FROM applications"
        ).fetchall()

    assert denied_rows == [("add_application", "read", "denied")]
    assert app_rows == [("AllowedCo", "Backend Engineer", "applied")]