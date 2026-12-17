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

    def test_sub2_reverse_health_heals_401_and_kicks_dead(self) -> None:
        self.settings.update_env({"SUB2API_API_BASE": "https://sub2.test", "SUB2API_API_KEY": "secret"})
        self.db.import_lines("revoked@example.com----P1----JBSWY3DPEHPK3PXP\nbanned@example.com----P2----JBSWY3DPEHPK3PXP")
        self.db.upsert_seat_credential("revoked@example.com", "ws-1", seat_status="active", plan_type="team", sub2_account_id="201", access_token="t1", refresh_token="r1")
        self.db.upsert_seat_credential("banned@example.com", "ws-1", seat_status="active", plan_type="team", sub2_account_id="202", access_token="t2", refresh_token="r2")

        eng = MatrixEngine(self.settings, self.db)
        rec = SeatReconciler(self.settings, self.db, eng)

        fake_errs = [
            {"id": "201", "platform": "openai", "status": "error", "error_message": "Token revoked (401)", "credentials": {"email": "revoked@example.com", "chatgpt_account_id": "ws-1"}},
            {"id": "202", "platform": "openai", "status": "error", "error_message": "account_deactivated", "credentials": {"email": "banned@example.com", "chatgpt_account_id": "ws-1"}},
        ]
        with (
            patch.object(Sub2ApiClient, "list_error_accounts", return_value=fake_errs),
            patch.object(Sub2ApiClient, "delete_account", return_value={"ok": True, "deleted": True}) as m_del,
            patch.object(eng, "harvest_matrix_credentials", return_value={"harvested": 1, "attempted": 1, "abnormal": 0}) as m_harv,
            patch.object(rec, "push_unpushed_to_sub2", return_value={"pushed": 1, "total": 1, "errors": []}) as m_push,
            patch.object(eng, "_kick_seat_rows", return_value={"kicked": 1, "errors": []}) as m_kick,
            patch.object(eng, "fill_workspace_seats", return_value={"joined": 0, "attempted": 0, "errors": []}),
        ):
            res = rec.sync_sub2_reverse_health()
        self.assertEqual(res["healed"], 1)
        self.assertEqual(res["kicked"], 1)
        self.assertEqual(res["cleaned"], 1)
        m_harv.assert_called_once()
        m_push.assert_called_once()
        m_kick.assert_called_once()
        m_del.assert_called_once_with("202")
        self.assertEqual(self.db.get_account_by_email("banned@example.com")["account_health"], "abnormal")

    def test_rotate_exhausted_7d_preserves_account_health(self) -> None:
        import time as _t

        self.db.import_lines("tired@example.com----P1----JBSWY3DPEHPK3PXP\nspare@example.com----P2----JBSWY3DPEHPK3PXP")
        self.db.upsert_seat_credential(
            "tired@example.com",
            "ws-1",
            seat_status="active",
            plan_type="team",
            quota_7d_pct=0,
            quota_7d_reset=int(_t.time()) + 72 * 3600,
        )
        eng = MatrixEngine(self.settings, self.db)
        rec = SeatReconciler(self.settings, self.db, eng)
        with (
            patch.object(eng, "_kick_seat_rows", return_value={"kicked": 1, "errors": []}) as m_kick,
            patch.object(eng, "fill_workspace_seats", return_value={"joined": 1, "attempted": 1, "errors": []}),
            patch.object(eng, "harvest_matrix_credentials", return_value={"harvested": 1, "attempted": 1, "abnormal": 0}),
            patch.object(rec, "push_unpushed_to_sub2", return_value={"pushed": 1, "total": 1, "errors": []}),
        ):
            res = rec.rotate_exhausted_seats()
        self.assertEqual(res["rotated"], 1)
        self.assertEqual(res["backfilled"], 1)
        m_kick.assert_called_once()
        # Crucially, tired@example.com must remain healthy (not marked dead!)
        self.assertEqual(self.db.get_account_by_email("tired@example.com")["account_health"], "healthy")

    def test_integrations_stale_invites_backup_5030_5020_and_expiry(self) -> None:
        import json as _json
        from teamctl import config as team_config
        from src.integrations import (
            backup_database_and_config,
            check_workspace_expiry_and_downgrade,
            cleanup_stale_pending_invites,
            restock_from_fetcher5020,
            sync_materials_to_porter5030,
        )

        # 1. Backup (ensure DB file is initialized first)
        self.db.stats()
        cfg_file = self.tmp / "team_cfg.json"
        cfg_file.write_text(_json.dumps({"active": "m1", "accounts": {"m1": {"account_id": "ws-old", "plan_type": "team", "enabled": True}}}), encoding="utf-8")
        with patch.object(team_config, "CONFIG_FILE", cfg_file):
            bk = backup_database_and_config(self.settings, retain_days=7)
        self.assertTrue(bk["ok"])
        self.assertTrue(Path(bk["db_backup"]).is_file())
        self.assertTrue(Path(bk["config_backup"]).is_file())

        # 2. Stale pending invite cleanup (revokes dead email + old invite, keeps fresh healthy invite)
        self.db.import_lines("deadinv@example.com----P1----JBSWY3DPEHPK3PXP\nfresh@example.com----P2----JBSWY3DPEHPK3PXP")
        dead_a = self.db.get_account_by_email("deadinv@example.com")
        self.db.update_fields(dead_a["id"], account_health="abnormal")
        self.db.upsert_mother_snapshot(
            {
                "profile": "m1",
                "account_id": "ws-old",
                "enabled": True,
                "plan_type": "team",
                "invites": [
                    {"email_address": "deadinv@example.com", "created_time": "2099-01-01T00:00:00Z"},
                    {"email_address": "old@example.com", "created_time": "2020-01-01T00:00:00Z"},
                    {"email_address": "fresh@example.com", "created_time": "2099-01-01T00:00:00Z"},
                ],
            }
        )
        revoked_calls: list[list[str]] = []

        def fake_clear(prof, settings, router=None, db=None, emails=None):
            revoked_calls.append(list(emails or []))
            return {"revoked": len(emails or [])}

        with patch.object(team_config, "CONFIG_FILE", cfg_file), patch.object(team_config, "CONFIG_DIR", self.tmp):
            r_inv = cleanup_stale_pending_invites(self.settings, self.db, max_age_minutes=10, clear_fn=fake_clear)
        self.assertEqual(r_inv["revoked"], 2)
        self.assertEqual(set(revoked_calls[0]), {"deadinv@example.com", "old@example.com"})

        # 3. 5030 material sync
        self.settings.update_env({"PORTER_5030_BASE": "http://127.0.0.1:5030"})
        posted: list[dict] = []

        class FakeSess:
            def post(self, url, json=None, data=None, timeout=10.0):
                if "/api/accounts/import" in url:
                    posted.append(json)
                    return SimpleNamespace(status_code=200, json=lambda: {"added": 1, "updated": 0}, text="ok")
                return SimpleNamespace(status_code=200, json=lambda: {"ok": True}, text="ok")

            def get(self, url, timeout=10.0):
                if "/api/accounts?" in url:
                    return SimpleNamespace(status_code=200, json=lambda: {"accounts": [{"id": "a99", "email": "new5020@example.com", "status": "success"}]})
                return SimpleNamespace(status_code=200, json=lambda: {"line": "new5020@example.com----P9----JBSWY3DPEHPK3PXP"})

        r_5030 = sync_materials_to_porter5030(self.settings, self.db, force=True, http_session=FakeSess())
        self.assertTrue(r_5030["ok"])
        self.assertEqual(r_5030["synced"], 1)
        self.assertIn("fresh@example.com----P2----JBSWY3DPEHPK3PXP", posted[0]["text"])
        self.assertNotIn("deadinv@example.com", posted[0]["text"])

        # 4. 5020 auto-restock
        self.settings.update_env({"FETCHER_5020_BASE": "http://127.0.0.1:5020"})
        r_5020 = restock_from_fetcher5020(self.settings, self.db, max_pull=2, http_session=FakeSess())
        self.assertTrue(r_5020["ok"])
        self.assertEqual(r_5020["imported"], 1)
        self.assertIsNotNone(self.db.get_account_by_email("new5020@example.com"))

        # 5. Workspace downgraded to free -> auto-decommission
        self.db.upsert_mother_snapshot({"profile": "m1", "account_id": "ws-old", "enabled": True, "plan_type": "free"})
        with patch.object(team_config, "CONFIG_FILE", cfg_file), patch.object(team_config, "CONFIG_DIR", self.tmp):
            r_exp = check_workspace_expiry_and_downgrade(self.settings, self.db)
        self.assertEqual(r_exp["decommissioned"], ["ws-old"])
        self.assertFalse(_json.loads(cfg_file.read_text(encoding="utf-8"))["accounts"]["m1"]["enabled"])

    def test_guardrails_offpeak_and_donor_recovery(self) -> None:
        from datetime import datetime as _dt
        from src.integrations import is_within_offpeak_window, retry_cooled_donor_accounts

        # 1. Off-peak window (same-day and overnight)
        self.assertTrue(is_within_offpeak_window("", _dt(2026, 12, 17, 14, 0)))
        self.assertTrue(is_within_offpeak_window("02:00-07:00", _dt(2026, 12, 17, 3, 30)))
        self.assertFalse(is_within_offpeak_window("02:00-07:00", _dt(2026, 12, 17, 14, 0)))
        self.assertTrue(is_within_offpeak_window("23:00-06:00", _dt(2026, 12, 17, 23, 30)))
        self.assertTrue(is_within_offpeak_window("23:00-06:00", _dt(2026, 12, 18, 5, 0)))
        self.assertFalse(is_within_offpeak_window("23:00-06:00", _dt(2026, 12, 17, 12, 0)))

        # 2. Kick circuit-breaker caps kicks per cycle
        self.settings.update_env({"AUTO_MAX_KICK_PER_CYCLE": "2"})
        kicked_targets: list[str] = []

        def fake_kick(prof, target, settings, router=None, db=None):
            kicked_targets.append(target)
            return {"ok": True}

        eng = MatrixEngine(self.settings, self.db, kick_fn=fake_kick)
        fake_rows = [{"email": f"u{i}@example.com", "workspace_id": "ws-1"} for i in range(4)]
        with patch("src.matrix_engine.pick_mother_candidates", return_value=["m1"]):
            res_k = eng._kick_seat_rows(fake_rows, keep_last_owner=False)
        self.assertTrue(res_k["circuit_broken"])
        self.assertEqual(res_k["kicked"], 2)
        self.assertEqual(len(kicked_targets), 2)

        # 3. Donor cooldown recovery
        self.db.import_lines("donor_ok@example.com----P1----JBSWY3DPEHPK3PXP")
        da = self.db.get_account_by_email("donor_ok@example.com")
        self.db.update_fields(da["id"], account_health="abnormal", status="failed", error_code="email_otp_required")
        eng2 = MatrixEngine(
            self.settings,
            self.db,
            login_discover_fn=lambda **kw: {"access_token": "tok-new", "discovered_workspaces": []},
        )
        r_don = retry_cooled_donor_accounts(self.settings, self.db, eng2, cooldown_hours=0.0)
        self.assertEqual(r_don["recovered"], 1)
        self.assertEqual(self.db.get_account_by_email("donor_ok@example.com")["account_health"], "healthy")


if __name__ == "__main__":
    unittest.main()
