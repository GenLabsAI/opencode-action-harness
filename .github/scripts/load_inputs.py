#!/usr/bin/env python3
"""Write workflow_dispatch inputs to a private shell env file without printing."""

from __future__ import annotations

import json
import os
import shlex
import sys

MAPPING = {
    "session_id": "DECA_SESSION_ID",
    "relay_url": "ACP_RELAY_URL",
    "session_token": "ACP_SESSION_TOKEN",
    "deca_api_key": "DECA_API_KEY",
    "api_base_url": "DECA_API_BASE_URL",
    "allowed_hosts": "SANDBOX_ALLOWED_HOSTS",
    "command": "COMMAND",
    "github_pat": "TARGET_GITHUB_PAT",
    "job_id": "DECA_AGENT_JOB_ID",
    "task": "DECA_AGENT_TASK",
    "model": "DECA_AGENT_MODEL",
}

MODE_DEFAULTS = {
    "acp": {
        "api_base_url": "",
        "allowed_hosts": "api.genlabs.dev,github.com",
    },
    "claude": {
        "api_base_url": "",
        "allowed_hosts": "api.genlabs.dev,api.anthropic.com,registry.npmjs.org,github.com",
    },
    "terminal": {
        "api_base_url": "https://api.genlabs.dev",
        "command": "crush",
    },
    "agent": {
        "api_base_url": "",
        "model": "deca-2.5-ultra",
    },
}


def _mode() -> str:
    ref = os.environ.get("GITHUB_WORKFLOW_REF") or ""
    if "/.github/workflows/acp-session.yml@" in ref:
        return "acp"
    if "/.github/workflows/acp-session-claude.yml@" in ref:
        return "claude"
    if "/.github/workflows/terminal-session.yml@" in ref:
        return "terminal"
    if "/.github/workflows/agent-job.yml@" in ref:
        return "agent"
    return ""


def main() -> int:
    if len(sys.argv) < 2:
        return 1
    out_path = sys.argv[1]
    event_path = os.environ.get("GITHUB_EVENT_PATH") or ""
    mode = _mode()
    if not event_path or not mode:
        return 1
    try:
        with open(event_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return 1
        raw = payload.get("inputs")
        raw = raw if isinstance(raw, dict) else {}
        values = dict(MODE_DEFAULTS.get(mode, {}))
        for key, default in values.items():
            supplied = raw.get(key)
            if isinstance(supplied, str) and supplied != "":
                values[key] = supplied
        for key, value in raw.items():
            if isinstance(value, str) and value != "":
                values[key] = value
        env = {}
        for source, target in MAPPING.items():
            env[target] = str(values.get(source, "") or "")
        if "chat_session_id" in values:
            env["DECA_AGENT_CHAT_SESSION_ID"] = str(values.get("chat_session_id") or "")
        else:
            env["DECA_AGENT_CHAT_SESSION_ID"] = str(values.get("state_key") or "")
        if not env.get("DECA_API_BASE_URL"):
            env["DECA_API_BASE_URL"] = "https://api.genlabs.dev"
        lines = [
            f"export {name}={shlex.quote(value)}"
            for name, value in sorted(env.items())
        ]
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
