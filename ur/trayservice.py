"""Loopback-only dashboard. Render a projection of the existing read-only ledger summary."""
import json
import threading
from collections import deque
from html import escape
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import desk, sitefiles as files


def render(queue_state, state_dir=None):
    summary = desk.status({"state_dir": state_dir})
    v = summary["voice"]
    total, remaining = v["total"], v["remaining"]
    events = deque(maxlen=20)
    ledger = Path(summary["ledgers"]["voice"]["path"])
    if ledger.is_file():
        with ledger.open(encoding="utf-8") as source:
            for line in source:
                try:
                    row = json.loads(line)
                    events.append((row.get("at") or row.get("ts") or row.get("time") or "—",
                                   row.get("itemKey", "—"), row.get("status", "—"), row.get("ladder", "—")))
                except ValueError:
                    continue
    if state_dir is not None:
        cache = registry = summary["sessions"]
        queue_state = "데모 · 읽기 전용"
    else:
        cache = files.sessions()
        registry = files.sites()

    def table(headers, rows):
        head = "".join(f"<th>{escape(t)}</th>" for t in headers)
        body = "".join("<tr>" + "".join("<td>" + escape(str(v)) + "</td>" for v in row) + "</tr>" for row in rows)
        return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"

    statuses = {"LOGGED_IN":"● 로그인됨","LOGIN_NEEDED":"○ 미로그인","UNKNOWN":"? 미확인"}
    sites = [(s["display_name"], statuses.get(cache.get(k,{}).get("status"), "? 미확인"),
              cache.get(k,{}).get("checked_at","—")) for k,s in registry.items()]
    cards = "".join(f"<div><span>{t}</span><strong>{n:,}</strong></div>" for t,n in
                    (("전체",total),("보유",v["held"]),("미처리",remaining),("미해결",v["counts"].get("UNSOLVED",0))))
    return f"""<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>URDesk · 수집 현황</title><style>
*{{box-sizing:border-box}}body{{margin:auto;max-width:940px;padding:38px 20px;color:#162f45;background:#f5f8fb;font:15px "Inter","Malgun Gothic",sans-serif}}
header,article{{display:flex;justify-content:space-between;align-items:center;gap:10px}}h1{{margin:0}}a{{color:#145986}}
article,section{{background:white;border:1px solid #d8e3eb;border-radius:12px;padding:20px;margin:16px 0}}article{{flex-wrap:wrap}}
span,small{{color:#496474}}strong{{display:block;font-size:28px;font-variant-numeric:tabular-nums}}h2{{font-size:18px;margin:0 0 14px}}
progress{{width:100%;accent-color:#19769f}}table{{width:100%;border-collapse:collapse;text-align:left}}th,td{{padding:8px;border-bottom:1px solid #e0e8ee;overflow-wrap:anywhere}}th{{color:#476375}}section{{overflow:auto}}
</style><header><h1>URDesk 수집 현황</h1><a href="/">새로고침</a></header>
<article>{cards}</article><section><h2>큐 진행률</h2><progress max="{max(1,total)}" value="{total-remaining}"></progress>
<small>{total-remaining:,} / {total:,} · {escape(queue_state)}</small></section>
<section><h2>원장 상태</h2>{table(("상태","건수"),sorted(v["counts"].items()))}</section>
<section><h2>사이트 세션</h2>{table(("사이트","마지막 결과","확인 시각"),sites)}</section>
<section><h2>최근 원장 20건</h2>{table(("시각","항목 키","상태","점검 계층"),reversed(events))}</section></html>"""


def serve(queue_state, state_dir=None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            port = self.server.server_port
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                self.send_error(403)
                return
            if self.path != "/":
                self.send_error(404)
                return
            try:
                data = render(queue_state(), state_dir).encode("utf-8")
            except (ValueError, OSError, KeyError):
                self.send_error(503, "Ledger temporarily unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    # A demo can run alongside the normal tray without opening its dashboard.
    server = ThreadingHTTPServer(("127.0.0.1", 0 if state_dir is not None else 8787), Handler)
    thread = threading.Thread(target=server.serve_forever, name="urdesk-dashboard", daemon=True)
    thread.start()
    return server
