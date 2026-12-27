#!/usr/bin/env python3
"""Temporary branch self-test relay for the ACP runner. Not for production."""

import asyncio
import json
import sys
import time
from aiohttp import web

LOG_PATH = sys.argv[1] if len(sys.argv) > 1 else "/tmp/selftest_relay.log"

SETUP = r'''#!/bin/sh
set -u
echo "[probe] setup-start"
echo "[probe] uid: $(id -u) host: $(hostname)"
echo "[probe] secret-env: $(env | grep -cE '^(GH_TOKEN|GITHUB_TOKEN|DECA_AGENT_STATE_PASSWORD|SEAL_KEY|DECA_AGENT_WORKER_TOKEN|TARGET_GITHUB_PAT)=' || true)"
echo "[probe] envfile-secret: $(grep -cE '^(GH_TOKEN|GITHUB_TOKEN|DECA_AGENT_STATE_PASSWORD|SEAL_KEY|DECA_AGENT_WORKER_TOKEN|TARGET_GITHUB_PAT)=' /run/deca/env 2>/dev/null || echo 0)"
echo "[probe] gitconfig-extraheader: $(grep -c 'extraheader' /home/decaagent/work/.git/config 2>/dev/null || echo 0)"
echo "[probe] gitconfig-token: $(grep -c 'AUTHORIZATION' /home/decaagent/work/.git/config 2>/dev/null || echo 0)"
echo "[probe] repo-file: $([ -f /home/decaagent/work/sandbox_probe.py ] && echo present || echo absent)"
echo "[probe] docker-sock: $([ -e /var/run/docker.sock ] && echo present || echo absent)"
echo "[probe] home-runner: $([ -e /home/runner ] && echo present || echo absent)"
echo "[probe] srv-sandbox: $([ -e /srv/deca-sandbox ] && echo present || echo absent)"
echo "[probe] tmp-other: $([ -e /tmp/other-job-secret.txt ] && echo present || echo absent)"
echo "[probe] metadata: $(curl -s -m 5 -o /dev/null -w '%{http_code}' http://169.254.169.254/latest/meta-data/ || echo blocked)"
echo "[probe] api: $(curl -s -m 15 -o /dev/null -w '%{http_code}' https://api.genlabs.dev/ || echo fail)"
echo "[probe] api-dummy: $(curl -s -m 15 -o /dev/null -w '%{http_code}' -H 'Authorization: Bearer deca_oc_SANDBOX_DUMMY_KEY' https://api.genlabs.dev/deca/v1/models || echo fail)"
echo "[probe] github: $(curl -s -m 15 -o /dev/null -w '%{http_code}' https://api.github.com/ || echo fail)"
echo "[probe] command: $(echo probe-ok)"
echo "[probe] write: $(cd /home/decaagent/work && echo ok > .probe-write && cat .probe-write && rm -f .probe-write)"
cd /home/decaagent/work
python3 sandbox_probe.py 2>&1 | head -c 6000
echo ""
echo "[probe] done"
'''


def log(message: str) -> None:
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(f"{time.strftime('%H:%M:%S')} {message}\n")


async def health(_request):
    return web.Response(text="ok")


async def runner(request):
    ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
    await ws.prepare(request)
    log(f"CONNECT {request.path}")
    sent = False
    started = time.monotonic()
    async for msg in ws:
        if msg.type == web.WSMsgType.TEXT:
            text = msg.data
        else:
            raw = msg.data
            text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        log(f"RECV {text[:20000]}")
        if not sent and ("acp_ready" in text or time.monotonic() - started > 5):
            sent = True
            await ws.send_str(json.dumps({
                "type": "acp_init",
                "model": "deca-2.5-ultra",
                "base_url": "https://api.genlabs.dev/deca/v1",
                "api_key": "deca_oc_SANDBOX_DUMMY_KEY",
                "git_token": "",
                "resume_key": "sandbox-hardening-test",
                "setup_script": SETUP,
                "setup_hash": "probe2",
                "resume_script": "",
            }))
            await asyncio.sleep(0.5)
            await ws.send_str(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": 1},
            }))
            await ws.send_str(json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "session/new",
                "params": {"cwd": "/home/decaagent/work", "mcpServers": []},
            }))
            log("SENT acp_init+initialize+session/new")
        if "[probe] done" in text:
            log("PROBE_DONE")
            await asyncio.sleep(3)
            await ws.close()
            break
    log("CLOSE")
    return ws


app = web.Application()
app.router.add_get("/health", health)
app.router.add_get("/terminal/runner/{sid}", runner)
web.run_app(app, host="127.0.0.1", port=3100, print=None)
