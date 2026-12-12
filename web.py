"""Compatibility entrypoint for 面板.bat and `python web.py --port 8787`."""
from __future__ import annotations

from app import main

if __name__ == "__main__":
    main()
