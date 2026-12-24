#!/usr/bin/env python3
"""Register workflow-dispatch secrets with the GitHub Actions log masker.

Run this in a step before any step that puts a secret input into ``env``,
``with`` or a command.  The values are read from the event payload file
(``GITHUB_EVENT_PATH``), so no key appears in workflow YAML, a step ``env``
block or the printed run script.  The runner consumes the ``::add-mask::``
lines and replaces later occurrences with ``***``.
"""

from __future__ import annotations

import json
import os
import sys

MASK_INPUTS = ("deca_api_key", "session_token", "github_pat")


def main() -> int:
    path = os.environ.get("GITHUB_EVENT_PATH") or ""
    if not path:
        return 0
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        # Fail the job before any secret value can reach a later step log.
        print("mask-runner-secrets: cannot read event payload", file=sys.stderr)
        return 1

    inputs = payload.get("inputs") if isinstance(payload, dict) else None
    if not isinstance(inputs, dict):
        return 0

    for name in MASK_INPUTS:
        value = inputs.get(name)
        if isinstance(value, str) and value:
            sys.stdout.write(f"::add-mask::{value}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
