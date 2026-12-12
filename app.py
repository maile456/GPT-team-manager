"""Entrypoint for GPT Team Manager (Flask + Waitress + SQLite WAL + SSE)."""
from __future__ import annotations

import argparse
import atexit
import logging
import os
import signal

from waitress import serve

from src.auto_manager import AutoManager
from src.config import load_settings
from src.db import AccountDB
from src.matrix_engine import MatrixEngine
from src.scheduler import TeamBatchScheduler
from src.webapp import create_app
from teamctl import config as team_config
from teamctl.proxy_chain import ProxyChainManager


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="GPT Team Manager — Protected Mother/Child Automation & Codex OAuth Workbench"
    )
    parser.add_argument("--host", default=None, help="Bind host (default from .env or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default from .env or 8787)")
    parser.add_argument("--account", default=None, help="Legacy CLI compatibility flag (unused)")
    parser.add_argument("--debug", action="store_true", help="Run Flask dev server")
    args = parser.parse_args()

    settings = load_settings(host=args.host, port=args.port)
    store = AccountDB(settings.db_path)
    chain = ProxyChainManager(settings.proxy_chain_path)
    runner = TeamBatchScheduler(settings, store)
    matrix = MatrixEngine(settings, store, proxy_router=runner.proxy_router)
    try:
        store.migrate_legacy_mothers_to_unified((team_config.load_all() or {}).get("accounts") or {})
        matrix.sync_workspace_members_to_matrix()
    except Exception as exc:
        logging.getLogger(__name__).warning("startup unified owner merge failed: %s", exc)
    auto_mgr = AutoManager(settings, store, runner, matrix_engine=matrix, start_thread=True)
    app = create_app(settings, db=store, scheduler=runner, proxy_chain=chain, auto_manager=auto_mgr, matrix_engine=matrix)

    def _shutdown(*_args: object) -> None:
        try:
            matrix.stop()
        except Exception:
            pass
        try:
            auto_mgr.stop()
        except Exception:
            pass
        try:
            runner.stop()
        except Exception:
            pass
        try:
            store.close()
        except Exception:
            pass
        try:
            chain.stop()
        except Exception:
            pass

    def _handle_signal(*_args: object) -> None:
        _shutdown()
        os._exit(0)

    atexit.register(_shutdown)
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except Exception:
                pass

    print(f"GPT Team Manager running at http://{settings.host}:{settings.port}", flush=True)

    if args.debug:
        app.run(host=settings.host, port=settings.port, debug=True, threaded=True)
    else:
        serve(app, host=settings.host, port=settings.port, threads=16, channel_timeout=120)


if __name__ == "__main__":
    main()
