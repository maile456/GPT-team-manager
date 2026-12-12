"""Tests for AccountKind domain classification, proxy retry service, and 5-phase SeatReconciler."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from teamctl import config as team_config
from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError

from src.config import load_settings
from src.db import AccountDB
from src.domain import AccountKind, classify_account, is_paid_plan
from src.matrix_engine import MatrixEngine
from src.reconciler import SeatReconciler
from src.services.proxy_service import run_with_proxy_retry
from src.webapp import create_app


class ReconcilerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.settings = load_settings(self.tmp_path)
        self.db = AccountDB(self.settings.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_domain_classification_and_db_filters(self) -> None:
        self.assertTrue(is_paid_plan("team"))
        self.assertTrue(is_paid_plan("chatgptteamplan"))
        self.assertFalse(is_paid_plan("free"))

        self.db.import_lines(
            "\n".join(
                [
                    "worker@example.com----P1----JBSWY3DPEHPK3PXP",
                    "donor@example.com----P2----JBSWY3DPEHPK3PXP",
                    "pending@example.com----P3----JBSWY3DPEHPK3PXP",
                    "dead@example.com----P4----JBSWY3DPEHPK3PXP",
                ]
            )
        )
        w = self.db.get_account_by_email("worker@example.com")
        d = self.db.get_account_by_email("donor@example.com")
        p = self.db.get_account_by_email("pending@example.com")
        x = self.db.get_account_by_email("dead@example.com")

        self.db.update_fields(w["id"], sms_ok=1, access_token="t1", refresh_token="r1")
        self.db.update_fields(d["id"], login_ok=1, team_account_id="ws-d", account_health="oauth_blocked")
        self.db.update_fields(p["id"], status="failed", error_code="rate_limited", account_health="healthy")
        self.db.update_fields(x["id"], status="failed", error_code="password_incorrect", account_health="abnormal")

        self.assertEqual(classify_account(self.db.get_account(w["id"])), AccountKind.WORKER)
        self.assertEqual(classify_account(self.db.get_account(d["id"])), AccountKind.DONOR)
        self.assertEqual(classify_account(self.db.get_account(p["id"])), AccountKind.PENDING)
        self.assertEqual(classify_account(self.db.get_account(x["id"])), AccountKind.DEAD)

        st = self.db.stats()
        self.assertEqual(st["worker_count"], 1)
        self.assertEqual(st["donor_count"], 1)
        self.assertEqual(st["pending_count"], 1)
        self.assertEqual(st["dead_count"], 1)

        self.assertEqual([r["email"] for r in self.db.list_accounts(filter_mode="worker")], ["worker@example.com"])
        self.assertEqual([r["email"] for r in self.db.list_accounts(filter_mode="donor")], ["donor@example.com"])
        self.assertEqual([r["email"] for r in self.db.list_accounts(filter_mode="pending")], ["pending@example.com"])
        self.assertEqual([r["email"] for r in self.db.list_accounts(filter_mode="dead")], ["dead@example.com"])

    def test_proxy_service_rotates_and_recovers(self) -> None:
        tried: list[str] = []

        def flaky(px: str) -> str:
            tried.append(px)
            if px == "http://127.0.0.1:31100":
                raise ProtocolError("429 rate limited", code="rate_limited", status=429, retryable=True)
            return f"ok:{px}"

        val, used = run_with_proxy_retry(
            flaky,
            proxy_pool=["http://127.0.0.1:31100", "http://127.0.0.1:31101"],
            retry_limit=1,
        )
        self.assertEqual(val, "ok:http://127.0.0.1:31101")
        self.assertEqual(used, "http://127.0.0.1:31101")
        self.assertEqual(tried, ["http://127.0.0.1:31100", "http://127.0.0.1:31101"])

    def test_reconciler_5_phase_handover_refill_and_clean_dead(self) -> None:
        cfg_dir = self.tmp_path / "cfg_rec"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps({"active": "", "accounts": {}}), encoding="utf-8")

        self.db.import_lines(
            "\n".join(
                [
                    "worker1@example.com----P1----JBSWY3DPEHPK3PXP",
                    "worker2@example.com----P2----JBSWY3DPEHPK3PXP",
                    "donor1@example.com----P3----JBSWY3DPEHPK3PXP",
                    "dead1@example.com----P4----JBSWY3DPEHPK3PXP",
                ]
            )
        )
        w1 = self.db.get_account_by_email("worker1@example.com")
        w2 = self.db.get_account_by_email("worker2@example.com")
        d1 = self.db.get_account_by_email("donor1@example.com")
        x1 = self.db.get_account_by_email("dead1@example.com")
        self.db.update_fields(w1["id"], sms_ok=1, login_ok=1, web_access_token="web-w1", access_token="o-w1", refresh_token="r-w1", is_protected=1)
        self.db.update_fields(w2["id"], sms_ok=1, login_ok=1, web_access_token="web-w2", access_token="o-w2", refresh_token="r-w2")
        self.db.update_fields(x1["id"], status="failed", error_code="password_incorrect", account_health="abnormal")

        ws_members: dict[str, list[dict[str, str]]] = {
            "ws-donor": [
                {"user_id": "u-d1", "email": "donor1@example.com", "role": "account-owner"},
                {"user_id": "u-ext", "email": "external@dr.com", "role": "account-owner"},
            ]
        }

        def fake_login_discover(**kwargs):
            em = kwargs["email"].casefold()
            if em == "donor1@example.com":
                return {
                    "access_token": "web-d1",
                    "session_token": "sess-d1",
                    "discovered_workspaces": [
                        {"account_id": "ws-donor", "plan_type": "team", "name": "DonorWS", "role": "account-owner", "is_deactivated": False},
                        {"account_id": "ws-free-ignored", "plan_type": "free", "name": "Free", "role": "", "is_deactivated": False},
                    ],
                }
            return {"access_token": f"web-{em}", "session_token": "", "discovered_workspaces": []}

        def fake_sync(prof, settings, db, router=None):
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg.get("account_id") or "")
            mems = list(ws_members.get(wid) or [])
            snap = {
                "profile": prof,
                "email": p_cfg.get("email") or "",
                "account_id": wid,
                "protected": bool(p_cfg.get("protected", False)),
                "enabled": True,
                "plan_type": "team",
                "seats_used": len(mems),
                "seats_entitled": 3,
                "pending_invites": 0,
                "token_status": "valid",
                "members": mems,
                "invites": [],
                "synced_at": "2026-12-13T00:00:00Z",
            }
            db.upsert_mother_snapshot(snap)
            return snap

        def fake_join(**kwargs):
            prof = kwargs["mother_profile"]
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg["account_id"])
            em = kwargs["child"]["email"].casefold()
            if not any(m["email"] == em for m in ws_members[wid]):
                ws_members[wid].append({"user_id": f"u-{em}", "email": em, "role": "account-owner"})
            return {"team_profile": prof, "team_account_id": wid, "team_user_id": f"u-{em}", "team_role": "account-owner"}

        def fake_oauth(**kwargs):
            em = kwargs["email"].casefold()
            wid = kwargs.get("target_workspace_id") or "ws-donor"
            if em == "donor1@example.com":
                raise ProtocolError("email_otp_send", code="email_otp_required", retryable=False)
            return CodexOAuthResult(
                email=em,
                access_token=f"tok-{em}-{wid}",
                refresh_token=f"rt-{em}-{wid}",
                id_token=f"id-{em}-{wid}",
                account_id=wid,
                plan_type="team",
                expires_at="2027-01-01T00:00:00Z",
                last_refresh="2026-12-13T00:00:00Z",
            )

        def fake_quota(*, access_token: str, chatgpt_account_id: str = "", proxy: str = ""):
            return {
                "ok": True,
                "plan_type": "team",
                "allowed": True,
                "limit_reached": False,
                "primary": {"remaining_percent": 100, "reset_at": 1800000000},
                "secondary": {"remaining_percent": 100, "reset_at": 1800500000},
                "checked_at": "2026-12-13T00:00:00Z",
            }

        def fake_kick(prof, target, settings, router=None, db=None):
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg["account_id"])
            ws_members[wid] = [m for m in ws_members[wid] if m["email"].casefold() != target.casefold()]
            return {"ok": True}

        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
            patch("src.team_bridge.refresh_or_login_mother", side_effect=fake_sync),
        ):
            eng = MatrixEngine(
                self.settings,
                self.db,
                login_discover_fn=fake_login_discover,
                join_owner_fn=fake_join,
                oauth_fetcher=fake_oauth,
                quota_fn=fake_quota,
                kick_fn=fake_kick,
                sync_mother_fn=fake_sync,
            )
            rec = SeatReconciler(self.settings, self.db, eng)
            res = rec.run_full(allow_cross_join=True, concurrency=1)
            self.assertTrue(res["ok"])

            # donor1 discovered ws-donor (free workspace ignored!), Phase 3 pulled worker1 into the 1 free seat,
            # Phase 4 discovered donor1 is email_otp_required -> feedback loop handed ws-donor over to worker1,
            # exited donor1, and refilled the freed seat with worker2!
            final_emails = {m["email"] for m in ws_members["ws-donor"]}
            self.assertEqual(final_emails, {"worker1@example.com", "worker2@example.com", "external@dr.com"})
            d1_now = self.db.get_account(d1["id"])
            self.assertEqual(d1_now["account_kind"], "donor")
            self.assertEqual(d1_now["team_status"], "handed_over")

            # clean_dead_accounts removes dead1 without touching workers or donor
            c_res = rec.clean_dead_accounts()
            self.assertEqual(c_res["deleted"], 1)
            self.assertIsNone(self.db.get_account(x1["id"]))
            self.assertIsNotNone(self.db.get_account(w1["id"]))
            self.assertIsNotNone(self.db.get_account(d1["id"]))

            # Verify /api/state exposes worker_seat_count & reconciler status
            app = create_app(self.settings, db=self.db, matrix_engine=eng, start_proxy_chain=False, start_auto_manager=False)
            client = app.test_client()
            st_resp = client.get("/api/state").get_json()
            self.assertIn("reconciler", st_resp)
            ws_item = next(w for w in st_resp["workspaces"] if w["account_id"] == "ws-donor")
            self.assertEqual(ws_item["worker_seat_count"], 2)

    def test_config_concurrent_save_profile_thread_safe(self) -> None:
        import threading

        cfg_dir = self.tmp_path / "cfg_conc"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps({"active": "", "accounts": {}}), encoding="utf-8")

        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for step in range(4):
                    team_config.save_profile(
                        {"name": f"prof_{idx}", "email": f"u{idx}@example.com", "account_id": f"ws-{idx}", "step": step},
                        set_active=False,
                    )
            except Exception as exc:
                errors.append(exc)

        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
        ):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            data = team_config.load_all()
            self.assertEqual(len(data["accounts"]), 8)
            for i in range(8):
                self.assertEqual(data["accounts"][f"prof_{i}"]["step"], 3)

    def test_webapp_mutex_and_export_bundle_filters(self) -> None:
        self.db.import_lines(
            "\n".join(
                [
                    "good@example.com----P1----JBSWY3DPEHPK3PXP",
                    "free@example.com----P2----JBSWY3DPEHPK3PXP",
                    "dead@example.com----P3----JBSWY3DPEHPK3PXP",
                    "donor@example.com----P4----JBSWY3DPEHPK3PXP",
                ]
            )
        )
        good = self.db.get_account_by_email("good@example.com")
        free = self.db.get_account_by_email("free@example.com")
        dead = self.db.get_account_by_email("dead@example.com")
        donor = self.db.get_account_by_email("donor@example.com")

        self.db.update_fields(
            good["id"], sms_ok=1, access_token="at-good", refresh_token="rt-good",
            id_token="id-good", team_account_id="ws-paid", plan_type="team",
        )
        self.db.update_fields(
            free["id"], sms_ok=1, access_token="at-free", refresh_token="rt-free",
            id_token="id-free", team_account_id="ws-free", plan_type="free",
        )
        self.db.update_fields(
            dead["id"], sms_ok=0, access_token="at-dead", refresh_token="rt-dead",
            id_token="id-dead", team_account_id="ws-paid", plan_type="team",
            status="failed", error_code="password_incorrect", account_health="abnormal",
        )
        self.db.update_fields(
            donor["id"], sms_ok=0, login_ok=1, access_token="at-donor", refresh_token="rt-donor",
            id_token="id-donor", team_account_id="ws-paid", plan_type="team",
            account_health="oauth_blocked",
        )

        app = create_app(self.settings, db=self.db, start_proxy_chain=False, start_auto_manager=False)
        client = app.test_client()

        # Export filters out free, dead, donor
        for fmt in ("codex_auth", "sub2api", "refresh_tokens"):
            resp = client.post("/api/export/bundle", json={"format": fmt})
            self.assertEqual(resp.status_code, 200)
            payload = resp.get_json()
            self.assertEqual(payload["count"], 1, f"format={fmt} should only export good worker")
            self.assertIn("good@example.com", payload["content"] if fmt != "refresh_tokens" else "good@example.com")
            self.assertNotIn("rt-free", payload["content"])
            self.assertNotIn("rt-dead", payload["content"])
            self.assertNotIn("rt-donor", payload["content"])

        # Mutual exclusion: when reconciler is running, /api/tasks/start and /api/tasks/single return 409
        with patch.object(SeatReconciler, "status", return_value={"active": True}):
            r1 = client.post("/api/tasks/start", json={"mode": "pipeline", "ids": [good["id"]]})
            self.assertEqual(r1.status_code, 409)
            r2 = client.post(f"/api/tasks/single/{good['id']}", json={"mode": "quota"})
            self.assertEqual(r2.status_code, 409)

        # Mutual exclusion: when scheduler is running, /api/reconcile/run returns 409
        from src.scheduler import TeamBatchScheduler

        with patch.object(TeamBatchScheduler, "batch_state", return_value={"active": True}):
            r3 = client.post("/api/reconcile/run", json={})
            self.assertEqual(r3.status_code, 409)

    def test_delete_mothers_orphan_cleanup_and_last_owner_kick_guard(self) -> None:
        from unittest.mock import MagicMock
        from src.team_bridge import delete_mothers, mother_kick_member

        cfg_dir = self.tmp_path / "cfg_del"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "p1",
                    "accounts": {
                        "p1": {"email": "owner1@example.com", "account_id": "ws-1", "enabled": True, "protected": False, "authorization": "Bearer tok"},
                        "p2": {"email": "owner2@example.com", "account_id": "ws-2", "enabled": True, "protected": False, "authorization": "Bearer tok"},
                        "p2b": {"email": "owner2b@example.com", "account_id": "ws-2", "enabled": True, "protected": False, "authorization": "Bearer tok"},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.db.upsert_workspace_meta("ws-1", alias="WS One")
        self.db.upsert_workspace_meta("ws-2", alias="WS Two")
        self.db.upsert_mother_snapshot({"profile": "p1", "email": "owner1@example.com", "account_id": "ws-1", "members": []})
        self.db.upsert_mother_snapshot({"profile": "p2", "email": "owner2@example.com", "account_id": "ws-2", "members": []})
        self.db.upsert_mother_snapshot({"profile": "p2b", "email": "owner2b@example.com", "account_id": "ws-2", "members": []})

        fake_api = MagicMock()
        fake_api.members.return_value = [{"user_id": "u-1", "email": "owner1@example.com", "role": "account-owner"}]

        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
            patch("src.team_bridge.TeamAPI", return_value=fake_api),
            patch("src.team_bridge._mother_identities", return_value=(set(), set())),
        ):
            # Kicking last enabled Owner of ws-1 must be blocked
            with self.assertRaises(ProtocolError) as ctx:
                mother_kick_member("p1", "owner1@example.com", self.settings, db=self.db)
            self.assertEqual(ctx.exception.code, "last_owner_protected")
            fake_api.remove_member.assert_not_called()

            # Deleting p1 removes ws-1 orphan workspace metadata; deleting p2 keeps ws-2 metadata because p2b remains
            res = delete_mothers(["p1", "p2"], self.settings, self.db)
            self.assertEqual(set(res["deleted"]), {"p1", "p2"})
            ws_meta = self.db.list_workspaces_meta()
            self.assertNotIn("ws-1", ws_meta)
            self.assertIn("ws-2", ws_meta)

    def test_handover_promotes_standard_user_and_breaks_full_seat_deadlock(self) -> None:
        cfg_dir = self.tmp_path / "cfg_ho"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "donor_promo",
                    "accounts": {
                        "donor_promo": {"email": "donor_p@example.com", "account_id": "ws-promo", "enabled": True, "protected": False, "auth_token": "tok-dp"},
                        "donor_full": {"email": "donor_f@example.com", "account_id": "ws-full", "enabled": True, "protected": False, "auth_token": "tok-df"},
                    },
                }
            ),
            encoding="utf-8",
        )

        self.db.import_lines(
            "\n".join(
                [
                    "donor_p@example.com----P1----JBSWY3DPEHPK3PXP",
                    "donor_f@example.com----P2----JBSWY3DPEHPK3PXP",
                    "worker_std@example.com----P3----JBSWY3DPEHPK3PXP",
                    "dead_seat@example.com----P4----JBSWY3DPEHPK3PXP",
                    "worker_out@example.com----P5----JBSWY3DPEHPK3PXP",
                ]
            )
        )
        dp = self.db.get_account_by_email("donor_p@example.com")
        df = self.db.get_account_by_email("donor_f@example.com")
        w_std = self.db.get_account_by_email("worker_std@example.com")
        dead_s = self.db.get_account_by_email("dead_seat@example.com")
        w_out = self.db.get_account_by_email("worker_out@example.com")

        self.db.update_fields(dp["id"], login_ok=1, web_access_token="web-dp", team_account_id="ws-promo", account_health="oauth_blocked")
        self.db.update_fields(df["id"], login_ok=1, web_access_token="web-df", team_account_id="ws-full", account_health="oauth_blocked")
        self.db.update_fields(w_std["id"], sms_ok=1, login_ok=1, web_access_token="web-wstd", access_token="at-wstd", refresh_token="rt-wstd")
        self.db.update_fields(dead_s["id"], status="failed", error_code="password_incorrect", account_health="abnormal")
        self.db.update_fields(w_out["id"], sms_ok=1, login_ok=1, web_access_token="web-wout", access_token="at-wout", refresh_token="rt-wout")

        ws_members: dict[str, list[dict[str, str]]] = {
            "ws-promo": [
                {"user_id": "u-dp", "email": "donor_p@example.com", "role": "account-owner"},
                {"user_id": "u-wstd", "email": "worker_std@example.com", "role": "standard-user"},
            ],
            "ws-full": [
                {"user_id": "u-df", "email": "donor_f@example.com", "role": "account-owner"},
                {"user_id": "u-dead", "email": "dead_seat@example.com", "role": "standard-user"},
            ],
        }
        promoted_profiles: list[str] = []

        def fake_sync(prof, settings, db, router=None):
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg.get("account_id") or "")
            mems = list(ws_members.get(wid) or [])
            snap = {
                "profile": prof,
                "email": p_cfg.get("email") or "",
                "account_id": wid,
                "protected": False,
                "enabled": True,
                "plan_type": "team",
                "seats_used": len(mems),
                "seats_entitled": 2,
                "pending_invites": 0,
                "token_status": "valid",
                "members": mems,
                "invites": [],
                "synced_at": "2026-12-13T00:00:00Z",
            }
            db.upsert_mother_snapshot(snap)
            return snap

        def fake_promote(prof, settings, router=None, db=None):
            promoted_profiles.append(prof)
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg.get("account_id") or "")
            for m in ws_members.get(wid) or []:
                m["role"] = "account-owner"
            return {"promoted": 1}

        def fake_join(**kwargs):
            prof = kwargs["mother_profile"]
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg["account_id"])
            em = kwargs["child"]["email"].casefold()
            ws_members[wid].append({"user_id": f"u-{em}", "email": em, "role": "account-owner"})
            return {"team_profile": prof, "team_account_id": wid, "team_user_id": f"u-{em}", "team_role": "account-owner"}

        def fake_kick(prof, target, settings, router=None, db=None):
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg["account_id"])
            ws_members[wid] = [m for m in ws_members[wid] if m["email"].casefold() != target.casefold()]
            return {"ok": True}

        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
        ):
            fake_sync("donor_promo", self.settings, self.db)
            fake_sync("donor_full", self.settings, self.db)

            eng = MatrixEngine(
                self.settings,
                self.db,
                join_owner_fn=fake_join,
                kick_fn=fake_kick,
                sync_mother_fn=fake_sync,
                promote_all_fn=fake_promote,
            )
            res = eng.handover_oauth_blocked_seats()
            self.assertEqual(res["handed_over"], 2)
            self.assertEqual(res["errors"], [])
            # Case A: worker_std was promoted from standard-user, took over ws-promo, and freed seat refilled with worker_out
            self.assertIn("donor_promo", promoted_profiles)
            self.assertEqual({m["email"] for m in ws_members["ws-promo"]}, {"worker_std@example.com", "worker_out@example.com"})
            # Case B: dead_seat was kicked to break 2/2 deadlock, worker_out & worker_std filled ws-full, donor_f exited
            self.assertEqual({m["email"] for m in ws_members["ws-full"]}, {"worker_out@example.com", "worker_std@example.com"})

    def test_invite_accept_failure_auto_revokes_and_clear_invites(self) -> None:
        from unittest.mock import MagicMock
        from src.team_bridge import ensure_child_joined_as_owner, mother_clear_pending_invites

        cfg_dir = self.tmp_path / "cfg_inv"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "m1",
                    "accounts": {
                        "m1": {"email": "owner@example.com", "account_id": "ws-inv", "enabled": True, "authorization": "Bearer tok"},
                    },
                }
            ),
            encoding="utf-8",
        )

        fake_api = MagicMock()
        fake_api.find_member.return_value = None
        fake_api.find_invite.return_value = None
        fake_api.invites.return_value = [
            {"email": "stale1@example.com", "id": "inv-1"},
            {"email": "stale2@example.com", "id": "inv-2"},
        ]

        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
            patch("src.team_bridge.TeamAPI", return_value=fake_api),
            patch("src.team_bridge._is_jwt_expired", return_value=False),
            patch(
                "src.team_bridge.accept_team_invite_as_child",
                side_effect=ProtocolError(
                    'HTTP 400: {"detail":{"code":"workspace_paid_seat_capacity_exhausted"}}',
                    code="accept_http_400",
                    status=400,
                ),
            ),
        ):
            with self.assertRaises(ProtocolError) as ctx:
                ensure_child_joined_as_owner(
                    child={"email": "child@example.com", "web_access_token": "tok-child"},
                    mother_profile="m1",
                    settings=self.settings,
                )
            self.assertEqual(ctx.exception.code, "workspace_seat_full")
            fake_api.revoke_invite.assert_called_once_with(email="child@example.com")

            fake_api.revoke_invite.reset_mock()
            res = mother_clear_pending_invites("m1", self.settings)
            self.assertEqual(res["revoked"], 2)
            self.assertEqual(fake_api.revoke_invite.call_count, 2)

    def test_fill_workspace_seats_respects_selected_account_ids(self) -> None:
        cfg_dir = self.tmp_path / "cfg_sel"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "m_sel",
                    "accounts": {
                        "m_sel": {"email": "owner@example.com", "account_id": "ws-sel", "enabled": True, "authorization": "Bearer tok"},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.db.import_lines("picked@example.com----P1----JBSWY3DPEHPK3PXP\nother@example.com----P2----JBSWY3DPEHPK3PXP")
        picked = self.db.get_account_by_email("picked@example.com")
        self.db.upsert_mother_snapshot(
            {
                "profile": "m_sel",
                "email": "owner@example.com",
                "account_id": "ws-sel",
                "enabled": True,
                "plan_type": "team",
                "seats_used": 1,
                "seats_entitled": 5,
                "pending_invites": 0,
                "token_status": "valid",
                "members": [{"user_id": "u-o", "email": "owner@example.com", "role": "account-owner"}],
                "invites": [],
                "synced_at": "2026-12-13T00:00:00Z",
            }
        )
        joined_emails: list[str] = []

        def fake_join(**kwargs):
            em = kwargs["child"]["email"].casefold()
            joined_emails.append(em)
            return {"team_profile": "m_sel", "team_account_id": "ws-sel", "team_user_id": f"u-{em}", "team_role": "account-owner"}

        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
        ):
            eng = MatrixEngine(self.settings, self.db, join_owner_fn=fake_join, sync_mother_fn=lambda *a, **k: {})
            res = eng.fill_workspace_seats(account_ids=[picked["id"]], concurrency=1)
            self.assertEqual(res["joined"], 1)
            self.assertEqual(joined_emails, ["picked@example.com"])


if __name__ == "__main__":
    unittest.main()
