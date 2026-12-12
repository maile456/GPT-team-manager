"""离线测试：代理池解析、健康路由冷却、内置二跳链式代理转发与 Client 自动换代理。"""
from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests

from teamctl.client import Client
from teamctl.proxy_chain import ProxyChainManager
from teamctl.proxy_router import ProxyHealthRouter, mask_proxy_url, parse_proxy_pool, probe_proxies


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeUpstreamProxy(BaseHTTPRequestHandler):
    """最简 HTTP 代理（直接返回 JSON，校验 Proxy-Authorization 头）。"""

    expected_auth = ""
    fail_mode = False

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.fail_mode:
            body = b'{"error":"cf challenge"}'
            self.send_response(403)
            self.send_header("cf-mitigated", "challenge")
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        auth = self.headers.get("Proxy-Authorization", "")
        if self.expected_auth and auth != self.expected_auth:
            self.send_response(407)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        body = json.dumps({"ok": True, "path": self.path, "auth_ok": bool(auth)}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ProxyTests(unittest.TestCase):
    def test_parse_and_mask(self):
        pool = parse_proxy_pool("127.0.0.1:7897\nhttp://u:secret@1.2.3.4:8080,http://127.0.0.1:7897\n# comment")
        self.assertEqual(pool, ["http://127.0.0.1:7897", "http://u:secret@1.2.3.4:8080"])
        self.assertEqual(mask_proxy_url(pool[1]), "http://u:****@1.2.3.4:8080")
        with self.assertRaises(ValueError):
            parse_proxy_pool("ftp://1.2.3.4:21")

    def test_router_lru_and_cooldown(self):
        now = [100.0]
        rt = ProxyHealthRouter(clock=lambda: now[0])
        pool = ["http://127.0.0.1:1001", "http://127.0.0.1:1002"]

        p1 = rt.pick(pool)
        now[0] += 1.0
        p2 = rt.pick(pool)
        self.assertNotEqual(p1, p2)

        # p1 触发 403 CF 冷却（120s），接下来应该一直选 p2
        rt.record_failure(p1, reason="HTTP 403 (challenge)")
        now[0] += 1.0
        self.assertEqual(rt.pick(pool), p2)
        snap = {x["proxy"]: x for x in rt.snapshot(pool)}
        self.assertFalse(snap[p1]["healthy"])
        self.assertGreater(snap[p1]["cooldown_remaining"], 100)
        self.assertTrue(snap[p2]["healthy"])

        # 冷却结束后恢复
        now[0] += 130.0
        self.assertEqual(rt.pick(pool), p2)  # p2 连续失败=0 < p1 连续失败=1
        rt.record_success(p1, latency_ms=55)
        self.assertEqual(rt.snapshot([p1])[0]["latency_ms"], 55)
        self.assertEqual(rt.snapshot([p1])[0]["consecutive_failures"], 0)

    def test_chain_proxy_forwarding_and_client_failover(self):
        # 1) 启动一个带鉴权的模拟第二跳上游代理 + 一个返回 403 CF 的坏代理
        good_port = _free_port()
        bad_port = _free_port()

        class GoodProxy(_FakeUpstreamProxy):
            expected_auth = "Basic dXNlcjpwYXNz"  # user:pass
            fail_mode = False

        class BadProxy(_FakeUpstreamProxy):
            expected_auth = ""
            fail_mode = True

        good_srv = HTTPServer(("127.0.0.1", good_port), GoodProxy)
        bad_srv = HTTPServer(("127.0.0.1", bad_port), BadProxy)
        threading.Thread(target=good_srv.serve_forever, daemon=True).start()
        threading.Thread(target=bad_srv.serve_forever, daemon=True).start()

        base_port = _free_port()
        with tempfile.TemporaryDirectory() as td:
            mgr = ProxyChainManager(Path(td) / "proxy_chain.json")
            try:
                st = mgr.configure(
                    enabled=True,
                    first_hop="",
                    base_port=base_port,
                    upstreams=[f"http://user:pass@127.0.0.1:{good_port}"],
                )
                self.assertTrue(st["running"])
                self.assertEqual(st["local_proxies"], [f"http://127.0.0.1:{base_port}"])

                # 通过本地链式出口访问目标（无认证头），链式代理应自动补上上游 Basic 认证
                resp = requests.get(
                    "http://example.invalid/backend-api/test",
                    proxies={"http": st["local_proxies"][0], "https": st["local_proxies"][0]},
                    timeout=5,
                )
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertTrue(data["ok"])
                self.assertTrue(data["auth_ok"])

                # 2) Client 故障转移：坏代理（403 CF）排前面，应自动冷却并切换到链式好代理
                rt = ProxyHealthRouter()
                bad_url = f"http://127.0.0.1:{bad_port}"
                good_url = st["local_proxies"][0]
                cli = Client(
                    profile={
                        "base_url": "http://example.invalid",
                        "account_id": "test-acc",
                        "proxy_pool": [bad_url, good_url],
                        "transport": "requests",
                        "retries": 2,
                        "qps_delay": 0,
                        "auto_heal": False,
                    },
                    router=rt,
                )
                out = cli.get("/backend-api/test")
                self.assertTrue(out["ok"])
                snap = {x["proxy"]: x for x in rt.snapshot([bad_url, good_url])}
                self.assertFalse(snap[bad_url]["healthy"])
                self.assertTrue(snap[good_url]["healthy"])

                # 3) 并发探活
                pr = probe_proxies([bad_url, good_url], target_url="http://example.invalid/ping", timeout=5, router=rt)
                self.assertEqual(pr["total"], 2)
                self.assertEqual(pr["healthy"], 1)
            finally:
                mgr.stop()
                good_srv.shutdown()
                bad_srv.shutdown()
                good_srv.server_close()
                bad_srv.server_close()

    def test_cli_ensure_chain_skips_if_port_bound(self):
        from teamctl import cli, config as cfg_mod

        port = _free_port()
        with tempfile.TemporaryDirectory() as td:
            chain_file = Path(td) / "proxy_chain.json"
            chain_file.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "first_hop": "",
                        "base_port": port,
                        "upstreams": ["http://user:pass@127.0.0.1:65432"],
                    }
                ),
                encoding="utf-8",
            )
            orig = cfg_mod.PROXY_CHAIN_FILE
            cfg_mod.PROXY_CHAIN_FILE = chain_file
            try:
                mgr = cli._ensure_cli_chain()
                self.assertIsNotNone(mgr)
                assert mgr is not None
                self.assertTrue(mgr.status()["running"])
                # 若端口已被占用（例如 web.py 已运行），不应重复绑定冲突
                self.assertIsNone(cli._ensure_cli_chain())
                mgr.stop()
            finally:
                cfg_mod.PROXY_CHAIN_FILE = orig


if __name__ == "__main__":
    unittest.main()
