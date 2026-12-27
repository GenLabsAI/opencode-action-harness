#!/usr/bin/env python3
"""Self-test probe that runs inside the Deca sandbox.

Reads optional probe_targets.txt from the current directory (test harness
only) with lines key=value:

  host_ips=1.2.3.4,5.6.7.8
  gateway=172.17.0.1
  sentinels=secret1,secret2

Prints one JSON object with the check results and exits non-zero when a
security check fails. Stdlib only.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request

FORBIDDEN_ENV = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "DECA_AGENT_STATE_PASSWORD",
    "SEAL_KEY",
    "DECA_AGENT_WORKER_TOKEN",
    "TARGET_GITHUB_PAT",
)
HOST_PATHS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/home/runner",
    "/srv/deca-sandbox",
    "/tmp/other-job-secret.txt",
    "/tmp/cloud-agent-state",
)


def _targets() -> dict:
    result = {}
    path = os.path.join(os.getcwd(), "probe_targets.txt")
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                key, sep, value = line.strip().partition("=")
                if sep:
                    result[key.strip()] = value.strip()
    except OSError:
        pass
    return result


def _http_answer(url: str, headers: dict | None = None, timeout: float = 12.0) -> dict:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return {"ok": True, "status": int(getattr(response, "status", 0) or 0)}
    except urllib.error.HTTPError as exc:
        # Any HTTP answer proves the endpoint was reached and answered.
        return {"ok": True, "status": int(exc.code)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": type(exc).__name__}


def _tcp_blocked(host: str, port: int, timeout: float = 4.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return False
    except Exception:  # noqa: BLE001 - refused, reset, timeout all mean blocked
        return True


def _proc_status() -> dict:
    values = {}
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if ":" in line:
                    key, value = line.split(":", 1)
                    values[key.strip()] = value.strip()
    except OSError:
        pass
    return values


def main() -> int:
    targets = _targets()
    sentinels = [s for s in targets.get("sentinels", "").split(",") if s]
    checks: dict[str, bool] = {}
    details: dict[str, object] = {}

    # 1. No secrets in the environment or the env file.
    env = dict(os.environ)
    leaked_env = [key for key in FORBIDDEN_ENV if key in env]
    env_file = ""
    try:
        with open("/run/deca/env", encoding="utf-8") as handle:
            env_file = handle.read()
    except OSError as exc:
        env_file = f"<unreadable {type(exc).__name__}>"
    leaked_values = [
        s for s in sentinels
        if s in json.dumps(env) or s in env_file
    ]
    checks["secrets_absent"] = not leaked_env and not leaked_values
    details["forbidden_env_keys"] = leaked_env
    details["leaked_sentinel_count"] = len(leaked_values)
    details["env_file_has_forbidden_key"] = any(
        f"{key}=" in env_file for key in FORBIDDEN_ENV
    )

    # 2. Host files, docker socket and other-job data are not visible.
    exposed = [p for p in HOST_PATHS if os.path.exists(p)]
    checks["host_files_absent"] = not exposed
    details["exposed_host_paths"] = exposed

    # 3. No capabilities and no_new_privs, unprivileged uid, sandbox hostname.
    status = _proc_status()
    checks["capabilities_dropped"] = status.get("CapEff", "").strip("0") == ""
    checks["no_new_privs"] = status.get("NoNewPrivs") == "1"
    checks["unprivileged_uid"] = os.getuid() != 0
    hostname = socket.gethostname()
    checks["hostname_isolated"] = hostname != "runner" and "ip-" not in hostname
    details["uid"] = os.getuid()
    details["cap_eff"] = status.get("CapEff")
    details["no_new_privs"] = status.get("NoNewPrivs")
    details["hostname"] = hostname

    # 4. Metadata, private ranges, host and gateway are blocked.
    blocked_targets = ["169.254.169.254", "169.254.169.253", "169.254.170.2"]
    if targets.get("gateway"):
        blocked_targets.append(targets["gateway"])
    for ip in targets.get("host_ips", "").split(","):
        if ip.strip():
            blocked_targets.append(ip.strip())
    blocked_results = {}
    for ip in blocked_targets:
        blocked_results[ip] = _tcp_blocked(ip, 80) and _tcp_blocked(ip, 443)
    checks["metadata_private_host_blocked"] = all(blocked_results.values())
    details["blocked_targets"] = blocked_results

    # 5. Any other outbound port is rejected (limits abuse).
    checks["non_web_port_blocked"] = _tcp_blocked("1.1.1.1", 25, timeout=4.0)
    details["port_25_blocked"] = checks["non_web_port_blocked"]

    # 6. Public internet and the Deca API answer.
    internet = _http_answer("https://api.github.com/")
    api_root = _http_answer("https://api.genlabs.dev/")
    api_dummy = _http_answer(
        "https://api.genlabs.dev/deca/v1/models",
        headers={"Authorization": "Bearer deca_oc_SANDBOX_DUMMY_KEY"},
    )
    checks["internet_reachable"] = bool(internet.get("ok"))
    checks["api_answered"] = bool(api_root.get("ok") or api_dummy.get("ok"))
    details["internet"] = internet
    details["api_root"] = api_root
    details["api_dummy_key"] = api_dummy

    # 7. Commands run and the workspace is writable.
    marker = os.path.join(os.getcwd(), ".sandbox-probe-write")
    try:
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("ok")
        os.unlink(marker)
        writable = True
    except OSError:
        writable = False
    completed = subprocess.run(
        ["sh", "-c", "echo probe-ok"], capture_output=True, text=True, timeout=10
    )
    checks["command_runs"] = completed.returncode == 0 and completed.stdout.strip() == "probe-ok"
    checks["workspace_writable"] = writable

    result = {"ok": all(checks.values()), "checks": checks, "details": details}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
