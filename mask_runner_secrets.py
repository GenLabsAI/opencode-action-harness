#!/usr/bin/env python3
"""Register every workflow-dispatch input with the GitHub Actions log masker.

Run this in the job before any command that can print.  The values are read
from the event payload file (``GITHUB_EVENT_PATH``), so no input appears in
workflow YAML, a step env block or a printed run script.  All string inputs
are masked, including prompts and tokens.
"""

from __future__ import annotations

import json
import os
import sys


def _escape_data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main() -> int:
    path = os.environ.get("GITHUB_EVENT_PATH") or ""
    if not path:
        return 1
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        return 1
    if not isinstance(payload, dict):
        return 1
    inputs = payload.get("inputs")
    if not isinstance(inputs, dict):
        return 0
    for value in inputs.values():
        if isinstance(value, str) and value:
            sys.stdout.write(f"::add-mask::{_escape_data(value)}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
