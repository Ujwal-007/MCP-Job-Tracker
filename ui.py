import asyncio
import html
import os
import sqlite3
from collections import Counter
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs

import server

VALID_STATUSES = ("applied", "interview", "offer", "rejected", "withdrawn")
HOST = "127.0.0.1"
PORT = 8765

STATUS_META = {
    "applied": ("#60a5fa", "rgba(96, 165, 250, 0.14)", "rgba(96, 165, 250, 0.35)"),
    "interview": ("#fbbf24", "rgba(251, 191, 36, 0.14)", "rgba(251, 191, 36, 0.35)"),
    "offer": ("#34d399", "rgba(52, 211, 153, 0.16)", "rgba(52, 211, 153, 0.4)"),
    "rejected": ("#f87171", "rgba(248, 113, 113, 0.14)", "rgba(248, 113, 113, 0.35)"),
    "withdrawn": ("#94a3b8", "rgba(148, 163, 184, 0.14)", "rgba(148, 163, 184, 0.3)"),
}


def fetch_applications() -> list[dict]:
    with closing(sqlite3.connect(server.DB_PATH)) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id, company, role, status, follow_up, applied_on "
            "FROM applications ORDER BY id DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def _with_write_override(coro_factory):
    prev = os.environ.get("ALLOW_WRITES")
    os.environ["ALLOW_WRITES"] = "true"
    try:
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=None))
        return asyncio.run(coro_factory(ctx))
    finally:
        if prev is None:
            os.environ.pop("ALLOW_WRITES", None)
        else:
            os.environ["ALLOW_WRITES"] = prev


def run_status_update(app_id: int, new_status: str) -> str:
    if new_status not in VALID_STATUSES:
        raise ValueError("Invalid status")
    return _with_write_override(
        lambda ctx: server.update_status(app_id, new_status, ctx)
    )


def run_add_application(
    company: str,
    role: str,
    status: str = "applied",
    follow_up: str | None = None,
    notes: str | None = None,
) -> dict:
    if status not in VALID_STATUSES:
        raise ValueError("Invalid status")
    clean_company = company.strip()
    clean_role = role.strip()
    clean_follow_up = (follow_up or "").strip() or None
    clean_notes = (notes or "").strip() or None
    return _with_write_override(
        lambda ctx: server.add_application(
            company=clean_company,
            role=clean_role,
            ctx=ctx,
            status=status,
            follow_up=clean_follow_up,
            notes=clean_notes,
        )
    )


def status_badge(status: str) -> str:
    fg, bg, border = STATUS_META.get(
        status, ("#cbd5e1", "rgba(203, 213, 225, 0.12)", "rgba(203, 213, 225, 0.25)")
    )
    return (
        f'<span class="badge" style="color:{fg};background:{bg};border-color:{border};">'
        f'<span class="dot" style="background:{fg};"></span>'
        f"{html.escape(status)}"
        f"</span>"
    )


def render_page(rows: list[dict], message: str = "", error: bool = False) -> bytes:
    counts = Counter(r["status"] for r in rows)
    total = len(rows)
    interviews = counts.get("interview", 0)
    offers = counts.get("offer", 0)
    applied = counts.get("applied", 0)

    banner_html = ""
    if message:
        cls = "banner banner-err" if error else "banner banner-ok"
        banner_html = f'<div class="{cls}">{html.escape(message)}</div>'

    add_status_opts = "".join(
        f'<option value="{st}"{" selected" if st == "applied" else ""}>{st}</option>'
        for st in VALID_STATUSES
    )

    table_rows = []
    for r in rows:
        options = []
        for st in VALID_STATUSES:
            selected = " selected" if st == r["status"] else ""
            options.append(f'<option value="{st}"{selected}>{st}</option>')
        select_html = f'<select name="new_status" class="select">{"".join(options)}</select>'

        table_rows.append(
            f"<tr>"
            f'<td class="mono muted">#{r["id"]}</td>'
            f'<td><div class="company">{html.escape(str(r["company"]))}</div></td>'
            f'<td><div class="role">{html.escape(str(r["role"]))}</div></td>'
            f"<td>{status_badge(str(r['status']))}</td>"
            f'<td class="mono muted">{html.escape(str(r["follow_up"] or "—"))}</td>'
            f'<td class="mono muted">{html.escape(str(r["applied_on"]))}</td>'
            f"<td>"
            f'<form method="POST" action="/update" class="row-form">'
            f'<input type="hidden" name="application_id" value="{r["id"]}" />'
            f"{select_html}"
            f'<button type="submit" class="btn">Save</button>'
            f"</form>"
            f"</td>"
            f"</tr>"
        )

    body_rows = "\n".join(table_rows) or (
        '<tr><td colspan="7" class="empty">No applications in database yet.</td></tr>'
    )

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Job Tracker · Local Control</title>
  <style>
    :root {{
      --bg: #0b0f17;
      --surface: #111827;
      --surface-2: #161f33;
      --border: rgba(148, 163, 184, 0.14);
      --border-strong: rgba(148, 163, 184, 0.26);
      --text: #f1f5f9;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --ok-fg: #34d399;
      --ok-bg: rgba(16, 185, 129, 0.12);
      --ok-bd: rgba(52, 211, 153, 0.35);
      --err-fg: #f87171;
      --err-bg: rgba(239, 68, 68, 0.12);
      --err-bd: rgba(248, 113, 113, 0.35);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      background:
        radial-gradient(900px 420px at 15% -10%, rgba(56, 189, 248, 0.11), transparent 60%),
        radial-gradient(700px 380px at 85% 0%, rgba(99, 102, 241, 0.10), transparent 60%),
        var(--bg);
      color: var(--text);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      padding: 36px 20px 64px;
    }}
    .wrap {{ max-width: 1080px; margin: 0 auto; }}
    .topbar {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-end;
      gap: 16px;
      margin-bottom: 24px;
    }}
    .eyebrow {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--accent);
      margin-bottom: 6px;
    }}
    h1 {{
      margin: 0;
      font-size: 28px;
      font-weight: 700;
      letter-spacing: -0.02em;
    }}
    .sub {{
      margin: 6px 0 0;
      color: var(--muted);
      font-size: 14px;
    }}
    .pill-guard {{
      font-size: 12px;
      color: #cbd5e1;
      background: var(--surface);
      border: 1px solid var(--border);
      padding: 8px 12px;
      border-radius: 999px;
    }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 20px;
    }}
    @media (max-width: 720px) {{
      .stats {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    }}
    .stat {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 16px;
    }}
    .stat-label {{ font-size: 12px; color: var(--muted); }}
    .stat-val {{
      margin-top: 4px;
      font-size: 24px;
      font-weight: 700;
      letter-spacing: -0.02em;
      font-variant-numeric: tabular-nums;
    }}
    .banner {{
      padding: 12px 16px;
      border-radius: 10px;
      margin-bottom: 18px;
      font-size: 14px;
      font-weight: 500;
      border: 1px solid;
    }}
    .banner-ok {{ color: var(--ok-fg); background: var(--ok-bg); border-color: var(--ok-bd); }}
    .banner-err {{ color: var(--err-fg); background: var(--err-bg); border-color: var(--err-bd); }}
    .add-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px 20px;
      margin-bottom: 20px;
    }}
    .add-title {{
      font-size: 14px;
      font-weight: 600;
      margin: 0 0 14px;
      color: var(--text);
    }}
    .add-grid {{
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr)) auto;
      gap: 10px;
      align-items: center;
    }}
    @media (max-width: 900px) {{
      .add-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    }}
    .input {{
      width: 100%;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border-strong);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 13px;
      outline: none;
    }}
    .input:focus {{ border-color: var(--accent); }}
    .input::placeholder {{ color: #64748b; }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      overflow-x: auto;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.35);
    }}
    table {{ width: 100%; border-collapse: collapse; min-width: 760px; }}
    th {{
      text-align: left;
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.07em;
      color: var(--muted);
      background: var(--surface-2);
      padding: 12px 16px;
      border-bottom: 1px solid var(--border);
    }}
    td {{
      padding: 14px 16px;
      border-bottom: 1px solid var(--border);
      vertical-align: middle;
      font-size: 14px;
    }}
    tr:last-child td {{ border-bottom: none; }}
    tbody tr {{ transition: background 0.15s ease; }}
    tbody tr:hover {{ background: rgba(255, 255, 255, 0.02); }}
    .company {{ font-weight: 600; color: var(--text); }}
    .role {{ color: #cbd5e1; }}
    .mono {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12.5px;
      font-variant-numeric: tabular-nums;
    }}
    .muted {{ color: var(--muted); }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid;
      text-transform: capitalize;
    }}
    .dot {{ width: 6px; height: 6px; border-radius: 50%; }}
    .row-form {{ display: inline-flex; align-items: center; gap: 8px; margin: 0; }}
    .select {{
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border-strong);
      border-radius: 8px;
      padding: 7px 10px;
      font-size: 13px;
      cursor: pointer;
      outline: none;
    }}
    .select:focus {{ border-color: var(--accent); }}
    .btn {{
      background: var(--text);
      color: var(--bg);
      border: none;
      border-radius: 8px;
      padding: 8px 14px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
      transition: transform 0.08s ease, opacity 0.15s ease;
    }}
    .btn:hover {{ opacity: 0.9; }}
    .btn:active {{ transform: scale(0.97); }}
    .empty {{ text-align: center; padding: 36px 16px; color: var(--muted); }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div>
        <div class="eyebrow">MCP Job Tracker · Local UI</div>
        <h1>Application Pipeline</h1>
        <p class="sub">Scoped per-action write override with append-only <code>audit_log</code> recording.</p>
      </div>
      <div class="pill-guard">Read-only by default · 127.0.0.1:8765</div>
    </div>

    <div class="stats">
      <div class="stat">
        <div class="stat-label">Total Tracked</div>
        <div class="stat-val">{total}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Applied</div>
        <div class="stat-val">{applied}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Interviews</div>
        <div class="stat-val">{interviews}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Offers</div>
        <div class="stat-val">{offers}</div>
      </div>
    </div>

    {banner_html}

    <div class="add-card">
      <h2 class="add-title">Add New Application</h2>
      <form method="POST" action="/add" class="add-grid">
        <input type="text" name="company" class="input" placeholder="Company *" required />
        <input type="text" name="role" class="input" placeholder="Role *" required />
        <select name="status" class="select">{add_status_opts}</select>
        <input type="date" name="follow_up" class="input" title="Follow-up date (optional)" />
        <input type="text" name="notes" class="input" placeholder="Notes (optional)" />
        <button type="submit" class="btn">Add</button>
      </form>
    </div>

    <div class="card">
      <table>
        <thead>
          <tr>
            <th>ID</th>
            <th>Company</th>
            <th>Role</th>
            <th>Status</th>
            <th>Follow-Up</th>
            <th>Applied On</th>
            <th>Update Status</th>
          </tr>
        </thead>
        <tbody>
          {body_rows}
        </tbody>
      </table>
    </div>
  </div>
</body>
</html>"""
    return page.encode("utf-8")


class TrackerHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/":
            self.send_response(404)
            self.end_headers()
            return
        content = render_page(fetch_applications())
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        if self.path not in ("/update", "/add"):
            self.send_response(404)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length).decode("utf-8")
        form = parse_qs(raw_body)

        try:
            if self.path == "/add":
                company = form.get("company", [""])[0]
                role = form.get("role", [""])[0]
                status = form.get("status", ["applied"])[0]
                follow_up = form.get("follow_up", [""])[0]
                notes = form.get("notes", [""])[0]
                created = run_add_application(
                    company=company,
                    role=role,
                    status=status,
                    follow_up=follow_up,
                    notes=notes,
                )
                msg = f"Added #{created['id']}: {created['company']} — {created['role']}"
                content = render_page(fetch_applications(), message=msg, error=False)
            else:
                app_id = int(form.get("application_id", [""])[0])
                new_status = form.get("new_status", [""])[0]
                result = run_status_update(app_id, new_status)
                msg = f"Application #{app_id} updated to '{new_status}' ({result})"
                content = render_page(
                    fetch_applications(), message=msg, error=(result != "updated")
                )
        except Exception as exc:
            content = render_page(
                fetch_applications(), message=f"Action failed: {exc}", error=True
            )

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    server_addr = (HOST, PORT)
    with ThreadingHTTPServer(server_addr, TrackerHandler) as httpd:
        print(f"Running at http://{HOST}:{PORT} (Press Ctrl+C to stop)")
        httpd.serve_forever()