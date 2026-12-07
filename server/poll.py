#!/usr/bin/env python3
"""Scheduled poll script for reMarkable sync (`schedule.kind: poll`).

Exits cheaply without waking the server if the plugin is unpaired, automatic sync
is off, or `sync_interval` has not elapsed since the last check. Otherwise triggers
`POST /service/poll` on the plugin's loopback URL (waking the server on demand) or
runs `SyncEngine.run_sync()` directly if no URL is present.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Config
from sync_engine import SyncEngine


def main() -> int:
    cfg = Config()
    vals = cfg.settings_values()
    if vals.get("sync_enabled", "on") != "on":
        print(json.dumps({"ok": True, "skipped": True, "reason": "sync_disabled"}))
        return 0
    if not cfg.load_auth().get("device_token"):
        print(json.dumps({"ok": True, "skipped": True, "reason": "not_paired"}))
        return 0

    url = (os.environ.get("LOAM_PLUGIN_URL") or "").rstrip("/")
    if not url:
        ports_file = Path.home() / ".local" / "state" / "loam" / "plugins" / "ports.json"
        if ports_file.is_file():
            try:
                data = json.loads(ports_file.read_text(encoding="utf-8"))
                ports = data.get("ports") if isinstance(data.get("ports"), dict) else data
                p = ports.get("remarkable") if isinstance(ports, dict) else None
                if isinstance(p, int) and p > 0:
                    url = f"http://127.0.0.1:{p}"
            except (OSError, ValueError):
                pass

    if url:
        req = urllib.request.Request(
            f"{url}/service/poll",
            data=b"{}",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=240) as res:
                print(res.read().decode("utf-8"))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"poll request failed: {exc}"}), file=sys.stderr)
            return 1

    eng = SyncEngine(cfg)
    if not eng.should_poll_now():
        print(json.dumps({"ok": True, "skipped": True, "reason": "not_due"}))
        return 0
    out = eng.run_sync(force=False)
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
