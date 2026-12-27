#!/usr/bin/env bash
set -euo pipefail

: "${DECA_AGENT_STATE_PASSWORD:?DECA_AGENT_STATE_PASSWORD is required}"
: "${DECA_AGENT_CHAT_SESSION_ID:?DECA_AGENT_CHAT_SESSION_ID is required}"
: "${DECA_AGENT_JOB_ID:?DECA_AGENT_JOB_ID is required}"

HASH_INPUT="${DECA_AGENT_CHAT_SESSION_ID}"
SNAPSHOT_ID="$(printf '%s' "$HASH_INPUT" | sha256sum | cut -c1-32)"
JOB_ID_SAFE="$(printf '%s' "$DECA_AGENT_JOB_ID" | sha256sum | cut -c1-16)"
IMAGE="deca-agent-base"
STATE_IMAGE="deca-agent-state:${SNAPSHOT_ID}"
CONTAINER="deca-agent-${JOB_ID_SAFE}"
SNAPSHOT_REPO="${SNAPSHOT_REPO:-${GITHUB_REPOSITORY}}"
SNAPSHOT_TAG="agent-state-${SNAPSHOT_ID}"
SNAPSHOT_FILE="agent-state.tar.zst.enc"
SNAPSHOT_DIR="$(mktemp -d)"
SNAPSHOT_PATH="$SNAPSHOT_DIR/$SNAPSHOT_FILE"
SEALED_PAYLOAD="${SEALED_PAYLOAD:-$GITHUB_ACTION_PATH/sealed/payload.tar.seal}"
SEAL_DIR=""
DOCKER_FW_ACTIVE=0

remove_docker_firewall() {
  if [ "$DOCKER_FW_ACTIVE" -eq 1 ]; then
    sudo -n iptables -w -D DOCKER-USER -j DECA_DOCKER_OUT 2>/dev/null || true
    sudo -n iptables -w -F DECA_DOCKER_OUT 2>/dev/null || true
    sudo -n iptables -w -X DECA_DOCKER_OUT 2>/dev/null || true
    if command -v ip6tables >/dev/null 2>&1; then
      sudo -n ip6tables -w -D DOCKER-USER -j DECA_DOCKER_OUT 2>/dev/null || true
      sudo -n ip6tables -w -F DECA_DOCKER_OUT 2>/dev/null || true
      sudo -n ip6tables -w -X DECA_DOCKER_OUT 2>/dev/null || true
    fi
    DOCKER_FW_ACTIVE=0
  fi
}

cleanup() {
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  remove_docker_firewall
  rm -rf "$SNAPSHOT_DIR"
  # Never leave the decrypted payload on the runner.
  if [ -n "${SEAL_DIR:-}" ]; then
    chmod -R u+w "$SEAL_DIR" 2>/dev/null || true
    rm -rf "$SEAL_DIR"
  fi
}
trap cleanup EXIT

# Block container egress to the runner host, private ranges, link-local
# addresses and cloud metadata. Public internet on 80/443 (and DNS) stays
# open so the agent can install packages and reach the Deca API.
setup_docker_firewall() {
  if ! command -v iptables >/dev/null 2>&1; then
    sudo -n apt-get update -qq >/dev/null 2>&1 || true
    sudo -n apt-get install -y --no-install-recommends iptables >/dev/null 2>&1 || true
  fi
  command -v iptables >/dev/null 2>&1 || return 1
  HOST_V4="$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | sort -u | tr '\n' ' ' || true)"
  HOST_V6="$(ip -6 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | sort -u | tr '\n' ' ' || true)"
  local block_v4="0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.0.2.0/24 192.168.0.0/16 198.18.0.0/15 198.51.100.0/24 203.0.113.0/24 224.0.0.0/4 240.0.0.0/4"
  local block_v6="::/128 ::1/128 ::ffff:0:0/96 fc00::/7 fe80::/10 ff00::/8 2001:db8::/32"
  local tool
  for tool in iptables ip6tables; do
    if [ "$tool" = "ip6tables" ]; then
      command -v ip6tables >/dev/null 2>&1 || continue
    fi
    sudo -n "$tool" -w -N DECA_DOCKER_OUT 2>/dev/null || sudo -n "$tool" -w -F DECA_DOCKER_OUT
    sudo -n "$tool" -w -A DECA_DOCKER_OUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    for ns in $(awk '$1 == "nameserver" {print $2}' /etc/resolv.conf); do
      if [ "$tool" = "iptables" ]; then
        case "$ns" in *:*) continue ;; esac
      else
        case "$ns" in *:*) ;; *) continue ;; esac
      fi
      sudo -n "$tool" -w -A DECA_DOCKER_OUT -d "$ns" -p udp --dport 53 -j ACCEPT
      sudo -n "$tool" -w -A DECA_DOCKER_OUT -d "$ns" -p tcp --dport 53 -j ACCEPT
    done
    if [ "$tool" = "iptables" ]; then
      for cidr in $block_v4; do
        sudo -n "$tool" -w -A DECA_DOCKER_OUT -d "$cidr" -j REJECT
      done
      for ip in $HOST_V4; do
        sudo -n "$tool" -w -A DECA_DOCKER_OUT -d "${ip}/32" -j REJECT
      done
    else
      for cidr in $block_v6; do
        sudo -n "$tool" -w -A DECA_DOCKER_OUT -d "$cidr" -j REJECT
      done
      for ip in $HOST_V6; do
        sudo -n "$tool" -w -A DECA_DOCKER_OUT -d "${ip}/128" -j REJECT
      done
    fi
    sudo -n "$tool" -w -A DECA_DOCKER_OUT -p tcp -m multiport --dports 80,443 -j ACCEPT
    if [ "$tool" = "iptables" ]; then
      sudo -n "$tool" -w -A DECA_DOCKER_OUT -j REJECT --reject-with icmp-admin-prohibited
    else
      sudo -n "$tool" -w -A DECA_DOCKER_OUT -j REJECT --reject-with icmp6-adm-prohibited
    fi
    sudo -n "$tool" -w -I DOCKER-USER 1 -j DECA_DOCKER_OUT
  done
  DOCKER_FW_ACTIVE=1
}

if gh release download "$SNAPSHOT_TAG" --repo "$SNAPSHOT_REPO" --pattern "$SNAPSHOT_FILE" --dir "$SNAPSHOT_DIR" --clobber 2>/dev/null; then
  openssl enc -d -aes-256-cbc -pbkdf2 -salt -in "$SNAPSHOT_PATH" -out "$SNAPSHOT_DIR/agent-state.tar.zst" -pass env:DECA_AGENT_STATE_PASSWORD
  zstd -d -q -f "$SNAPSHOT_DIR/agent-state.tar.zst" -o "$SNAPSHOT_DIR/agent-state.tar"
  docker load -i "$SNAPSHOT_DIR/agent-state.tar"
  IMAGE="$STATE_IMAGE"
else
  BUILD_CONTEXT="$GITHUB_ACTION_PATH"
  if [ -f "$SEALED_PAYLOAD" ]; then
    # Fail closed: a sealed payload without its key must never silently
    # fall back to plaintext left in the repo.
    : "${SEAL_KEY:?SEAL_KEY is required to unseal $SEALED_PAYLOAD}"
    if ! python3 -c "import cryptography" 2>/dev/null; then
      python3 -m pip install --quiet cryptography 2>/dev/null \
        || python3 -m pip install --quiet --break-system-packages cryptography
    fi
    SEAL_DIR="$(mktemp -d)"
    python3 "$GITHUB_ACTION_PATH/seal/seal.py" unseal --in "$SEALED_PAYLOAD" --out "$SEAL_DIR/src"
    for f in Dockerfile.agent git-askpass.sh; do
      [ -f "$GITHUB_ACTION_PATH/$f" ] && cp "$GITHUB_ACTION_PATH/$f" "$SEAL_DIR/src/"
    done
    BUILD_CONTEXT="$SEAL_DIR/src"
  fi
  docker build -f "$GITHUB_ACTION_PATH/Dockerfile.agent" -t "$IMAGE" "$BUILD_CONTEXT"
fi

docker rm -f "$CONTAINER" >/dev/null 2>&1 || true

# Decrypt credentials on the host only.
export DECA_API_KEY_DECRYPTED="$(printf '%s' "$DECA_API_KEY" | openssl enc -d -aes-256-cbc -pbkdf2 -a -salt -md sha256 -pass env:DECA_AGENT_STATE_PASSWORD)"
if [ -n "${TARGET_GITHUB_PAT:-}" ]; then
  export GITHUB_PAT_DECRYPTED="$(printf '%s' "$TARGET_GITHUB_PAT" | openssl enc -d -aes-256-cbc -pbkdf2 -a -salt -md sha256 -pass env:DECA_AGENT_STATE_PASSWORD)"
fi
set +e
: "${GITHUB_PAT_DECRYPTED:=}"

# The agent container never gets the workflow job token, the seal key or
# the state password. A user-supplied PAT goes in only when Deca sent one.
DOCKER_ENV=(
  -e DECA_AGENT_JOB_ID
  -e DECA_AGENT_CHAT_SESSION_ID
  -e DECA_AGENT_TASK
  -e DECA_AGENT_API_BASE_URL
  -e DECA_AGENT_WORKER_TOKEN
  -e DECA_AGENT_MODEL
  -e DECA_API_KEY="$DECA_API_KEY_DECRYPTED"
  -e GIT_ASKPASS=/agent/harness/git-askpass.sh
  -e GIT_TERMINAL_PROMPT=0
)
if [ -n "$GITHUB_PAT_DECRYPTED" ]; then
  DOCKER_ENV+=(
    -e GITHUB_TOKEN="$GITHUB_PAT_DECRYPTED"
    -e GH_TOKEN="$GITHUB_PAT_DECRYPTED"
  )
fi

setup_docker_firewall

docker run --name "$CONTAINER" \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --pids-limit "${SANDBOX_PIDS:-512}" \
  --memory "${SANDBOX_MEMORY_MB:-4096}m" \
  --memory-swap "${SANDBOX_MEMORY_MB:-4096}m" \
  --cpus "${SANDBOX_CPUS:-2}" \
  --ulimit nofile=1024:1024 \
  --tmpfs /tmp:rw,nosuid,nodev,size=512m \
  "${DOCKER_ENV[@]}" \
  -w /agent/workspace \
  "$IMAGE" \
  python3 /agent/harness/runner.py
STATUS=$?
set -e

# Revoke DECA_API_KEY on terminal job completion
if [ "$STATUS" -eq 0 ] || [ "$STATUS" -eq 1 ]; then
  curl -s -X DELETE "${DECA_AGENT_API_BASE_URL%/}/deca-agents/v1/jobs/${DECA_AGENT_JOB_ID}/runner_key" \
    -H "X-Worker-Token: ${DECA_AGENT_WORKER_TOKEN}" >/dev/null || true
fi

# Commit the unprivileged container state; the host credentials were never
# in it.
unset GITHUB_PAT_DECRYPTED
docker commit "$CONTAINER" "$STATE_IMAGE"
docker save "$STATE_IMAGE" -o "$SNAPSHOT_DIR/agent-state.tar"
zstd -q -f "$SNAPSHOT_DIR/agent-state.tar" -o "$SNAPSHOT_DIR/agent-state.tar.zst"
openssl enc -aes-256-cbc -pbkdf2 -salt -in "$SNAPSHOT_DIR/agent-state.tar.zst" -out "$SNAPSHOT_PATH" -pass env:DECA_AGENT_STATE_PASSWORD

gh release delete "$SNAPSHOT_TAG" --repo "$SNAPSHOT_REPO" --yes 2>/dev/null || true
gh release create "$SNAPSHOT_TAG" "$SNAPSHOT_PATH" --repo "$SNAPSHOT_REPO" --draft --title "$SNAPSHOT_TAG" --notes "state" --latest=false

exit "$STATUS"
