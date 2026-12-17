from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.auto_manager import AutoManager
from src.config import load_settings
from src.db import AccountDB
from src.matrix_engine import MatrixEngine
from src.notifier import WebhookNotifier, build_webhook_payload
from src.reconciler import SeatReconciler
from src.scheduler import TeamBatchScheduler
from src.sub2_bridge import Sub2ApiClient, Sub2ApiConfig
from teamctl.vendor.oauth_protocol import ProtocolError


class AutomationV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.settings = load_settings(self.tmp)
        self.db = AccountDB(self.settings.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_webhook_payloads_and_dedup(self) -> None:
        p_feishu = build_webhook_payload("https://open.feishu.cn/open-apis/bot/v2/hook/abc", "告警", "内容", "warning")
        self.assertEqual(p_feishu["msg_type"], "text")
        self.assertIn("告警", p_feishu["content"]["text"])

        p_ding = build_webhook_payload("https://oapi.dingtalk.com/robot/send?access_token=1", "战报", "踢废1", "info")
        self.assertEqual(p_ding["msgtype"], "text")

        self.settings.update_env({"WEBHOOK_URL": "https://example.com/hook"})
        calls: list[dict] = []

        def fake_http(method, url, json=None, timeout=10.0):
            calls.append(json)
            return SimpleNamespace(status_code=200, text="ok")

        notifier = WebhookNotifier(self.settings, http_client=fake_http)
        r1 = notifier.notify("T1", "B1", dedup_key="k1", cooldown_seconds=600)
        r2 = notifier.notify("T1", "B1", dedup_key="k1", cooldown_seconds=600)
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["skipped"])
        self.assertEqual(len(calls), 1)

    def test_sub2_delete_account_and_fallback(self) -> None:
        cfg = Sub2ApiConfig(api_base="https://sub2.test", api_key="k")
        cli = Sub2ApiClient(cfg)
        with patch.object(cli, "_request_json", return_value={"ok": True}) as m:
            res = cli.delete_account("123")
            self.assertTrue(res["deleted"])
            m.assert_called_once_with("DELETE", "/api/v1/admin/accounts/123")

        with patch.object(cli, "_request_json", side_effect=ProtocolError("not found", code="sub2_http_404", status=404)):
            res404 = cli.delete_account("999")
            self.assertTrue(res404["already_missing"])

        calls: list[tuple] = []

        def side_eff(method, path, body=None):
            calls.append((method, path, body))
            if method == "DELETE":
                raise ProtocolError("method not allowed", code="sub2_http_405", status=405)
            return {"ok": True}

        with patch.object(cli, "_request_json", side_effect=side_eff):
            res405 = cli.delete_account("456")
            self.assertTrue(res405["disabled"])
            self.assertEqual(calls[1][0], "PUT")

    def test_reconciler_cleanup_dead_sub2_skips_healthy(self) -> None:
        self.settings.update_env({"SUB2API_API_BASE": "https://sub2.test", "SUB2API_API_KEY": "secret"})
        self.db.import_lines("alive@example.com----P1----JBSWY3DPEHPK3PXP\ndead@example.com----P2----JBSWY3DPEHPK3PXP")
        dead_acc = self.db.get_account_by_email("dead@example.com")
        self.db.update_fields(dead_acc["id"], account_health="abnormal", status="failed", error_code="account_deactivated")
        self.db.upsert_seat_credential("alive@example.com", "ws-1", seat_status="active", sub2_account_id="101")
        self.db.upsert_seat_credential("dead@example.com", "ws-1", seat_status="kicked", sub2_account_id="102")

        eng = MatrixEngine(self.settings, self.db)
        rec = SeatReconciler(self.settings, self.db, eng)
        deleted_ids: list[str] = []

        def fake_del(self_cli, aid):
            deleted_ids.append(str(aid))
            return {"ok": True, "deleted": True}

        with patch.object(Sub2ApiClient, "delete_account", fake_del):
            res = rec.cleanup_dead_sub2_accounts()
        self.assertEqual(res["cleaned"], 1)
        self.assertEqual(deleted_ids, ["102"])
        creds = {c["email"]: c for c in self.db.list_seat_credentials()}
        self.assertEqual(creds["alive@example.com"]["sub2_account_id"], "101")
        self.assertEqual(creds["dead@example.com"]["sub2_account_id"], "")

    def test_auto_manager_notify_accounts_imported(self) -> None:
        sched = TeamBatchScheduler(self.settings, self.db)
        mgr = AutoManager(self.settings, self.db, sched, start_thread=False)
        self.assertFalse(mgr.notify_accounts_imported(3))
        self.settings.update_env({"AUTO_MANAGE_ENABLED": "1", "AUTO_CONVERGE_ON_IMPORT": "1"})
        self.assertTrue(mgr.notify_accounts_imported(3))
        self.assertTrue(mgr._wake_event.is_set())


if __name__ == "__main__":
    unittest.main()
