"""Unit tests for v2 core architecture: strict 4-state machine, ironclad error rules, and dynamic Owner pool."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from teamctl import config as team_config
from teamctl.vendor.oauth_protocol import ProtocolError

from src.core import (
    AccountState,
    DynamicOwnerPool,
    EventBus,
    SeatState,
    classify_account_state,
    classify_protocol_error,
    classify_seat_state,
)
from src.db import AccountDB


class CoreV2Tests(unittest.TestCase):
    def test_account_state_machine_mutually_exclusive(self) -> None:
        samples = [
            {"status": "pending", "account_health": "healthy"},  # new
            {"status": "success", "account_health": "healthy", "login_ok": 1},  # active
            {"status": "failed", "account_health": "abnormal", "error_code": "email_otp_required"},  # donor
            {"status": "failed", "account_health": "abnormal", "error_code": "account_deactivated"},  # dead
            {"status": "failed", "account_health": "abnormal", "error_code": "banned"},  # dead
        ]
        got = [classify_account_state(r) for r in samples]
        self.assertEqual(
            got,
            [
                AccountState.NEW.value,
                AccountState.ACTIVE.value,
                AccountState.DONOR.value,
                AccountState.DEAD.value,
                AccountState.DEAD.value,
            ],
        )

    def test_error_classifier_never_marks_401_reused_or_429_as_dead(self) -> None:
        # 401 refresh_token_invalidated (e.g. Sub2API rotated RT) -> transient, NOT dead
        e_rt = ProtocolError("HTTP 401 error=refresh_token_invalidated", code="oauth_refresh_failed", status=401)
        self.assertEqual(classify_protocol_error(e_rt), (False, False, "transient"))

        # 429 rate limit -> transient, NOT dead
        e_429 = ProtocolError("HTTP 429 Too many requests", code="rate_limited", status=429)
        self.assertEqual(classify_protocol_error(e_429), (False, False, "transient"))

        # 403 Cloudflare -> transient, NOT dead
        e_403 = ProtocolError("HTTP 403 Cloudflare challenge", code="challenge_blocked", status=403)
        self.assertEqual(classify_protocol_error(e_403), (False, False, "transient"))

        # account_deactivated -> fatal & dead
        e_dead = ProtocolError("账号不可用 (account_deactivated)", code="account_deactivated", status=403)
        self.assertEqual(classify_protocol_error(e_dead), (True, True, "dead"))

        # email_otp_required -> donor (not dead)
        e_donor = ProtocolError("OpenAI email_otp_send", code="email_otp_required", status=400)
        self.assertEqual(classify_protocol_error(e_donor), (True, False, "donor"))

    def test_seat_state_classification(self) -> None:
        self.assertEqual(classify_seat_state({"seat_status": "invited"}), SeatState.INVITED.value)
        self.assertEqual(classify_seat_state({"seat_status": "active"}), SeatState.NEED_OAUTH.value)
        self.assertEqual(
            classify_seat_state({"seat_status": "active", "access_token": "tok", "quota_5h_pct": 80, "quota_7d_pct": 50}),
            SeatState.READY.value,
        )
        self.assertEqual(
            classify_seat_state({"seat_status": "active", "access_token": "tok", "quota_5h_pct": 0, "quota_7d_pct": 50}),
            SeatState.LIMITED.value,
        )
        self.assertEqual(
            classify_seat_state({"seat_status": "active", "access_token": "tok"}, account_state=AccountState.DEAD.value),
            SeatState.DEAD.value,
        )

    def test_dynamic_owner_pool_replaces_dead_entry_with_healthy_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = AccountDB(tmp_path / "state.db")
            db.import_lines(
                "\n".join(
                    [
                        "dead_owner@example.com----P1----JBSWY3DPEHPK3PXP",
                        "live_owner@example.com----P2----JBSWY3DPEHPK3PXP",
                    ]
                )
            )
            dead_id = db.get_account_by_email("dead_owner@example.com")["id"]
            live_id = db.get_account_by_email("live_owner@example.com")["id"]
            db.update_fields(dead_id, account_health="abnormal", status="failed", error_code="account_deactivated")
            db.update_fields(live_id, account_health="healthy", status="success", login_ok=1, owner_ok=1)
            db.upsert_seat_credential("live_owner@example.com", "ws-11112222-aaaa", plan_type="team", seat_status="active")

            cfg_dir = tmp_path / "cfg"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            cfg_file = cfg_dir / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "active": "old_dead",
                        "accounts": {
                            "old_dead": {
                                "email": "dead_owner@example.com",
                                "account_id": "ws-11112222-aaaa",
                                "enabled": True,
                                "protected": True,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            with patch.object(team_config, "CONFIG_FILE", cfg_file), patch.object(team_config, "CONFIG_DIR", cfg_dir):
                pool = DynamicOwnerPool(settings=None, db=db)
                res = pool.reconcile_entries()
                self.assertEqual(res["disabled_dead"], ["old_dead"])
                self.assertEqual(len(res["promoted_entries"]), 1)
                saved = team_config.load_all()["accounts"]
                self.assertFalse(saved["old_dead"]["enabled"])
                new_prof = res["promoted_entries"][0]
                self.assertEqual(saved[new_prof]["email"], "live_owner@example.com")
                self.assertTrue(saved[new_prof]["enabled"])
            if hasattr(db, "close"):
                db.close()

    def test_event_bus_dedup_and_clear(self) -> None:
        bus = EventBus()
        bus.emit("hello")
        bus.emit("hello")  # dedup
        bus.emit("world", level="WARNING")
        snap = bus.snapshot()
        self.assertEqual(len(snap["logs"]), 2)
        bus.clear()
        self.assertEqual(len(bus.snapshot()["logs"]), 0)


if __name__ == "__main__":
    unittest.main()
