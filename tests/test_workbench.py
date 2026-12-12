"""Tests for GPT Team Manager SQLite store, SMS/Team/Quota bridges, Scheduler pipeline, and Flask API."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import Settings
from src.db import AccountDB, parse_account_line_full
from src.scheduler import TeamBatchScheduler
from src.sms_bridge import SmsReceiverClient, SmsReceiverConfig, SmsVerifyOutcome
from src.team_bridge import (
    ensure_child_joined_as_owner,
    mother_kick_member,
    pick_mother_profile,
    query_codex_quota,
)
from src.webapp import create_app
from teamctl import config as team_config
from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError


def _make_settings(tmp: Path) -> Settings:
    data_dir = tmp / "data"
    log_dir = tmp / "logs"
    cfg_dir = tmp / "config"
    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        project_root=tmp,
        data_dir=data_dir,
        log_dir=log_dir,
        config_dir=cfg_dir,
        host="127.0.0.1",
        port=8787,
    )


class WorkbenchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.settings = _make_settings(self.tmp_path)
        self.db = AccountDB(self.settings.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_parse_and_db_import_masking(self) -> None:
        parsed = parse_account_line_full("Child1@Example.com----Pass!123----JBSWY3DPEHPK3PXP")
        self.assertIsNotNone(parsed)
        parsed5 = parse_account_line_full(
            "User5@icloud.com----RealPass16!----aux@mail.com extra----AuxPass123----JBSWY3DPEHPK3PXP"
        )
        self.assertEqual(parsed5[:3], ("User5@icloud.com", "RealPass16!", "JBSWY3DPEHPK3PXP"))
        parsed4_note = parse_account_line_full("User4@icloud.com----Pass4!----JBSWY3DPEHPK3PXP----https://otp.example/u")
        self.assertEqual(parsed4_note[:4], ("User4@icloud.com", "Pass4!", "JBSWY3DPEHPK3PXP", "https://otp.example/u"))
        res = self.db.import_lines("child1@example.com----Pass!123----JBSWY3DPEHPK3PXP\nbad-line\n")
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["skipped"], 1)

        masked = self.db.list_accounts(include_secrets=False)
        self.assertEqual(len(masked), 1)
        self.assertNotIn("password", masked[0])
        self.assertNotIn("totp_secret", masked[0])
        self.assertTrue(masked[0]["has_material"])

        full = self.db.get_account(masked[0]["id"], include_secrets=True)
        self.assertEqual(full["totp_secret"], "JBSWY3DPEHPK3PXP")

    def test_sms_receiver_client_flow(self) -> None:
        class FakeResp:
            def __init__(self, status_code: int, data: dict):
                self.status_code = status_code
                self._data = data
                self.text = json.dumps(data)

            def json(self):
                return self._data

        class FakeSession:
            def __init__(self):
                self.calls = []
                self.status_polls = 0

            def request(self, method, url, json=None, timeout=20.0):
                self.calls.append((method, url))
                if url.endswith("/api/accounts/import"):
                    return FakeResp(200, {"ok": True, "added": 1})
                if url.endswith("/api/v1/integration/accounts/submit"):
                    return FakeResp(200, {"ok": True, "account_id": "sms_1", "credential_ready": False})
                if "/api/v1/integration/accounts/status" in url:
                    self.status_polls += 1
                    ready = self.status_polls >= 2
                    return FakeResp(
                        200,
                        {
                            "ok": True,
                            "account_id": "sms_1",
                            "status": "success" if ready else "running",
                            "credential_ready": ready,
                            "phone_number": "+14155550199" if ready else "",
                        },
                    )
                return FakeResp(404, {"ok": False})

            def get(self, url, timeout=20.0):
                self.calls.append(("GET", url))
                return FakeResp(
                    200,
                    {
                        "type": "codex",
                        "email": "c@example.com",
                        "access_token": "acc.tok.val",
                        "refresh_token": "ref.tok.val",
                        "id_token": "id.tok.val",
                        "account_id": "ws-personal-1",
                        "plan_type": "free",
                    },
                )

            def close(self):
                pass

        client = SmsReceiverClient(
            SmsReceiverConfig(api_base="http://127.0.0.1:5015", timeout=30.0, poll_interval=0.01),
            session=FakeSession(),
        )
        out = client.verify_account_and_fetch_oauth(
            email="c@example.com",
            password="pw",
            totp_secret="JBSWY3DPEHPK3PXP",
        )
        self.assertEqual(out.phone_number, "+14155550199")
        self.assertEqual(out.oauth.access_token, "acc.tok.val")
        self.assertEqual(out.oauth.refresh_token, "ref.tok.val")

    def test_sms_receiver_client_live_nested_schema_and_auth(self) -> None:
        class FakeResp:
            def __init__(self, status_code: int, data: dict):
                self.status_code = status_code
                self._data = data
                self.text = json.dumps(data)

            def json(self):
                return self._data

        class FakeSession:
            def __init__(self):
                self.authed = False
                self.polls = 0
                self.calls = []

            def post(self, url, json=None, timeout=15.0):
                self.calls.append(("POST", url, json))
                if url.endswith("/login") and (json or {}).get("password") == "maile123":
                    self.authed = True
                    return FakeResp(200, {"ok": True, "next": "/"})
                return FakeResp(401, {"ok": False, "error": "管理员密码错误"})

            def get(self, url, timeout=20.0):
                self.calls.append(("GET", url, None))
                if url.endswith("/health"):
                    return FakeResp(200, {"ok": True})
                if not self.authed:
                    return FakeResp(401, {"ok": False, "error": "请先登录管理员控制台"})
                if "/api/accounts?" in url:
                    return FakeResp(
                        200,
                        {
                            "ok": True,
                            "items": [{"id": "acc_99", "email": "u@icloud.com", "credential_id": "cred_88"}],
                        },
                    )
                if "/api/accounts/acc_99/credential/download" in url:
                    return FakeResp(
                        200,
                        {
                            "type": "codex",
                            "email": "u@icloud.com",
                            "access_token": "acc.live",
                            "refresh_token": "ref.live",
                            "id_token": "id.live",
                            "account_id": "ws-live-1",
                            "plan_type": "plus",
                        },
                    )
                return FakeResp(404, {"ok": False})

            def request(self, method, url, json=None, timeout=20.0):
                self.calls.append((method, url, json))
                if not self.authed:
                    return FakeResp(401, {"ok": False, "error": "请先登录管理员控制台"})
                if url.endswith("/api/accounts/import"):
                    if (json or {}).get("source") != "password_totp":
                        return FakeResp(400, {"ok": False, "error": "invalid source"})
                    return FakeResp(200, {"ok": True, "inserted": 1})
                if url.endswith("/api/v1/integration/accounts/submit"):
                    return FakeResp(
                        202,
                        {
                            "ok": True,
                            "started": True,
                            "account": {"email": "u@icloud.com", "state": "queued", "credential_ready": False},
                        },
                    )
                if "/api/v1/integration/accounts/status" in url:
                    self.polls += 1
                    ready = self.polls >= 2
                    return FakeResp(
                        200,
                        {
                            "ok": True,
                            "account": {
                                "email": "u@icloud.com",
                                "state": "ready" if ready else "running",
                                "credential_ready": ready,
                                "phone_number": "+12025550101" if ready else "",
                                "task": {"stage": "完成" if ready else "接码中", "message": ""},
                            },
                        },
                    )
                if "/api/accounts?" in url:
                    return FakeResp(
                        200,
                        {
                            "ok": True,
                            "items": [
                                {
                                    "id": "acc_99",
                                    "email": "u@icloud.com",
                                    "credential_id": "cred_88",
                                    "phone_number": "+12025550101",
                                }
                            ],
                        },
                    )
                return FakeResp(404, {"ok": False})

            def close(self):
                pass

        client = SmsReceiverClient(
            SmsReceiverConfig(api_base="http://127.0.0.1:5015", auth_code="maile123", timeout=30.0, poll_interval=0.01),
            session=FakeSession(),
        )
        p = client.probe()
        self.assertTrue(p["ok"], p)
        self.assertTrue(p.get("authenticated"))
        out = client.verify_account_and_fetch_oauth(
            email="u@icloud.com",
            password="pw",
            totp_secret="JBSWY3DPEHPK3PXP",
        )
        self.assertEqual(out.sms_account_id, "acc_99")
        self.assertEqual(out.phone_number, "+12025550101")
        self.assertEqual(out.oauth.access_token, "acc.live")

    def test_protected_mother_cannot_be_kicked(self) -> None:
        fake_cfg = {
            "active": "main",
            "accounts": {
                "main": {"email": "mother1@example.com", "account_id": "acc-1", "authorization": "Bearer m1", "protected": True},
                "alt2": {"email": "mother2@example.com", "account_id": "acc-2", "authorization": "Bearer m2", "protected": True},
            },
        }
        with (
            patch.object(team_config, "load_all", return_value=fake_cfg),
            patch.object(team_config, "load_profile", return_value=fake_cfg["accounts"]["main"]),
            patch("src.team_bridge.TeamAPI") as mock_api_cls,
        ):
            mock_api = mock_api_cls.return_value
            mock_api.members.return_value = [
                {"user_id": "u-m2", "email": "mother2@example.com", "role": "account-owner"},
                {"user_id": "u-c1", "email": "child@example.com", "role": "account-owner"},
            ]
            with self.assertRaises(ProtocolError) as ctx:
                mother_kick_member("main", "mother2@example.com", self.settings)
            self.assertEqual(ctx.exception.code, "protected_mother")
            mock_api.remove_member.assert_not_called()

            res = mother_kick_member("main", "child@example.com", self.settings)
            self.assertTrue(res["ok"])
            mock_api.remove_member.assert_called_once_with("u-c1")

    def test_query_codex_quota(self) -> None:
        fake_resp = SimpleNamespace(
            status_code=200,
            text="{}",
            json=lambda: {
                "plan_type": "team",
                "rate_limit": {
                    "allowed": True,
                    "limit_reached": False,
                    "primary_window": {"used_percent": 20, "reset_at": 1800000000},
                    "secondary_window": {"used_percent": 5, "reset_at": 1800500000},
                },
            },
        )

        class FakeSess:
            def get(self, url, **kwargs):
                return fake_resp

            def close(self):
                pass

        with patch("src.team_bridge.cffi_requests.Session", return_value=FakeSess()):
            q = query_codex_quota(access_token="tok", chatgpt_account_id="ws-team-1")
        self.assertEqual(q["plan_type"], "team")
        self.assertEqual(q["primary"]["remaining_percent"], 80)
        self.assertEqual(q["secondary"]["remaining_percent"], 95)

    def test_scheduler_full_pipeline_and_flask_routes(self) -> None:
        self.db.import_lines("pipe@example.com----OldPass----JBSWY3DPEHPK3PXP", target_mother="main")
        acc_id = self.db.list_accounts()[0]["id"]

        step_order: list[str] = []

        def fake_rebind(**kwargs):
            step_order.append("rebind")
            kwargs["on_enrolled"]("NEWSECRET234567A")
            kwargs["on_activated"]("NEWSECRET234567A")
            return SimpleNamespace(old_totp_secret="JBSWY3DPEHPK3PXP", new_totp_secret="NEWSECRET234567A")

        def fake_login_discover(**kwargs):
            step_order.append("login_discover")
            return {"access_token": "web-tok-1", "session_token": "sess-1", "discovered_workspaces": []}

        def fake_oauth_fetcher(**kwargs):
            step_order.append("sms_oauth")
            ws = kwargs.get("target_workspace_id") or "ws-personal"
            return CodexOAuthResult(
                email=kwargs["email"],
                access_token=f"acc-{ws}",
                refresh_token=f"rt-{ws}",
                id_token=f"id-{ws}",
                account_id=ws,
                plan_type="team" if ws == "ws-team-main" else "free",
                expires_at="2027-01-01T00:00:00Z",
                last_refresh="2026-12-12T00:00:00Z",
            )

        def fake_join_owner(**kwargs):
            step_order.append("join_team")
            return {
                "team_profile": "main",
                "team_account_id": "ws-team-main",
                "team_user_id": "u-pipe-1",
                "team_role": "account-owner",
            }

        def fake_quota(**kwargs):
            step_order.append("quota")
            return {
                "ok": True,
                "plan_type": "team",
                "allowed": True,
                "limit_reached": False,
                "primary": {"remaining_percent": 92, "reset_at": 1800001000},
                "secondary": {"remaining_percent": 88, "reset_at": 1800501000},
                "checked_at": "2026-12-12T10:00:00Z",
            }

        sched = TeamBatchScheduler(
            self.settings,
            self.db,
            rebind_fn=fake_rebind,
            login_discover_fn=fake_login_discover,
            oauth_fetcher=fake_oauth_fetcher,
            join_owner_fn=fake_join_owner,
            quota_fn=fake_quota,
        )
        fake_cfg = {
            "active": "main",
            "accounts": {
                "main": {"email": "mother1@example.com", "account_id": "ws-team-main", "authorization": "Bearer m1", "protected": True},
                "alt2": {"email": "mother2@example.com", "account_id": "ws-team-alt2", "authorization": "Bearer m2", "protected": True},
            },
        }
        with patch.object(team_config, "load_all", return_value=fake_cfg):
            sched.start_items([acc_id], mode="pipeline", target_mother="main", concurrency=1, retry_limit=0)
            for _ in range(50):
                if not sched.batch_state()["active"]:
                    break
                time.sleep(0.05)

        final = self.db.get_account(acc_id, include_secrets=True)
        self.assertEqual(final["status"], "success", msg=f"logs={final.get('logs')} msg={final.get('message')}")
        self.assertEqual(step_order, ["login_discover", "join_team", "sms_oauth", "quota"])
        self.assertEqual(final["totp_secret"], "JBSWY3DPEHPK3PXP")
        self.assertEqual(final["rebind_ok"], 0)
        self.assertEqual(final["login_ok"], 1)
        self.assertEqual(final["sms_ok"], 1)
        self.assertEqual(final["joined_ok"], 1)
        self.assertEqual(final["owner_ok"], 1)
        self.assertEqual(final["quota_ok"], 1)
        self.assertEqual(final["quota_5h_pct"], 92)
        self.assertEqual(final["chatgpt_account_id"], "ws-team-main")

        # Also verify explicit rebind_2fa=True rotates 2FA cleanly
        with patch.object(team_config, "load_all", return_value=fake_cfg):
            sched.start_items([acc_id], mode="pipeline", target_mother="main", rebind_2fa=True, concurrency=1, retry_limit=0)
            for _ in range(50):
                if not sched.batch_state()["active"]:
                    break
                time.sleep(0.05)
        final_reb = self.db.get_account(acc_id, include_secrets=True)
        self.assertEqual(final_reb["totp_secret"], "NEWSECRET234567A")
        self.assertEqual(final_reb["rebind_ok"], 1)

        app = create_app(self.settings, db=self.db, scheduler=sched, start_proxy_chain=False)
        client = app.test_client()
        with patch.object(team_config, "load_all", return_value=fake_cfg):
            r_health = client.get("/health")
            self.assertEqual(r_health.status_code, 200)
            r_state = client.get("/api/state")
            self.assertEqual(r_state.status_code, 200)
            self.assertEqual(len(r_state.get_json()["mothers"]), 2)

            r_rev = client.post(f"/api/accounts/{acc_id}/reveal")
            self.assertEqual(r_rev.status_code, 200, msg=str(r_rev.get_json()))
            self.assertEqual(r_rev.get_json()["totp_secret"], "NEWSECRET234567A")

            r_exp = client.post(
                "/api/export/bundle",
                json={"format": "codex_auth", "ids": [acc_id], "mark_exported": True},
            )
            self.assertEqual(r_exp.status_code, 200)
            self.assertEqual(r_exp.get_json()["count"], 1)
            self.assertEqual(self.db.get_account(acc_id)["export_count"], 1)

    def test_rebind_failure_preserves_old_totp_and_rebind_ok_zero(self) -> None:
        self.db.import_lines("failrebind@example.com----Pass1----JBSWY3DPEHPK3PXP")
        acc_id = self.db.list_accounts()[0]["id"]

        def failing_rebind(**kwargs):
            kwargs["on_enrolled"]("CANDIDATENEW2345")
            raise ProtocolError("activate failed", code="rebind_http_400", retryable=False)

        sched = TeamBatchScheduler(self.settings, self.db, rebind_fn=failing_rebind)
        sched.start_items([acc_id], mode="rebind", concurrency=1, retry_limit=0)
        for _ in range(40):
            if not sched.batch_state()["active"]:
                break
            time.sleep(0.05)

        row = self.db.get_account(acc_id, include_secrets=True)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["totp_secret"], "JBSWY3DPEHPK3PXP")
        self.assertEqual(row["pending_totp_secret"], "CANDIDATENEW2345", msg=f"row={row}")
        self.assertEqual(row["rebind_ok"], 0)

    def test_join_team_respects_row_target_mother_over_auto(self) -> None:
        self.db.import_lines("rowtarget@example.com----Pass1----JBSWY3DPEHPK3PXP", target_mother="alt2")
        acc_id = self.db.list_accounts()[0]["id"]
        seen_mothers = []

        def fake_join_owner(**kwargs):
            seen_mothers.append(kwargs["mother_profile"])
            return {
                "team_profile": kwargs["mother_profile"],
                "team_account_id": "ws-alt2",
                "team_user_id": "u-alt2-1",
                "team_role": "account-owner",
            }

        sched = TeamBatchScheduler(self.settings, self.db, join_owner_fn=fake_join_owner)
        fake_cfg = {
            "active": "main",
            "accounts": {
                "main": {"email": "m1@example.com", "account_id": "ws-main", "authorization": "Bearer m1"},
                "alt2": {"email": "m2@example.com", "account_id": "ws-alt2", "authorization": "Bearer m2"},
            },
        }
        with patch.object(team_config, "load_all", return_value=fake_cfg):
            sched.start_items([acc_id], mode="join_team", target_mother="auto", concurrency=1, retry_limit=0)
            for _ in range(40):
                if not sched.batch_state()["active"]:
                    break
                time.sleep(0.05)

        self.assertEqual(seen_mothers, ["alt2"])
        self.assertEqual(self.db.get_account(acc_id)["team_profile"], "alt2")

    def test_ensure_child_joined_refreshes_on_401_and_returns_oauth(self) -> None:
        fake_cfg = {
            "active": "main",
            "accounts": {
                "main": {"email": "m1@example.com", "account_id": "ws-main", "authorization": "Bearer m1"},
            },
        }
        accept_calls = []

        def fake_accept(*, workspace_id, access_token, proxy="", timeout=30.0):
            accept_calls.append(access_token)
            if len(accept_calls) == 1:
                raise ProtocolError("expired", code="accept_http_401", status=401, retryable=True)
            return {"ok": True}

        refreshed = CodexOAuthResult(
            email="child@example.com",
            access_token="fresh-access",
            refresh_token="fresh-rt",
            id_token="fresh-id",
            account_id="ws-main",
            plan_type="team",
            expires_at="2027-01-01T00:00:00Z",
            last_refresh="2026-12-12T00:00:00Z",
        )
        with (
            patch.object(team_config, "load_all", return_value=fake_cfg),
            patch.object(team_config, "load_profile", return_value=fake_cfg["accounts"]["main"]),
            patch("src.team_bridge.TeamAPI") as mock_api_cls,
            patch("src.team_bridge.accept_team_invite_as_child", side_effect=fake_accept),
            patch("src.team_bridge.refresh_oauth_token", return_value=refreshed),
        ):
            mock_api = mock_api_cls.return_value
            mock_api.find_member.side_effect = [
                None,
                {"user_id": "u-c", "email": "child@example.com", "role": "standard-user"},
                {"user_id": "u-c", "email": "child@example.com", "role": "account-owner"},
            ]
            mock_api.find_invite.return_value = {"email": "child@example.com"}
            out = ensure_child_joined_as_owner(
                child={"email": "child@example.com", "access_token": "stale-tok", "refresh_token": "old-rt"},
                mother_profile="main",
                settings=self.settings,
            )
        self.assertEqual(accept_calls, ["stale-tok", "fresh-access"])
        self.assertEqual(out["team_role"], "account-owner")
        self.assertIs(out["new_oauth"], refreshed)

    def test_pick_mother_full_seats_raises_and_db_hardening(self) -> None:
        fake_cfg = {
            "active": "main",
            "accounts": {
                "main": {"email": "m1@example.com", "account_id": "ws-1"},
                "alt2": {"email": "m2@example.com", "account_id": "ws-2"},
            },
        }
        self.db.upsert_mother_snapshot({"profile": "main", "seats_used": 5, "seats_entitled": 5, "enabled": True})
        self.db.upsert_mother_snapshot({"profile": "alt2", "seats_used": 4, "seats_entitled": 5, "pending_invites": 1, "enabled": True})
        with patch.object(team_config, "load_all", return_value=fake_cfg):
            with self.assertRaises(ProtocolError) as ctx:
                pick_mother_profile(self.settings, self.db, preferred="auto")
            self.assertEqual(ctx.exception.code, "no_free_seats")

        # SQL LIKE wildcard escaping & skip_running delete guard
        self.db.import_lines("a_b@example.com----P1----JBSWY3DPEHPK3PXP\naxb@example.com----P2----JBSWY3DPEHPK3PXP")
        found = self.db.list_accounts(search="a_b")
        self.assertEqual([r["email"] for r in found], ["a_b@example.com"])

        running_id = found[0]["id"]
        self.db.update_fields(running_id, status="running")
        self.assertEqual(self.db.delete_accounts([running_id], skip_running=True), 0)
        self.assertIsNotNone(self.db.get_account(running_id))

        # Column allowlist guard
        with self.assertRaises(ValueError):
            self.db.update_fields(running_id, bogus_col="x")

    def test_export_mark_split_and_api_validation(self) -> None:
        self.db.import_lines("exp@example.com----P1----JBSWY3DPEHPK3PXP")
        aid = self.db.list_accounts()[0]["id"]
        self.db.update_fields(aid, access_token="t1", refresh_token="r1")
        app = create_app(self.settings, db=self.db, start_proxy_chain=False)
        client = app.test_client()

        r_prev = client.post("/api/export/bundle", json={"format": "codex_auth", "ids": [aid], "mark_exported": False})
        self.assertEqual(r_prev.status_code, 200)
        self.assertEqual(self.db.get_account(aid)["export_count"], 0)

        r_mark = client.post("/api/export/mark", json={"ids": [aid]})
        self.assertEqual(r_mark.status_code, 200)
        self.assertEqual(self.db.get_account(aid)["export_count"], 1)

        with patch.object(team_config, "load_all", return_value={"accounts": {}}):
            r_miss = client.post("/api/mothers/ghost/promote-all")
            self.assertEqual(r_miss.status_code, 404)

        r_bad = client.post("/api/tasks/start", json={"mode": "pipeline", "ids": [aid], "concurrency": "abc"})
        self.assertEqual(r_bad.status_code, 400)

        self.db.append_log(aid, "trace line 1")
        r_logs = client.get(f"/api/accounts/{aid}/logs")
        self.assertEqual(r_logs.status_code, 200)
        self.assertTrue(any("trace line 1" in ln for ln in r_logs.get_json()["logs"]))

    def test_sentinel_pow_numba_parity(self) -> None:
        from teamctl.vendor.fingerprint import build_profile
        from teamctl.vendor.sentinel import fnv1a_hash, solve_proof_of_work

        prof = build_profile()
        token = solve_proof_of_work("seed-parity-check", "000", prof, device_id="dev-parity")
        self.assertTrue(token.endswith("~S"))
        self.assertLessEqual(fnv1a_hash("seed-parity-check" + token[:-2])[:3], "000")

    def test_mother_save_preserves_existing_token_when_blank(self) -> None:
        stored = {
            "active": "main",
            "accounts": {
                "main": {
                    "email": "old@example.com",
                    "account_id": "ws-old",
                    "authorization": "Bearer keep-me",
                    "session_token": "sess-keep",
                    "protected": True,
                }
            },
        }
        saved = {}

        def fake_save(prof, name):
            saved[name] = dict(prof)

        app = create_app(self.settings, db=self.db, start_proxy_chain=False)
        client = app.test_client()
        with (
            patch.object(team_config, "load_all", return_value=stored),
            patch.object(team_config, "load_profile", return_value=dict(stored["accounts"]["main"])),
            patch.object(team_config, "save_profile", side_effect=fake_save),
        ):
            r = client.post(
                "/api/mothers/save",
                json={"profile": "main", "email": "new@example.com", "authorization": "", "session_token": ""},
            )
            self.assertEqual(r.status_code, 200)
        self.assertEqual(saved["main"]["email"], "new@example.com")
        self.assertEqual(saved["main"]["authorization"], "Bearer keep-me")
        self.assertEqual(saved["main"]["session_token"], "sess-keep")

    def test_mother_batch_import_flags_and_protected_delete(self) -> None:
        from src.team_bridge import delete_mothers, import_mothers_text, update_mothers_flags

        cfg_dir = self.tmp_path / "cfg_mothers"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "main",
                    "accounts": {
                        "main": {"email": "m1@example.com", "account_id": "ws-1", "authorization": "Bearer m1", "protected": True, "enabled": True},
                    },
                }
            ),
            encoding="utf-8",
        )

        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
        ):
            app = create_app(self.settings, db=self.db, start_proxy_chain=False, start_auto_manager=False)
            client = app.test_client()

            text = "\n".join(
                [
                    "auto3@example.com----Pass3----JBSWY3DPEHPK3PXP",
                    "m4----owner4@example.com----Pass4----JBSWY3DPEHPK3PXP",
                    "m5----owner5@example.com----ws-5----Bearer tok5",
                    "badline",
                ]
            )
            r_imp = client.post("/api/mothers/import", json={"text": text, "protected": False, "enabled": True})
            self.assertEqual(r_imp.status_code, 200, msg=str(r_imp.get_json()))
            j_imp = r_imp.get_json()
            self.assertEqual(j_imp["added"], 3)
            self.assertEqual(j_imp["skipped"], 1)
            self.assertIn("m4", j_imp["profiles"])
            self.assertIn("m5", j_imp["profiles"])

            r_dis = client.post("/api/mothers/batch", json={"action": "disable", "profiles": ["m4"]})
            self.assertEqual(r_dis.status_code, 200)
            self.assertEqual(r_dis.get_json()["processed"], 1)
            loaded = team_config.load_all()
            self.assertFalse(loaded["accounts"]["m4"]["enabled"])

            # Delete refuses protected 'main' while removing unprotected 'm4' and snapshot
            self.db.upsert_mother_snapshot({"profile": "m4", "email": "owner4@example.com", "protected": False})
            r_del = client.post("/api/mothers/batch", json={"action": "delete", "profiles": ["main", "m4"]})
            self.assertEqual(r_del.status_code, 200)
            j_del = r_del.get_json()
            self.assertEqual(j_del["deleted"], ["m4"])
            self.assertEqual(j_del["skipped_protected"], ["main"])
            loaded_after = team_config.load_all()
            self.assertIn("main", loaded_after["accounts"])
            self.assertNotIn("m4", loaded_after["accounts"])
            self.assertNotIn("m4", {s["profile"] for s in self.db.list_mother_snapshots()})

    def test_auto_manager_cycle_and_routes(self) -> None:
        from src.auto_manager import AutoManager

        cfg_dir = self.tmp_path / "cfg_auto"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "main",
                    "accounts": {
                        "main": {
                            "email": "m1@example.com",
                            "account_id": "ws-1",
                            "authorization": "",
                            "session_token": "sess-1",
                            "protected": True,
                            "enabled": True,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.db.import_lines("autochild@example.com----Pass1----JBSWY3DPEHPK3PXP")
        child_id = self.db.list_accounts()[0]["id"]

        seen_syncs = []
        seen_refreshes = []
        seen_promotes = []
        started_batches = []

        def fake_sync(prof, settings, db, router=None):
            seen_syncs.append(prof)
            db.upsert_mother_snapshot(
                {
                    "profile": prof,
                    "email": "m1@example.com",
                    "account_id": "ws-1",
                    "protected": True,
                    "enabled": True,
                    "seats_used": 2,
                    "seats_entitled": 5,
                    "token_status": "valid",
                    "members": [{"user_id": "u-std", "email": "std@example.com", "role": "standard-user"}],
                }
            )
            return {"profile": prof}

        def fake_refresh(prof, settings, db, router=None):
            seen_refreshes.append(prof)
            return fake_sync(prof, settings, db, router=router)

        def fake_promote(prof, settings, router=None):
            seen_promotes.append(prof)
            return {"ok": True, "promoted": 1, "total": 1}

        sched = TeamBatchScheduler(self.settings, self.db)

        def _fake_start(ids, **kw):
            started_batches.append((ids, kw))
            return {"started": True, "queued": len(ids), "state": sched.batch_state()}

        with patch.object(sched, "start_items", side_effect=_fake_start):
            mgr = AutoManager(
                self.settings,
                self.db,
                sched,
                mother_sync_fn=fake_sync,
                mother_refresh_fn=fake_refresh,
                mother_promote_fn=fake_promote,
                start_thread=False,
            )
            with (
                patch.object(team_config, "CONFIG_FILE", cfg_file),
                patch.object(team_config, "CONFIG_DIR", cfg_dir),
            ):
                res = mgr.run_cycle()

        self.assertTrue(res["ok"], msg=str(res))
        self.assertEqual(seen_refreshes, ["main"])
        self.assertEqual(seen_promotes, ["main"])
        self.assertEqual(len(started_batches), 1)
        self.assertEqual(started_batches[0][0], [child_id])
        self.assertEqual(started_batches[0][1]["mode"], "pipeline")

        app = create_app(self.settings, db=self.db, scheduler=sched, auto_manager=mgr, start_proxy_chain=False, start_auto_manager=False)
        client = app.test_client()
        r_tog = client.post("/api/auto-manage/toggle", json={"enabled": True})
        self.assertEqual(r_tog.status_code, 200)
        self.assertTrue(r_tog.get_json()["auto_manage"]["enabled"])
        r_tog2 = client.post("/api/auto-manage/toggle", json={"enabled": False})
        self.assertEqual(r_tog2.status_code, 200)
        self.assertFalse(r_tog2.get_json()["auto_manage"]["enabled"])

    def test_seat_report_entitled_mapping_and_workspace_dedup(self) -> None:
        from src.auto_manager import AutoManager
        from src.team_bridge import build_workspaces_summary, pick_mother_candidates, sync_mother_snapshot

        cfg_dir = self.tmp_path / "cfg_ws_dedup"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "main",
                    "accounts": {
                        "main": {"email": "m1@example.com", "account_id": "ws-shared-1", "authorization": "Bearer m1", "protected": True, "enabled": True},
                        "alt2": {"email": "m2@example.com", "account_id": "ws-shared-1", "authorization": "Bearer m2", "protected": True, "enabled": True},
                        "ws2_m": {"email": "m3@example.com", "account_id": "ws-2", "authorization": "Bearer m3", "protected": True, "enabled": True},
                    },
                }
            ),
            encoding="utf-8",
        )

        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
            patch("src.team_bridge.TeamAPI") as mock_api_cls,
        ):
            mock_api = mock_api_cls.return_value
            mock_api.seat_report.return_value = {"plan": "team", "in_use": 3, "entitled": 5, "maximum_seats": 5}
            mock_api.members.return_value = [
                {"user_id": "u1", "email": "m1@example.com", "role": "account-owner"},
                {"user_id": "u2", "email": "m2@example.com", "role": "account-owner"},
                {"user_id": "u3", "email": "c1@example.com", "role": "account-owner"},
            ]
            mock_api.invites.return_value = []
            snap = sync_mother_snapshot("main", self.settings, self.db)
            self.assertEqual(snap["seats_used"], 3)
            self.assertEqual(snap["seats_entitled"], 5)
            self.assertEqual(snap["plan_type"], "team")

            # Seed snapshots for alt2 (same ws-shared-1) and ws2_m (different ws-2)
            self.db.upsert_mother_snapshot({**snap, "profile": "alt2", "email": "m2@example.com"})
            self.db.upsert_mother_snapshot({**snap, "profile": "ws2_m", "email": "m3@example.com", "account_id": "ws-2", "seats_used": 2, "seats_entitled": 5})

            ws_list, ws_stats = build_workspaces_summary(self.db.list_mother_snapshots())
            self.assertEqual(ws_stats["workspace_count"], 2)
            self.assertEqual(ws_stats["mother_count"], 3)
            self.assertEqual(ws_stats["seats_entitled"], 10)
            self.assertEqual(ws_stats["seats_used"], 5)
            self.assertEqual(ws_stats["seats_free"], 5)
            self.assertEqual(len(ws_list), 2)

            cands = pick_mother_candidates(self.settings, self.db, preferred="ws:ws-shared-1")
            self.assertEqual(set(cands), {"main", "alt2"})

            synced_calls = []
            mgr = AutoManager(
                self.settings,
                self.db,
                TeamBatchScheduler(self.settings, self.db),
                mother_sync_fn=lambda p, *a, **k: (synced_calls.append(p) or {"account_id": "ws-shared-1" if p in {"main", "alt2"} else "ws-2"}),
                mother_promote_fn=lambda *a, **k: {"ok": True, "promoted": 0},
                start_thread=False,
            )
            self.settings.update_env({"AUTO_PROCESS_CHILDREN": "0", "AUTO_PROMOTE_OWNERS": "0"})
            mgr.run_cycle()
            self.assertEqual(synced_calls, ["main", "ws2_m"])

    def test_scheduler_failover_and_workspace_routes(self) -> None:
        cfg_dir = self.tmp_path / "cfg_failover"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "main",
                    "accounts": {
                        "main": {"email": "m1@example.com", "account_id": "ws-shared-1", "authorization": "Bearer m1", "protected": True, "enabled": True},
                        "alt2": {"email": "m2@example.com", "account_id": "ws-shared-1", "authorization": "Bearer m2", "protected": True, "enabled": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.db.import_lines("c1@example.com----P1----JBSWY3DPEHPK3PXP\nc2@example.com----P2----JBSWY3DPEHPK3PXP")
        self.db.upsert_mother_snapshot({"profile": "main", "account_id": "ws-shared-1", "token_status": "valid", "synced_at": "2026-12-12T10:00:00Z", "enabled": True})
        self.db.upsert_mother_snapshot({"profile": "alt2", "account_id": "ws-shared-1", "token_status": "valid", "synced_at": "2026-12-12T09:00:00Z", "enabled": True})
        rows = self.db.list_accounts()
        c1_id = next(r["id"] for r in rows if r["email"] == "c1@example.com")
        c2_id = next(r["id"] for r in rows if r["email"] == "c2@example.com")
        self.db.update_fields(c2_id, team_account_id="ws-other", team_profile="other")

        tried = []

        def fake_join_failover(**kwargs):
            prof = kwargs["mother_profile"]
            tried.append(prof)
            if prof == "main":
                raise ProtocolError("main token expired", code="http_401", status=401, retryable=False)
            return {
                "team_profile": prof,
                "team_account_id": "ws-shared-1",
                "team_user_id": "u-c1",
                "team_role": "account-owner",
            }

        sched = TeamBatchScheduler(self.settings, self.db, join_owner_fn=fake_join_failover)
        with (
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
        ):
            sched.start_items([c1_id], mode="join_team", target_mother="ws:ws-shared-1", concurrency=1, retry_limit=0)
            for _ in range(40):
                if not sched.batch_state()["active"]:
                    break
                time.sleep(0.05)

            c1 = self.db.get_account(c1_id)
            self.assertEqual(tried, ["main", "alt2"])
            self.assertEqual(c1["team_profile"], "alt2")
            self.assertEqual(c1["team_account_id"], "ws-shared-1")
            self.assertEqual(c1["owner_ok"], 1)

            app = create_app(self.settings, db=self.db, scheduler=sched, start_proxy_chain=False, start_auto_manager=False)
            client = app.test_client()
            r_meta = client.post("/api/workspaces/meta", json={"account_id": "ws-shared-1", "alias": "US-主力"})
            self.assertEqual(r_meta.status_code, 200)
            self.assertEqual(r_meta.get_json()["workspaces"][0]["alias"], "US-主力")

            r_state = client.get("/api/state?workspace=ws-shared-1")
            self.assertEqual(r_state.status_code, 200)
            emails = [a["email"] for a in r_state.get_json()["accounts"]]
            self.assertEqual(emails, ["c1@example.com"])

    def test_matrix_discover_fill_harvest_and_kick_replace(self) -> None:
        from src.matrix_engine import MatrixEngine

        cfg_dir = self.tmp_path / "cfg_matrix"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps({"active": "", "accounts": {}}), encoding="utf-8")

        self.db.import_lines(
            "\n".join(
                [
                    "a1@example.com----P1----JBSWY3DPEHPK3PXP",
                    "a2@example.com----P2----JBSWY3DPEHPK3PXP",
                    "a3@example.com----P3----JBSWY3DPEHPK3PXP",
                ]
            )
        )

        # Fake clean Web login & workspace discovery (no 2FA rebind): a1 owns ws-1, a2 owns ws-2, a3 is Free
        def fake_login_discover(**kwargs):
            em = kwargs["email"].casefold()
            ws = []
            if em == "a1@example.com":
                ws = [{"account_id": "ws-1", "plan_type": "team", "name": "TeamOne", "role": "account-owner", "is_deactivated": False}]
            elif em == "a2@example.com":
                ws = [{"account_id": "ws-2", "plan_type": "team", "name": "TeamTwo", "role": "account-owner", "is_deactivated": False}]
            return {"access_token": f"web-{em}", "session_token": f"sess-{em}", "discovered_workspaces": ws}

        def fake_rebind(**kwargs):
            raise AssertionError("default matrix pipeline should not call rebind_fn when AUTO_REBIND_2FA is disabled")

        ws_members: dict[str, list[dict[str, str]]] = {
            "ws-1": [{"user_id": "u-a1", "email": "a1@example.com", "role": "account-owner"}],
            "ws-2": [{"user_id": "u-a2", "email": "a2@example.com", "role": "account-owner"}],
        }
        kicked_calls: list[tuple[str, str]] = []
        dead_emails: set[str] = set()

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
                "seats_entitled": 5,
                "pending_invites": 0,
                "token_status": "valid",
                "members": mems,
                "invites": [],
                "synced_at": "2026-12-12T12:00:00Z",
            }
            db.upsert_mother_snapshot(snap)
            return snap

        def fake_join(**kwargs):
            prof = kwargs["mother_profile"]
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg["account_id"])
            em = kwargs["child"]["email"].casefold()
            uid = f"u-{em}-{wid}"
            if not any(m["email"] == em for m in ws_members[wid]):
                ws_members[wid].append({"user_id": uid, "email": em, "role": "account-owner"})
            return {"team_profile": prof, "team_account_id": wid, "team_user_id": uid, "team_role": "account-owner"}

        def fake_oauth(**kwargs):
            em = kwargs["email"].casefold()
            wid = kwargs.get("target_workspace_id") or "default"
            if em in dead_emails:
                raise ProtocolError("account deactivated", code="account_deactivated", retryable=False)
            return CodexOAuthResult(
                email=em,
                access_token=f"tok-{em}-{wid}",
                refresh_token=f"rt-{em}-{wid}",
                id_token=f"id-{em}-{wid}",
                account_id=wid,
                plan_type="team",
                expires_at="2027-01-01T00:00:00Z",
                last_refresh="2026-12-12T12:00:00Z",
            )

        def fake_quota(*, access_token: str, chatgpt_account_id: str = "", proxy: str = ""):
            for em in dead_emails:
                if f"tok-{em}-" in access_token:
                    raise ProtocolError("account deactivated", code="account_deactivated", retryable=False)
            return {
                "ok": True,
                "plan_type": "team",
                "allowed": True,
                "limit_reached": False,
                "primary": {"remaining_percent": 90, "reset_at": 1800000000},
                "secondary": {"remaining_percent": 95, "reset_at": 1800500000},
                "checked_at": "2026-12-12T12:00:00Z",
            }

        def fake_kick(prof, target, settings, router=None, db=None):
            p_cfg = team_config.load_profile(prof)
            wid = str(p_cfg["account_id"])
            kicked_calls.append((wid, target.casefold()))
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
                rebind_fn=fake_rebind,
                login_discover_fn=fake_login_discover,
                join_owner_fn=fake_join,
                oauth_fetcher=fake_oauth,
                quota_fn=fake_quota,
                kick_fn=fake_kick,
                sync_mother_fn=fake_sync,
            )
            d_res = eng.discover_and_group_accounts(concurrency=1)
            self.assertEqual(d_res["logged_in"], 3)
            self.assertEqual(d_res["rebound"], 0)
            self.assertEqual(d_res["workspaces_found"], 2)
            for prof in list((team_config.load_all().get("accounts") or {}).keys()):
                fake_sync(prof, self.settings, self.db)

            f_res = eng.fill_workspace_seats(allow_cross_join=True, concurrency=1)
            # a1 joins ws-2; a2 joins ws-1; a3 joins ws-1 and ws-2 => 4 joins
            self.assertEqual(f_res["joined"], 4)

            h_res = eng.harvest_matrix_credentials(concurrency=1)
            self.assertEqual(h_res["harvested"], 6)
            mstats = self.db.seat_credential_stats()
            self.assertEqual(mstats["with_oauth"], 6)

            # Now a3 goes deactivated; import healthy a4; heal_and_replace should kick a3 from ws-1 & ws-2 and backfill a4
            dead_emails.add("a3@example.com")
            self.db.import_lines("a4@example.com----P4----JBSWY3DPEHPK3PXP")
            a4_id = self.db.get_account_by_email("a4@example.com")["id"]
            self.db.update_fields(a4_id, rebind_ok=1)

            r_res = eng.heal_and_replace_abnormal(backfill=True, allow_cross_join=True, concurrency=1)
            self.assertEqual(r_res["kicked"], 2)
            self.assertEqual(r_res["backfilled"], 2)
            self.assertEqual(r_res["harvested"], 2)
            self.assertEqual({x[1] for x in kicked_calls}, {"a3@example.com"})

            # Verify a4 now has active credentials in both ws-1 and ws-2
            a4_creds = self.db.list_seat_credentials(email="a4@example.com", status="active", include_secrets=True)
            self.assertEqual({c["workspace_id"] for c in a4_creds}, {"ws-1", "ws-2"})
            self.assertTrue(all(c["access_token"].startswith("tok-a4@example.com-") for c in a4_creds))

            app = create_app(self.settings, db=self.db, matrix_engine=eng, start_proxy_chain=False, start_auto_manager=False)
            client = app.test_client()
            r_exp = client.post("/api/matrix/export", json={"format": "codex_auth", "mark_exported": True})
            self.assertEqual(r_exp.status_code, 200)
            self.assertEqual(r_exp.get_json()["count"], 6)

    def test_unified_owner_migration_protect_and_matrix_quota(self) -> None:
        from src.matrix_engine import MatrixEngine
        from src.team_bridge import _mother_identities

        cfg_dir = self.tmp_path / "cfg_unified"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "main",
                    "accounts": {
                        "main": {
                            "email": "main@example.com",
                            "account_id": "ws-u1",
                            "authorization": "Bearer bearer-main-tok",
                            "protected": True,
                        },
                        "helper": {
                            "email": "helper@example.com",
                            "account_id": "ws-u1",
                            "authorization": "Bearer bearer-helper-tok",
                            "protected": False,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        with (
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
            patch.object(team_config, "CONFIG_FILE", cfg_file),
        ):
            added = self.db.migrate_legacy_mothers_to_unified((team_config.load_all() or {}).get("accounts") or {})
            self.assertGreaterEqual(added, 2)
            # Idempotent second call inserts nothing more
            self.assertEqual(self.db.migrate_legacy_mothers_to_unified((team_config.load_all() or {}).get("accounts") or {}), 0)

            main_acc = self.db.get_account_by_email("main@example.com")
            helper_acc = self.db.get_account_by_email("helper@example.com")
            self.assertEqual(main_acc["is_protected"], 1)
            self.assertEqual(helper_acc["is_protected"], 0)
            self.assertEqual(_mother_identities(self.settings, self.db)[0], {"main@example.com"})

            def fake_quota(*, access_token: str, chatgpt_account_id: str, **_kw):
                pct = 92 if access_token == "bearer-main-tok" else 64
                return {
                    "plan_type": "team",
                    "allowed": True,
                    "primary": {"remaining_percent": pct, "reset_at": 1800000000},
                    "secondary": {"remaining_percent": pct - 5, "reset_at": 1800500000},
                    "checked_at": "2026-12-12T12:00:00Z",
                }

            eng = MatrixEngine(self.settings, self.db, quota_fn=fake_quota)
            q_res = eng.probe_matrix_quotas(concurrency=1)
            self.assertEqual(q_res["checked"], 2)
            self.assertEqual(self.db.get_account_by_email("main@example.com")["quota_5h_pct"], 92)
            self.assertEqual(self.db.get_account_by_email("helper@example.com")["quota_7d_pct"], 59)

            app = create_app(self.settings, db=self.db, matrix_engine=eng, start_proxy_chain=False, start_auto_manager=False)
            client = app.test_client()

            # Lock helper via /api/accounts/protect and confirm config + DB update
            r_lock = client.post("/api/accounts/protect", json={"ids": [helper_acc["id"]], "protected": True})
            self.assertEqual(r_lock.status_code, 200)
            self.assertEqual(self.db.get_account(helper_acc["id"])["is_protected"], 1)
            self.assertEqual(_mother_identities(self.settings, self.db)[0], {"main@example.com", "helper@example.com"})

            # Unlock main and verify it leaves protected identities
            r_unlock = client.post("/api/accounts/protect", json={"ids": [main_acc["id"]], "protected": False})
            self.assertEqual(r_unlock.status_code, 200)
            self.assertEqual(_mother_identities(self.settings, self.db)[0], {"helper@example.com"})

            # Check /api/state attaches seat_creds onto unified accounts
            st = client.get("/api/state").get_json()
            by_em = {a["email"]: a for a in st["accounts"]}
            self.assertEqual(len(by_em["main@example.com"]["seat_creds"]), 1)
            self.assertEqual(by_em["main@example.com"]["seat_creds"][0]["quota_5h_pct"], 92)


            # Snapshot fallback when config profile omits explicit email field
            self.db.upsert_mother_snapshot({"profile": "snap_only", "email": "snap@example.com", "account_id": "ws-u1", "protected": True})
            self.assertEqual(
                self.db.migrate_legacy_mothers_to_unified({"snap_only": {"account_id": "ws-u1", "protected": True}}),
                2,
            )
            self.assertEqual(self.db.get_account_by_email("snap@example.com")["is_protected"], 1)

    def test_smart_proxy_router_status_error_and_rotation(self) -> None:
        from teamctl.proxy_router import ProxyHealthRouter
        from teamctl.vendor.oauth_protocol import ProtocolError as OAuthProtocolError
        from teamctl.vendor.protocol_login import ProtocolError as LoginProtocolError

        # protocol_login.ProtocolError must accept status= without raising TypeError
        err = LoginProtocolError("CF 403", code="challenge_blocked", status=403, retryable=True)
        self.assertEqual(err.status, 403)
        self.assertTrue(err.retryable)

        self.settings.update_env({"PROXY_POOL": json.dumps(["http://127.0.0.1:31391", "http://127.0.0.1:31392"])})
        router = ProxyHealthRouter()
        from src.matrix_engine import MatrixEngine

        eng = MatrixEngine(self.settings, self.db, proxy_router=router)
        seen: list[str] = []

        def flaky(proxy: str) -> str:
            seen.append(proxy)
            if len(seen) == 1:
                raise OAuthProtocolError("cf 403", code="challenge_blocked", status=403, retryable=True)
            return "ok"

        self.assertEqual(eng._run_with_proxy_retry(flaky, retry_limit=2), "ok")
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1])
        snap = {p["proxy"]: p for p in router.snapshot(self.settings.proxy_pool())}
        self.assertFalse(snap[seen[0]]["healthy"])
        self.assertTrue(snap[seen[1]]["healthy"])

        app = create_app(self.settings, db=self.db, matrix_engine=eng, start_proxy_chain=False, start_auto_manager=False)
        client = app.test_client()
        st_res = client.get("/api/state").get_json()
        self.assertEqual(len(st_res["proxies"]), 2)
        rst = client.post("/api/proxy-chain/action", json={"action": "reset_router"}).get_json()
        self.assertTrue(all(p["healthy"] for p in rst["proxies"]))

    def test_workspace_extract_from_minimized_json_payload(self) -> None:
        from teamctl.vendor import oauth_protocol as op, protocol_login as pl

        fake_mfa_payload = {
            "continue_url": "https://auth.openai.com/workspace?auth_page=abc",
            "page": {
                "type": "workspace",
                "payload": {
                    "workspaces": [
                        {"id": "11111111-1111-1111-1111-111111111111", "kind": "organization"},
                        {"id": "22222222-2222-2222-2222-222222222222", "kind": "personal"},
                    ]
                },
            },
        }
        ws_list, _ = pl._extract_workspaces_from_data(fake_mfa_payload)
        self.assertEqual(len(ws_list), 2)

        ps = pl.ProtocolSession()
        try:
            self.assertEqual(
                pl._pick_workspace_id_from_sources(ps, fake_mfa_payload),
                "22222222-2222-2222-2222-222222222222",
            )
        finally:
            ps.close()

        ops = op.ProtocolSession()
        self.assertEqual(
            op._pick_workspace_id(ops, target_workspace_id="11111111-1111-1111-1111-111111111111", payload=fake_mfa_payload),
            "11111111-1111-1111-1111-111111111111",
        )

        # Verify CF-403 dirty proxies keep rotating through full pool beyond small retry_limit
        self.settings.update_env(
            {"PROXY_POOL": json.dumps([f"http://127.0.0.1:{31400 + i}" for i in range(5)])}
        )
        from src.matrix_engine import MatrixEngine
        from teamctl.proxy_router import ProxyHealthRouter

        rt = ProxyHealthRouter()
        eng = MatrixEngine(self.settings, self.db, proxy_router=rt)
        tried: list[str] = []

        def _cf_until_last(proxy: str) -> str:
            tried.append(proxy)
            if len(tried) < 5:
                raise op.ProtocolError("CF 403", code="challenge_blocked", status=403, retryable=True)
            return f"ok:{proxy}"

        out = eng._run_with_proxy_retry(_cf_until_last, retry_limit=1)
        self.assertTrue(out.startswith("ok:"))
        self.assertEqual(len(set(tried)), 5)

    def test_sms_step_retries_on_transient_failure(self) -> None:
        from src.scheduler import TeamBatchScheduler
        from src.sms_bridge import SmsVerifyOutcome

        self.db.import_lines("smsretry@example.com----P1----JBSWY3DPEHPK3PXP")
        acc_id = self.db.get_account_by_email("smsretry@example.com")["id"]
        calls = {"sms": 0}

        class _FlakySmsClient:
            def verify_account_and_fetch_oauth(self, *, email, password, totp_secret, **_kw):
                calls["sms"] += 1
                if calls["sms"] == 1:
                    raise ProtocolError("temporary sms fail", code="sms_worker_failed", retryable=True)
                return SmsVerifyOutcome(
                    sms_account_id="sms-1",
                    phone_number="+15550001111",
                    oauth=CodexOAuthResult(
                        email=email,
                        access_token="tok-ok",
                        refresh_token="rt-ok",
                        id_token="id-ok",
                        account_id="ws-1",
                        plan_type="team",
                        expires_at="2027-01-01T00:00:00Z",
                        last_refresh="2026-12-12T00:00:00Z",
                    ),
                    raw_credential={},
                )

            def close(self) -> None:
                pass

        sched = TeamBatchScheduler(
            self.settings,
            self.db,
            oauth_fetcher=lambda **_kw: (_ for _ in ()).throw(
                ProtocolError("need phone", code="phone_required", retryable=False)
            ),
            sms_client_factory=lambda _cfg: _FlakySmsClient(),
        )
        sched.start_items([acc_id], mode="sms", concurrency=1, retry_limit=1)
        for _ in range(100):
            if not sched.batch_state()["active"]:
                break
            time.sleep(0.05)
        self.assertFalse(sched.batch_state()["active"])
        self.assertEqual(calls["sms"], 2)
        acc = self.db.get_account(acc_id, include_secrets=True)
        self.assertEqual(acc["status"], "success")
        self.assertEqual(acc["access_token"], "tok-ok")

    def test_matrix_promotes_existing_non_owners_automatically(self) -> None:
        from src.matrix_engine import MatrixEngine

        cfg_dir = self.tmp_path / "cfg_prom"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "main",
                    "accounts": {
                        "main": {"email": "main@example.com", "account_id": "ws-p1", "authorization": "Bearer m-tok", "protected": True}
                    },
                }
            ),
            encoding="utf-8",
        )
        promoted_calls: list[str] = []
        self.db.upsert_mother_snapshot(
            {
                "profile": "main",
                "email": "main@example.com",
                "account_id": "ws-p1",
                "seats_used": 2,
                "seats_entitled": 5,
                "members": [
                    {"email": "main@example.com", "role": "account-owner", "status": "active"},
                    {"email": "std@example.com", "role": "standard-user", "status": "active"},
                ],
                "enabled": True,
                "protected": True,
            }
        )

        def fake_promote(prof, _settings, **_kw):
            promoted_calls.append(prof)
            self.db.upsert_mother_snapshot(
                {
                    "profile": "main",
                    "email": "main@example.com",
                    "account_id": "ws-p1",
                    "seats_used": 2,
                    "seats_entitled": 5,
                    "members": [
                        {"email": "main@example.com", "role": "account-owner", "status": "active"},
                        {"email": "std@example.com", "role": "account-owner", "status": "active"},
                    ],
                    "enabled": True,
                    "protected": True,
                }
            )
            return {"promoted": 1}

        with (
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
            patch.object(team_config, "CONFIG_FILE", cfg_file),
        ):
            eng = MatrixEngine(
                self.settings,
                self.db,
                promote_all_fn=fake_promote,
                sync_mother_fn=lambda *_a, **_k: {},
            )
            cnt = eng.promote_existing_non_owners()
            self.assertEqual(cnt, 1)
            self.assertEqual(promoted_calls, ["main"])
            creds = self.db.list_seat_credentials(email="std@example.com")
            self.assertEqual(creds[0]["team_role"], "account-owner")

    def test_mother_promote_all_uses_norm_member_id_and_set_role(self) -> None:
        from unittest.mock import MagicMock
        from src.team_bridge import _apply_settings_proxy_pool, mother_promote_all

        cfg_dir = self.settings.project_root / "teamcfg_prom"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "main",
                    "accounts": {
                        "main": {
                            "email": "main@example.com",
                            "account_id": "ws-1",
                            "authorization": "Bearer tok",
                            "proxy_pool": ["http://127.0.0.1:31300"],
                            "proxy": "http://127.0.0.1:31300",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.settings.update_env({"PROXY_POOL": json.dumps(["http://127.0.0.1:31100"])})
        patched_calls = []

        class FakeClient:
            def __init__(self, profile=None, router=None):
                self.profile = profile or {}
                self.account_id = self.profile.get("account_id") or ""
                self.session = MagicMock()

            def get(self, path, params=None, route=None):
                if "/users" in path:
                    return {
                        "items": [
                            {"id": "usr_owner", "email": "main@example.com", "role": "account-owner"},
                            {"id": "usr_std", "email": "std@example.com", "role": "standard-user"},
                        ],
                        "total": 2,
                    }
                return {}

            def patch(self, path, json_body=None, route=None):
                patched_calls.append((path, json_body))
                return {"role": (json_body or {}).get("role")}

        with (
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
            patch.object(team_config, "CONFIG_FILE", cfg_file),
            patch("src.team_bridge.Client", FakeClient),
        ):
            overridden = _apply_settings_proxy_pool(
                {"proxy_pool": ["http://127.0.0.1:31300"], "proxy": "http://127.0.0.1:31300"},
                self.settings,
            )
            self.assertEqual(overridden["proxy_pool"], ["http://127.0.0.1:31100"])
            self.assertEqual(overridden["proxy"], "")

            res = mother_promote_all("main", self.settings)
            self.assertEqual(res["promoted"], 1)
            self.assertEqual(patched_calls, [("/backend-api/accounts/ws-1/users/usr_std", {"role": "account-owner"})])

    def test_multi_workspace_quota_and_kick_abnormal_route(self) -> None:
        from src.matrix_engine import MatrixEngine

        # Seed primary + extra workspace seat for one account, and an email_otp_required account in two spaces
        self.db.import_lines(
            "ok@example.com----pw----JBSWY3DPEHPK3PXP\nrisk@example.com----pw----JBSWY3DPEHPK3PXP"
        )
        acc_ok = self.db.get_account_by_email("ok@example.com", include_secrets=False)
        acc_risk = self.db.get_account_by_email("risk@example.com", include_secrets=False)
        self.db.update_fields(
            acc_ok["id"],
            team_account_id="ws-1",
            chatgpt_account_id="ws-1",
            access_token="tok-ws1",
            refresh_token="rt-ws1",
            joined_ok=1,
            owner_ok=1,
        )
        self.db.upsert_seat_credential(
            "ok@example.com", "ws-1", account_id=acc_ok["id"], access_token="tok-ws1", refresh_token="rt-ws1"
        )
        self.db.upsert_seat_credential(
            "ok@example.com", "ws-2", account_id=acc_ok["id"], access_token="tok-ws2", refresh_token="rt-ws2"
        )
        self.db.update_fields(
            acc_risk["id"],
            team_account_id="ws-1",
            joined_ok=1,
            owner_ok=1,
            status="failed",
            error_code="email_otp_required",
            message="OpenAI 触发邮箱验证码风控",
        )
        self.db.upsert_seat_credential("risk@example.com", "ws-1", account_id=acc_risk["id"], seat_status="active")
        self.db.upsert_seat_credential("risk@example.com", "ws-2", account_id=acc_risk["id"], seat_status="active")

        probed_wids = []

        def fake_quota(*, access_token="", chatgpt_account_id="", proxy=""):
            probed_wids.append(chatgpt_account_id)
            pct = 100 if chatgpt_account_id == "ws-1" else 75
            return {
                "plan_type": "team",
                "allowed": True,
                "primary": {"remaining_percent": pct, "reset_at": "1700000000"},
                "secondary": {"remaining_percent": pct, "reset_at": "1700500000"},
                "checked_at": "2026-12-13T00:00:00+00:00",
            }

        sched = TeamBatchScheduler(self.settings, self.db, quota_fn=fake_quota)
        sched._step_refresh_and_quota(acc_ok["id"], retry_limit=0)
        self.assertEqual(set(probed_wids), {"ws-1", "ws-2"})
        seats_ok = {c["workspace_id"]: c for c in self.db.list_seat_credentials(email="ok@example.com")}
        self.assertEqual(seats_ok["ws-1"]["quota_5h_pct"], 100)
        self.assertEqual(seats_ok["ws-2"]["quota_5h_pct"], 75)

        cfg_dir = self.settings.project_root / "teamcfg_kick"
        cfg_file = cfg_dir / "config.json"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "active": "m1",
                    "accounts": {
                        "m1": {"email": "ok@example.com", "account_id": "ws-1", "authorization": "Bearer m1", "enabled": True, "protected": True},
                        "m2": {"email": "ok@example.com", "account_id": "ws-2", "authorization": "Bearer m2", "enabled": True, "protected": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        kicked_calls = []

        def fake_kick(prof, em, _settings, router=None, db=None):
            kicked_calls.append((prof, em))
            return {"ok": True}

        with (
            patch.object(team_config, "CONFIG_DIR", cfg_dir),
            patch.object(team_config, "CONFIG_FILE", cfg_file),
        ):
            eng = MatrixEngine(
                self.settings,
                self.db,
                kick_fn=fake_kick,
                sync_mother_fn=lambda *_a, **_k: {},
            )
            res = eng.kick_abnormal_seats()
            self.assertEqual(res["kicked"], 2)
            self.assertEqual(set(kicked_calls), {("m1", "risk@example.com"), ("m2", "risk@example.com")})
            risk_row = self.db.get_account(acc_risk["id"], include_secrets=False)
            self.assertEqual(risk_row["team_status"], "kicked")
            self.assertEqual(risk_row["joined_ok"], 0)
            self.assertEqual(risk_row["account_health"], "abnormal")
            st_counts = self.db.stats()
            self.assertGreaterEqual(st_counts["healthy_count"], 1)
            self.assertGreaterEqual(st_counts["abnormal_count"], 1)
            healthy_rows = self.db.list_accounts(filter_mode="healthy")
            abn_rows = self.db.list_accounts(filter_mode="abnormal")
            self.assertTrue(any(r["email"] == "ok@example.com" for r in healthy_rows))
            self.assertFalse(any(r["email"] == "risk@example.com" for r in healthy_rows))
            self.assertTrue(any(r["email"] == "risk@example.com" for r in abn_rows))

            # Verify keep_last_owner protects the last enabled managed Owner of ws-1
            self.db.upsert_seat_credential("ok@example.com", "ws-1", account_id=acc_ok["id"], seat_status="abnormal")
            self.db.upsert_seat_credential("ok@example.com", "ws-2", account_id=acc_ok["id"], seat_status="abnormal")
            cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
            cfg_data["accounts"]["m1"]["protected"] = False
            cfg_data["accounts"]["m2"]["protected"] = False
            cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")
            kicked_calls.clear()
            guard_res = eng.kick_abnormal_seats(account_ids=[acc_ok["id"]])
            self.assertEqual(guard_res["kicked"], 0)
            self.assertEqual(guard_res["skipped_protected"], 2)
            self.assertEqual(kicked_calls, [])


if __name__ == "__main__":
    unittest.main()
