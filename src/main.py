#!/usr/bin/env python3
"""Sentinel command-line entry point."""
import asyncio
import os
import shutil
import signal
import sys
try:
    import sqlite3
except ImportError:  # handled with install instructions by check_requirements()
    sqlite3 = None
from pathlib import Path

if __package__:
    from .application.sentinel import Sentinel
    from .infrastructure.rclone import ensure_remote_dir, rclone_env, test_rclone
else:  # Support `python src/main.py` from the repository root.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from src.application.sentinel import Sentinel
    from src.infrastructure.rclone import ensure_remote_dir, rclone_env, test_rclone

def check_requirements():
    """Fail fast with clear install instructions if python3/sqlite are missing."""
    if sys.version_info < (3, 9):
        print(f"ERROR: Python 3.9+ is required (found {sys.version.split()[0]}). Install python3:")
        print("  Debian/Ubuntu: sudo apt-get install -y python3")
        print("  Fedora/RHEL:   sudo dnf install -y python3")
        print("  Arch:          sudo pacman -S python")
        sys.exit(1)
    if sqlite3 is None:
        print("ERROR: Python's sqlite3 module is missing — the app keeps its segment")
        print("ledger in a SQLite database (sentinel_db). Install it, e.g.:")
        print("  Debian/Ubuntu: sudo apt-get install -y python3 libsqlite3-0   (add python3-full when using a venv)")
        print("  Fedora/RHEL:   sudo dnf install -y python3 sqlite")
        print("  Arch:          sudo pacman -S python sqlite")
        sys.exit(1)
    if shutil.which("sqlite3") is None:
        print("NOTE: sqlite3 CLI not found — only needed to manually inspect sentinel_db, not required to run.")

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Sentinel")
    parser.add_argument("-c", "--config", default="config/config.yaml", help="Config file path")
    parser.add_argument("--test-rclone", action="store_true", help="Test rclone remotes and exit")
    args = parser.parse_args()

    config_path = Path(args.config)
    # os.stat (not Path.exists): exists() swallows PermissionError and would
    # misleadingly report an unreadable config as "not found".
    try:
        os.stat(config_path)
    except FileNotFoundError:
        print(f"Config not found: {config_path}")
        print("Copy config/config.example.yaml to config/config.yaml and customize")
        sys.exit(1)
    if not os.access(config_path, os.R_OK):
        print(f"Permission denied reading config: {config_path}")
        print("Re-run scripts/install.sh — it chowns /etc/sentinel to the service user (dir 750, config 640)")
        sys.exit(1)

    check_requirements()

    if args.test_rclone:
        test_rclone(config_path)
        return

    try:
        app = Sentinel(str(config_path))
    except ValueError as e:
        print(f"Invalid config: {e}")
        sys.exit(1)

    # Signal handling: set running=False AND cancel worker tasks — capture_camera
    # blocks reading ffmpeg stderr and would otherwise never notice the stop.
    # start()'s finally block then performs the idempotent shutdown.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def signal_handler():
        app.running = False
        for t in app._tasks:
            t.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, signal_handler)
        except NotImplementedError:
            pass  # Windows

    try:
        loop.run_until_complete(app.start())
    except KeyboardInterrupt:
        app.running = False
        for t in app._tasks:
            t.cancel()
        loop.run_until_complete(app.shutdown())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
