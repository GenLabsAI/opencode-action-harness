#!/usr/bin/env bash
# One generic entry point for a runner job.  Inputs are masked first, setup
# output goes to /dev/null, and the child output goes through log_shroud.py.
set -euo pipefail
umask 077

MODE=""
PHASE="mode"
case "${GITHUB_WORKFLOW_REF:-}" in
  *"/.github/workflows/acp-session.yml@"*) MODE="acp" ;;
  *"/.github/workflows/acp-session-claude.yml@"*) MODE="claude" ;;
  *"/.github/workflows/terminal-session.yml@"*) MODE="terminal" ;;
  *"/.github/workflows/agent-job.yml@"*) MODE="agent" ;;
  *) exit 1 ;;
esac

GH_TOKEN="${C:-}"
STATE_PASSWORD="${A:-}"
SEAL_KEY_VALUE="${B:-}"
WORKER_TOKEN="${D:-}"
API_KEY_FALLBACK="${E:-}"
export GH_TOKEN GITHUB_TOKEN="$GH_TOKEN"

BASE="$(mktemp -d "${RUNNER_TEMP:-/tmp}/r.XXXXXX")"
ENV_FILE="$BASE/env"
PRE_LOG="$BASE/pre.log"
PHASE="init"
WS=""
exec 2>>"$PRE_LOG"
cleanup() {
  local rc=$?
  set +e
  trap - EXIT INT TERM
  if [ "$rc" -ne 0 ] && [ -n "$WS" ]; then
    python3 "$WS/.github/scripts/report_failure.py" "${PHASE:-setup}" "$rc" "${PRE_LOG:-}" >/dev/null 2>&1 || true
  fi
  rm -f "$ENV_FILE"
  rm -rf "$BASE"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Fetch the exact commit without actions/checkout, with all output hidden.
PHASE="fetch"
WS="${GITHUB_WORKSPACE:-$PWD}"
mkdir -p "$WS"
if [ ! -d "$WS/.git" ]; then
  git init -q "$WS" >/dev/null 2>>"$PRE_LOG"
  git -C "$WS" remote add origin "https://github.com/${GITHUB_REPOSITORY}.git" >/dev/null 2>>"$PRE_LOG"
  AUTH="$(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 -w0)"
  GIT_TERMINAL_PROMPT=0 git -C "$WS" \
    -c "http.https://github.com/.extraheader=AUTHORIZATION: basic ${AUTH}" \
    fetch -q --depth 1 origin "$GITHUB_SHA" >/dev/null 2>>"$PRE_LOG"
  git -C "$WS" checkout -q FETCH_HEAD >/dev/null 2>>"$PRE_LOG"
fi
# The token was used only for this fetch. Never leave it in the repo config,
# because the workspace is copied into the agent sandbox.
git -C "$WS" config --unset-all "http.https://github.com/.extraheader" >/dev/null 2>&1 || true

# Mask every event input, then load them into a private 0600 env file.
PHASE="inputs"
python3 "$WS/mask_runner_secrets.py"
python3 "$WS/.github/scripts/load_inputs.py" "$ENV_FILE"
# shellcheck disable=SC1090
. "$ENV_FILE"

if [ -z "${DECA_API_KEY:-}" ] && [ -n "$API_KEY_FALLBACK" ]; then
  export DECA_API_KEY="$API_KEY_FALLBACK"
fi

export DECA_AGENT_STATE_PASSWORD="$STATE_PASSWORD"
export DECA_AGENT_WORKER_TOKEN="$WORKER_TOKEN"
export SEAL_KEY="$SEAL_KEY_VALUE"

ensure_pip() {
  if ! python3 -m pip --version >/dev/null 2>&1; then
    sudo apt-get update -qq
    sudo apt-get install -y --no-install-recommends python3-pip
  fi
}

if [ "$MODE" = "acp" ] || [ "$MODE" = "claude" ]; then
  HARNESS_SRC="${RUNNER_TEMP:-/tmp}/h"
  rm -rf "$HARNESS_SRC"
  mkdir -p "$HARNESS_SRC"
  chmod 700 "$HARNESS_SRC"
  export WORKSPACE_SRC="$WS" HARNESS_SRC
  export ACP_IDLE_S="${ACP_IDLE_S:-1200}"
  export ACP_IDLE_KEEPALIVE_S="${ACP_IDLE_KEEPALIVE_S:-15}"
  export ACP_STATE_DIR="/tmp/cloud-agent-state"
  PHASE="setup"

  {
    ensure_pip
    if [ "$MODE" = "acp" ]; then
      python3 -m pip install -q --break-system-packages websockets requests
    else
      # The Claude worker runs inside bwrap with the workspace bound at
      # /home/decaagent/work. Install the package into that directory so the
      # sandbox can import it; a user-site install outside the bind is lost.
      python3 -m pip install -q --break-system-packages --target "$WS" websockets
    fi
    sudo apt-get update -qq
    sudo apt-get install -y --no-install-recommends bubblewrap iptables e2fsprogs
    if [ "$MODE" = "acp" ]; then
      npm install -g agent-browser@0.45.0
      agent-browser install --with-deps
    fi
  } >/dev/null 2>>"$PRE_LOG"

  PHASE="state"
  STATE_KEY_TMP="${DECA_AGENT_CHAT_SESSION_ID:-$DECA_SESSION_ID}"
  STATE_ID="$(printf '%s' "$STATE_KEY_TMP" | sha256sum | cut -c1-32)"
  STATE_FILE="/tmp/cloud-agent-state/agent-state-$STATE_ID.json"
  mkdir -p /tmp/cloud-agent-state
  if [ -n "$DECA_AGENT_STATE_PASSWORD" ] && gh release download "agent-state-$STATE_ID" \
      --repo "$GITHUB_REPOSITORY" --pattern agent-state.json.enc \
      --dir /tmp/cloud-agent-state --clobber >/dev/null 2>&1; then
    openssl enc -d -aes-256-cbc -pbkdf2 -salt \
      -in /tmp/cloud-agent-state/agent-state.json.enc \
      -out "$STATE_FILE" -pass env:DECA_AGENT_STATE_PASSWORD >/dev/null 2>&1
  fi

  if [ "$MODE" = "acp" ]; then
    PHASE="unseal"
    {
      ensure_pip
      python3 -m pip install -q --break-system-packages cryptography
      python3 "$WS/seal/seal.py" unseal --in "$WS/sealed/payload.tar.seal" --out "$HARNESS_SRC"
      chmod -R go-rwx "$HARNESS_SRC"
      python3 -m pip install -q --break-system-packages --target "$HARNESS_SRC" websockets requests cryptography
    } >/dev/null 2>>"$PRE_LOG"
  fi

  if [ "$MODE" = "claude" ]; then
    export SANDBOX_MODE="claude"
  else
    export SANDBOX_MODE="acp"
  fi

  PHASE="sandbox"
  sudo mkdir -p /srv/deca-sandbox
  sudo chmod 711 /srv/deca-sandbox
  set +e
  bash "$WS/sandbox_run.sh" 2>>"$PRE_LOG"
  STATUS=$?
  set -e

  if [ -n "$DECA_AGENT_STATE_PASSWORD" ] && [ -f "$STATE_FILE" ]; then
    PHASE="state-save"
    {
      openssl enc -aes-256-cbc -pbkdf2 -salt -in "$STATE_FILE" \
        -out "$BASE/agent-state.json.enc" -pass env:DECA_AGENT_STATE_PASSWORD
      gh release delete "agent-state-$STATE_ID" --repo "$GITHUB_REPOSITORY" --yes >/dev/null 2>&1 || true
      gh release create "agent-state-$STATE_ID" "$BASE/agent-state.json.enc" \
        --repo "$GITHUB_REPOSITORY" --draft --title "agent-state-$STATE_ID" \
        --notes "state" --latest=false
    } >/dev/null 2>>"$PRE_LOG"
    rm -f "$STATE_FILE" /tmp/cloud-agent-state/agent-state.json.enc 2>/dev/null || true
  fi
  exit "$STATUS"
fi

if [ "$MODE" = "terminal" ]; then
  PHASE="terminal-setup"
  export DECA_API_BASE_URL="${DECA_API_BASE_URL:-https://api.genlabs.dev}"
  SNAPSHOT_ID="$(printf '%s' "$DECA_SESSION_ID" | sha256sum | cut -c1-32)"
  export SNAPSHOT_ID
  export SNAPSHOT_TAG="terminal-state-$SNAPSHOT_ID"
  SNAPSHOT_DIR="$(mktemp -d "$BASE/s.XXXXXX")"
  export SNAPSHOT_DIR
  SNAPSHOT_FILE="terminal-state.tar.zst.enc"
  SNAPSHOT_PATH="$SNAPSHOT_DIR/$SNAPSHOT_FILE"
  export SNAPSHOT_RESTORED="false"
  HARNESS_SRC="${RUNNER_TEMP:-/tmp}/terminal-h"
  rm -rf "$HARNESS_SRC"
  mkdir -p "$HARNESS_SRC"
  chmod 700 "$HARNESS_SRC"
  export HARNESS_SRC WORKSPACE_SRC="$WS"
  export ACP_STATE_DIR="/tmp/cloud-agent-state"

  {
    ensure_pip
    python3 -m pip install -q --break-system-packages websockets aiohttp cryptography
    npm install -g @charmland/crush
    python3 "$WS/seal/seal.py" unseal --in "$WS/sealed/payload.tar.seal" --out "$HARNESS_SRC"
    cp "$WS/git-askpass.sh" "$HARNESS_SRC/git-askpass.sh"
    chmod -R go-rwx "$HARNESS_SRC"

    if gh release download "$SNAPSHOT_TAG" --repo "$GITHUB_REPOSITORY" \
        --pattern "$SNAPSHOT_FILE" --dir "$SNAPSHOT_DIR" --clobber; then
      openssl enc -d -aes-256-cbc -pbkdf2 -salt \
        -in "$SNAPSHOT_PATH" -out "$SNAPSHOT_DIR/terminal-state.tar.zst" \
        -pass env:DECA_AGENT_STATE_PASSWORD
      zstd -d -q -f "$SNAPSHOT_DIR/terminal-state.tar.zst" \
        -o "$SNAPSHOT_DIR/terminal-state.tar"
      tar -xf "$SNAPSHOT_DIR/terminal-state.tar" -C /
      SNAPSHOT_RESTORED="true"
      export SNAPSHOT_RESTORED
    fi

    mkdir -p "$HOME/.config/crush"
    python3 - "$HOME/.config/crush/crush.json" <<'PY'
import json
import os
import sys

config = {
    "providers": {
        "deca": {
            "apiKey": os.environ.get("DECA_API_KEY", ""),
            "baseUrl": os.environ.get("DECA_API_BASE_URL", "") + "/deca/v1",
        }
    },
    "model": "deca/deca-2.5-ultra",
}
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump(config, handle, indent=2)
PY

    # A user-supplied PAT is the only GitHub credential the agent gets.
    # The workflow job token and the state password never enter the sandbox.
    if [ -n "${TARGET_GITHUB_PAT:-}" ]; then
      DECRYPTED="$(printf '%s' "$TARGET_GITHUB_PAT" | \
        openssl enc -d -aes-256-cbc -pbkdf2 -a -salt -md sha256 \
        -pass env:DECA_AGENT_STATE_PASSWORD)"
      export SANDBOX_GITHUB_TOKEN="$DECRYPTED"
    fi
  } >/dev/null 2>>"$PRE_LOG"

  PHASE="terminal-runner"
  export SANDBOX_MODE="terminal"
  sudo mkdir -p /srv/deca-sandbox
  sudo chmod 711 /srv/deca-sandbox
  set +e
  bash "$WS/sandbox_run.sh" 2>>"$PRE_LOG"
  STATUS=$?
  set -e

  PHASE="terminal-state"
  {
    if [ -d /tmp/cloud-agent-state/terminal-config ]; then
      rm -rf "$HOME/.config/crush"
      cp -a /tmp/cloud-agent-state/terminal-config "$HOME/.config/crush"
    fi
    if [ -d /tmp/cloud-agent-state/terminal-local ]; then
      rm -rf "$HOME/.local"
      cp -a /tmp/cloud-agent-state/terminal-local "$HOME/.local"
    fi
    rm -rf /tmp/cloud-agent-state/terminal-config /tmp/cloud-agent-state/terminal-local
  } >/dev/null 2>>"$PRE_LOG"

  PHASE="snapshot"
  {
    tar -cf "$SNAPSHOT_DIR/terminal-state.tar" --ignore-failed-read -C / \
      home/runner/.config/crush home/runner/.local agent/workspace 2>>"$PRE_LOG" || true
    zstd -q -f "$SNAPSHOT_DIR/terminal-state.tar" -o "$SNAPSHOT_DIR/terminal-state.tar.zst"
    openssl enc -aes-256-cbc -pbkdf2 -salt \
      -in "$SNAPSHOT_DIR/terminal-state.tar.zst" -out "$SNAPSHOT_PATH" \
      -pass env:DECA_AGENT_STATE_PASSWORD
    gh release delete "$SNAPSHOT_TAG" --repo "$GITHUB_REPOSITORY" --yes >/dev/null 2>&1 || true
    gh release create "$SNAPSHOT_TAG" "$SNAPSHOT_PATH" \
      --repo "$GITHUB_REPOSITORY" --draft --title "$SNAPSHOT_TAG" \
      --notes "state" --latest=false
  } >/dev/null 2>>"$PRE_LOG"
  exit "$STATUS"
fi

if [ "$MODE" = "agent" ]; then
  PHASE="agent"
  export GITHUB_ACTION_PATH="$WS"
  export SNAPSHOT_REPO="${GITHUB_REPOSITORY}"
  export DECA_AGENT_API_BASE_URL="$DECA_API_BASE_URL"
  export GITHUB_TOKEN="$GH_TOKEN"
  export DECA_AGENT_STATE_PASSWORD="$STATE_PASSWORD"
  export DECA_AGENT_WORKER_TOKEN="$WORKER_TOKEN"
  export SEAL_KEY="$SEAL_KEY_VALUE"
  set +e
  python3 "$WS/log_shroud.py" -- bash "$WS/run_containerized.sh" 2>>"$PRE_LOG"
  STATUS=$?
  set -e
  exit "$STATUS"
fi

exit 1
