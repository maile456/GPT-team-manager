"""本地 mock 后端：在没有真实抓包前验证全链路（列表/邀请/踢人/同步）。

启动： python tests/mock_server.py [port]
"""
from __future__ import annotations

import json
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ACC = "00000000-0000-0000-0000-000000000001"

STATE = {
    "members": [
        {"id": str(uuid.uuid4()), "email": "owner@example.com", "name": "Owner",
         "role": "account-owner", "seat_type": "default", "status": "active",
         "created_time": "2025-01-01T00:00:00Z"},
        {"id": str(uuid.uuid4()), "email": "old1@example.com", "name": "Old One",
         "role": "standard-user", "seat_type": "default", "status": "active",
         "created_time": "2025-02-01T00:00:00Z"},
        {"id": str(uuid.uuid4()), "email": "old2@example.com", "name": "Old Two",
         "role": "standard-user", "seat_type": "default", "status": "active",
         "created_time": "2025-03-01T00:00:00Z"},
    ],
    "invites": [],
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[mock] " + (fmt % args) + "\n")

    def _send(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            return {"_raw": raw.decode("utf-8", "ignore")}

    # ---- routes ----
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/api/auth/session":
            return self._send(200, {"accessToken": "mock-token", "expires": "2099-01-01",
                                    "user": {"email": "owner@example.com"}})
        if u.path == f"/backend-api/accounts/{ACC}/users":
            off = int((q.get("offset") or ["0"])[0])
            lim = int((q.get("limit") or ["100"])[0])
            items = STATE["members"][off:off + lim]
            return self._send(200, {"items": items, "total": len(STATE["members"]),
                                    "limit": lim, "offset": off})
        if u.path == f"/backend-api/accounts/{ACC}/invites":
            off = int((q.get("offset") or ["0"])[0])
            lim = int((q.get("limit") or ["100"])[0])
            return self._send(200, {"items": STATE["invites"][off:off + lim],
                                    "total": len(STATE["invites"]), "limit": lim, "offset": off})
        if u.path == f"/backend-api/accounts/{ACC}":
            return self._send(200, {"account_id": ACC, "plan_type": "team",
                                    "seat_count": 5, "used_seats": len(STATE["members"]) + len(STATE["invites"])})
        return self._send(404, {"detail": "not found", "path": u.path})

    def do_POST(self):
        u = urlparse(self.path)
        body = self._body()
        if u.path == f"/backend-api/accounts/{ACC}/invites":
            emails = body.get("email_addresses") or ([body["email"]] if body.get("email") else [])
            if not emails:
                return self._send(400, {"detail": "email_addresses required"})
            created = []
            for e in emails:
                e = str(e).lower()
                if any(m["email"] == e for m in STATE["members"]):
                    continue
                if any(i.get("email_address") == e for i in STATE["invites"]):
                    continue
                inv = {"id": str(uuid.uuid4()), "email_address": e,
                       "role": body.get("role", "standard-user"), "status": "pending",
                       "created_time": "2025-09-09T00:00:00Z"}
                STATE["invites"].append(inv)
                created.append(inv)
            return self._send(200, {"account_invites": created, "errored_emails": []})
        if u.path.endswith("/resend") and "/invites/" in u.path:
            iid = u.path.split("/invites/")[1].split("/")[0]
            if not any(i["id"] == iid for i in STATE["invites"]):
                return self._send(404, {"detail": "invite not found"})
            return self._send(200, {"ok": True})
        return self._send(404, {"detail": "not found", "path": u.path})

    def do_DELETE(self):
        u = urlparse(self.path)
        body = self._body()  # 必须先读掉 body，否则 keep-alive 连接会被污染
        if u.path == f"/backend-api/accounts/{ACC}/invites":
            email = str((body or {}).get("email_address") or "").lower()
            if not email:
                return self._send(422, {"detail": [{"type": "missing", "loc": ["body", "email_address"],
                                                    "msg": "Field required"}]})
            STATE["invites"] = [i for i in STATE["invites"] if i.get("email_address") != email]
            return self._send(200, {"success": True})
        if "/invites/" in u.path:
            iid = u.path.split("/invites/")[1].split("/")[0]
            before = len(STATE["invites"])
            STATE["invites"] = [i for i in STATE["invites"] if i["id"] != iid]
            if len(STATE["invites"]) == before:
                return self._send(404, {"detail": "invite not found"})
            return self._send(200, {"ok": True})
        if "/users/" in u.path:
            uid = u.path.split("/users/")[1].split("/")[0]
            before = len(STATE["members"])
            STATE["members"] = [m for m in STATE["members"] if m["id"] != uid]
            if len(STATE["members"]) == before:
                return self._send(404, {"detail": "user not found"})
            return self._send(200, {"ok": True})
        return self._send(404, {"detail": "not found", "path": u.path})

    def do_PATCH(self):
        u = urlparse(self.path)
        body = self._body()
        if "/users/" in u.path:
            uid = u.path.split("/users/")[1].split("/")[0]
            for m in STATE["members"]:
                if m["id"] == uid:
                    m.update({k: v for k, v in body.items() if k in ("role", "seat_type")})
                    return self._send(200, m)
            return self._send(404, {"detail": "user not found"})
        return self._send(404, {"detail": "not found", "path": u.path})


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8799
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"mock backend on http://127.0.0.1:{port} account_id={ACC}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
