#!/usr/bin/env python3
"""Send one owner-only runner-log chunk when a job fails before the shroud.

The public job log stays opaque: this script prints nothing.  It reads the
workflow inputs from the event payload when the private env file was not
loaded yet, and posts a short reason plus the captured error tail to the
same authenticated Deca runner-log route that log_shroud.py uses.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.request


def _event_inputs() -> dict:
    try:
        with open(os.environ.get("GITHUB_EVENT_PATH") or "", encoding="utf-8") as handle:
            payload = json.load(handle)
        raw = payload.get("inputs") if isinstance(payload, dict) else None
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def main() -> int:
    try:
        phase = sys.argv[1] if len(sys.argv) > 1 else "setup"
        rc = sys.argv[2] if len(sys.argv) > 2 else "1"
        log_path = sys.argv[3] if len(sys.argv) > 3 else ""
        inputs = _event_inputs()
        session_id = str(os.environ.get("DECA_SESSION_ID") or inputs.get("session_id") or "").strip()
        api_key = str(os.environ.get("DECA_API_KEY") or inputs.get("deca_api_key") or "").strip()
        base_url = str(
            os.environ.get("DECA_API_BASE_URL")
            or inputs.get("api_base_url")
            or "https://api.genlabs.dev"
        ).strip()
        if not session_id or not api_key:
            return 0
        tail = b""
        if log_path and os.path.isfile(log_path):
            with open(log_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 16384))
                tail = handle.read()
        message = f"runner failed in phase {phase} (exit {rc})\n".encode("utf-8")
        if tail.strip():
            message += b"--- captured error output (tail) ---\n" + tail
        else:
            message += b"(no captured output)\n"
        body = json.dumps(
            {"seq": 999999, "chunk": base64.b64encode(message).decode("ascii")},
            separators=(",", ":"),
        ).encode("utf-8")
        url = base_url.rstrip("/") + f"/deca/v1/terminal/session/{session_id}/runner-log"
        for attempt in range(3):
            request = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=10) as resp:
                    if 200 <= int(getattr(resp, "status", 0) or 0) < 300:
                        break
            except Exception:
                time.sleep(1 + attempt)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
