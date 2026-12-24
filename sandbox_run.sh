#!/usr/bin/env bash
# Tight sandbox launcher for the Deca ACP Session runner.
#
# What it does for one job:
#   * creates a separate low-privilege user (no sudo, password locked);
#   * mounts a size-limited private filesystem for the workspace;
#   * copies only the public checkout, the unsealed harness and the state
#     file into private paths, then runs the agent in a bubblewrap sandbox
#     that exposes only a minimal root filesystem (no host home, no other
#     job workspaces, no host /tmp);
#   * limits egress with iptables owner rules to the Deca API and the
#     configured allowed hosts (TCP 443) plus the DNS resolver;
#   * applies CPU, memory, task and disk limits;
#   * runs the agent through log_shroud.py, so no command output reaches the
#     public job log;
#   * on exit (success or failure) copies the state file back, removes the
#     workspace, harness copy and user, and removes the firewall rules.
#
# Required env (set by the workflow):
#   DECA_SESSION_ID, ACP_RELAY_URL, HARNESS_SRC, WORKSPACE_SRC
# Optional env:
#   DECA_API_KEY, DECA_API_BASE_URL, ACP_SESSION_TOKEN,
#   DECA_AGENT_CHAT_SESSION_ID, DECA_AGENT_STATE_PASSWORD, GH_TOKEN,
#   ACP_STATE_DIR, SANDBOX_ALLOWED_HOSTS, SANDBOX_MODE (acp|claude),
#   SANDBOX_CPU_QUOTA (default 200%), SANDBOX_CPU_SECONDS (default 7200),
#   SANDBOX_MEMORY_MB (default 4096), SANDBOX_DISK_MB (default 4096),
#   SANDBOX_PIDS (default 512)
set -euo pipefail

: "${DECA_SESSION_ID:?DECA_SESSION_ID is required}"
: "${ACP_RELAY_URL:?ACP_RELAY_URL is required}"
: "${HARNESS_SRC:?HARNESS_SRC is required}"
: "${WORKSPACE_SRC:?WORKSPACE_SRC is required}"

DECA_API_BASE_URL="${DECA_API_BASE_URL:-https://api.genlabs.dev}"
SANDBOX_MODE="${SANDBOX_MODE:-acp}"
SANDBOX_ALLOWED_HOSTS="${SANDBOX_ALLOWED_HOSTS:-api.genlabs.dev}"
SANDBOX_CPU_QUOTA="${SANDBOX_CPU_QUOTA:-200%}"
SANDBOX_CPU_SECONDS="${SANDBOX_CPU_SECONDS:-7200}"
SANDBOX_MEMORY_MB="${SANDBOX_MEMORY_MB:-4096}"
SANDBOX_DISK_MB="${SANDBOX_DISK_MB:-4096}"
SANDBOX_PIDS="${SANDBOX_PIDS:-512}"
AGENT_USER="${SANDBOX_USER:-decaagent}"
HOST_STATE_DIR="${ACP_STATE_DIR:-/tmp/cloud-agent-state}"
ID="$(printf '%s' "$DECA_SESSION_ID" | sha256sum | cut -c1-16)"
RUN_ROOT="/srv/deca-sandbox/${ID}"
WORK_DIR="${RUN_ROOT}/workspace"
DISK_IMG="${RUN_ROOT}/disk.img"
AGENT_HOME="/home/${AGENT_USER}"
ENV_FILE="${AGENT_HOME}/deca-env"
SHROUD_SRC="${WORKSPACE_SRC}/log_shroud.py"
RUNNER_UID="$(id -u)"
RUNNER_GID="$(id -g)"
MOUNT_KIND=""
FW4_ACTIVE=0
FW6_ACTIVE=0
AGENT_UID=""
AGENT_GID=""

if [ ! -f "$SHROUD_SRC" ]; then
  echo "deca-sandbox: missing log shroud" >&2
  exit 1
fi
if [ ! -f "${WORKSPACE_SRC}/sandbox_run.sh" ]; then
  echo "deca-sandbox: missing sandbox script" >&2
  exit 1
fi
PYTHON_BIN="$(command -v python3 || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "deca-sandbox: python3 not found" >&2
  exit 1
fi

as_root() {
  sudo -n "$@"
}

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  set +e

  # Keep the state file the workflow saves after this step. Nothing else
  # from the sandbox workspace leaves.
  if [ -n "$AGENT_HOME" ] && [ -d "${AGENT_HOME}/state" ]; then
    as_root mkdir -p "$HOST_STATE_DIR"
    as_root cp -a "${AGENT_HOME}/state/." "${HOST_STATE_DIR}/" 2>/dev/null
    as_root chown -R "${RUNNER_UID}:${RUNNER_GID}" "$HOST_STATE_DIR" 2>/dev/null
  fi

  if [ -n "$AGENT_UID" ]; then
    as_root pkill -9 -u "$AGENT_UID" 2>/dev/null
  fi

  if [ "$FW4_ACTIVE" -eq 1 ]; then
    as_root iptables -w -D OUTPUT -m owner --uid-owner "$AGENT_UID" -j DECA_SANDBOX_OUT 2>/dev/null
    as_root iptables -w -F DECA_SANDBOX_OUT 2>/dev/null
    as_root iptables -w -X DECA_SANDBOX_OUT 2>/dev/null
  fi
  if [ "$FW6_ACTIVE" -eq 1 ]; then
    as_root ip6tables -w -D OUTPUT -m owner --uid-owner "$AGENT_UID" -j DECA_SANDBOX_OUT 2>/dev/null
    as_root ip6tables -w -F DECA_SANDBOX_OUT 2>/dev/null
    as_root ip6tables -w -X DECA_SANDBOX_OUT 2>/dev/null
  fi

  if [ "$MOUNT_KIND" = "loop" ] || [ "$MOUNT_KIND" = "tmpfs" ]; then
    as_root umount -l "$WORK_DIR" 2>/dev/null
  fi
  if [ -n "$RUN_ROOT" ]; then
    as_root rm -rf "$RUN_ROOT" 2>/dev/null
  fi
  if [ -n "$AGENT_HOME" ] && [ -d "$AGENT_HOME" ]; then
    as_root rm -rf "$AGENT_HOME" 2>/dev/null
  fi
  if [ -n "$AGENT_UID" ]; then
    as_root userdel -r "$AGENT_USER" >/dev/null 2>&1
    echo "deca-sandbox: cleanup complete"
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# ── Low-privilege user ───────────────────────────────────────────────
if ! id -u "$AGENT_USER" >/dev/null 2>&1; then
  as_root useradd --create-home --home-dir "$AGENT_HOME" --shell /bin/bash "$AGENT_USER" >/dev/null
fi
as_root passwd -l "$AGENT_USER" >/dev/null 2>&1 || true
as_root usermod -G "$AGENT_USER" "$AGENT_USER" >/dev/null 2>&1 || true
as_root chmod 700 "$AGENT_HOME"
AGENT_UID="$(id -u "$AGENT_USER")"
AGENT_GID="$(id -g "$AGENT_USER")"

# ── Private, size-limited workspace ──────────────────────────────────
as_root mkdir -p /srv/deca-sandbox
as_root rm -rf "$RUN_ROOT"
as_root mkdir -p "$WORK_DIR"
as_root chmod 711 "$RUN_ROOT"
as_root truncate -s "${SANDBOX_DISK_MB}M" "$DISK_IMG"
as_root chmod 600 "$DISK_IMG"
if as_root mkfs.ext4 -q -F "$DISK_IMG" >/dev/null 2>&1 \
    && as_root mount -o loop,noatime,nosuid,nodev "$DISK_IMG" "$WORK_DIR" 2>/dev/null; then
  MOUNT_KIND="loop"
else
  as_root mount -t tmpfs -o "size=${SANDBOX_DISK_MB}M,nosuid,nodev,noatime" tmpfs "$WORK_DIR"
  MOUNT_KIND="tmpfs"
fi
as_root chown "${AGENT_UID}:${AGENT_GID}" "$WORK_DIR"
as_root chmod 700 "$WORK_DIR"

# Copy only the public checkout into the private workspace.
as_root cp -a "${WORKSPACE_SRC}/." "${WORK_DIR}/"
as_root chown -R "${AGENT_UID}:${AGENT_GID}" "$WORK_DIR"
as_root chmod 700 "$WORK_DIR"

# Copy the unsealed harness into a private directory for this job only.
as_root install -d -m 700 -o "$AGENT_UID" -g "$AGENT_GID" \
  "${AGENT_HOME}/harness" "${AGENT_HOME}/state"
as_root cp -a "${HARNESS_SRC}/." "${AGENT_HOME}/harness/"
as_root chown -R "${AGENT_UID}:${AGENT_GID}" "${AGENT_HOME}/harness"
as_root chmod -R go-rwx "${AGENT_HOME}/harness"

# Bring in the restored state file, if any.
if [ -d "$HOST_STATE_DIR" ]; then
  as_root cp -a "${HOST_STATE_DIR}/." "${AGENT_HOME}/state/" 2>/dev/null || true
  as_root chown -R "${AGENT_UID}:${AGENT_GID}" "${AGENT_HOME}/state"
fi
as_root chmod 700 "${AGENT_HOME}/state"

# ── Environment file (never printed; 0600 for the sandbox user) ──────
as_root install -m 600 -o "$AGENT_UID" -g "$AGENT_GID" /dev/null "$ENV_FILE"
ENV_CONTENT="$(python3 - "$AGENT_HOME" "$PYTHON_BIN" "$DECA_API_BASE_URL" "$DECA_SESSION_ID" "$ACP_RELAY_URL" <<'PY'
import os, shlex, sys
home, py_bin, api_base, session_id, relay_url = sys.argv[1:6]
keys = [
    "PATH", "ACP_SESSION_TOKEN", "DECA_API_KEY", "DECA_AGENT_CHAT_SESSION_ID",
    "GH_TOKEN", "DECA_AGENT_STATE_PASSWORD", "ACP_IDLE_S",
    "ACP_IDLE_KEEPALIVE_S",
]
values = {key: os.environ.get(key, "") for key in keys}
values.update({
    "HOME": home,
    "LANG": "C.UTF-8",
    "ACP_STATE_DIR": f"{home}/state",
    "ACP_ATTACHMENTS_DIR": f"{home}/work/attachments",
    "DECA_SESSION_ID": session_id,
    "DECA_API_BASE_URL": api_base,
    "ACP_RELAY_URL": relay_url,
    "PYTHON_BIN": py_bin,
    "DECA_AGENT_API_BASE_URL": api_base,
})
for key, value in values.items():
    print(f"{key}={shlex.quote(value)}")
PY
)"
if [ -z "$ENV_CONTENT" ]; then
  echo "deca-sandbox: could not prepare environment" >&2
  exit 1
fi
printf '%s\n' "$ENV_CONTENT" | as_root tee "$ENV_FILE" >/dev/null

# ── Egress firewall: only allowed hosts (443) and the resolver ───────
HOSTS="$(python3 - <<'PY'
import os
from urllib.parse import urlparse
hosts = set()
for raw in (
    os.environ.get("SANDBOX_ALLOWED_HOSTS", ""),
    os.environ.get("DECA_API_BASE_URL", ""),
    os.environ.get("ACP_RELAY_URL", ""),
):
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        parsed = urlparse(item if "://" in item else "//" + item)
        if parsed.hostname:
            hosts.add(parsed.hostname)
print(" ".join(sorted(hosts)))
PY
)"
if [ -z "$HOSTS" ]; then
  echo "deca-sandbox: no allowed hosts" >&2
  exit 1
fi

ALLOW_V4=""
ALLOW_V6=""
for host in $HOSTS; do
  v4="$(getent ahostsv4 "$host" 2>/dev/null | awk '{print $1}' | sort -u || true)"
  v6="$(getent ahostsv6 "$host" 2>/dev/null | awk '{print $1}' | sort -u || true)"
  ALLOW_V4="$ALLOW_V4 $v4"
  ALLOW_V6="$ALLOW_V6 $v6"
done
ALLOW_V4="$(printf '%s\n' $ALLOW_V4 | sort -u | tr '\n' ' ')"
ALLOW_V6="$(printf '%s\n' $ALLOW_V6 | sort -u | tr '\n' ' ')"
if [ -z "${ALLOW_V4// /}" ] && [ -z "${ALLOW_V6// /}" ]; then
  echo "deca-sandbox: allowed hosts did not resolve" >&2
  exit 1
fi

set_firewall() {
  local tool="$1"
  local uid="$2"
  local allow="$3"
  local resolver_tool="$4"
  shift 4
  as_root "$tool" -w -N DECA_SANDBOX_OUT 2>/dev/null || as_root "$tool" -w -F DECA_SANDBOX_OUT
  as_root "$tool" -w -A DECA_SANDBOX_OUT -o lo -j ACCEPT
  as_root "$tool" -w -A DECA_SANDBOX_OUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  for ns in $(awk '$1 == "nameserver" {print $2}' /etc/resolv.conf); do
    # Resolver addresses are family-specific: never pass an IPv4 resolver to
    # ip6tables (or an IPv6 resolver to iptables).
    if [ "$tool" = "iptables" ]; then
      case "$ns" in *:*) continue ;; esac
    else
      case "$ns" in *:*) ;; *) continue ;; esac
    fi
    as_root "$tool" -w -A DECA_SANDBOX_OUT -d "$ns" -p udp --dport 53 -j ACCEPT
    as_root "$tool" -w -A DECA_SANDBOX_OUT -d "$ns" -p tcp --dport 53 -j ACCEPT
  done
  for ip in $allow; do
    as_root "$tool" -w -A DECA_SANDBOX_OUT -d "$ip" -p tcp --dport 443 -j ACCEPT
  done
  as_root "$tool" -w -A DECA_SANDBOX_OUT -j REJECT --reject-with "$resolver_tool"
  as_root "$tool" -w -I OUTPUT 1 -m owner --uid-owner "$uid" -j DECA_SANDBOX_OUT
}

set_firewall iptables "$AGENT_UID" "$ALLOW_V4" icmp-admin-prohibited
FW4_ACTIVE=1
if command -v ip6tables >/dev/null 2>&1; then
  set_firewall ip6tables "$AGENT_UID" "$ALLOW_V6" icmp6-adm-prohibited
  FW6_ACTIVE=1
else
  echo "deca-sandbox: ip6tables is required" >&2
  exit 1
fi
echo "deca-sandbox: started user=${AGENT_USER}"

# ── Build the child command and the sandbox ──────────────────────────
if [ "$SANDBOX_MODE" = "claude" ]; then
  CHILD=( "$PYTHON_BIN" "/home/${AGENT_USER}/work/acp_claude.py" "$ACP_RELAY_URL" )
elif [ -f "${WORKSPACE_SRC}/acp_launch.py" ]; then
  CHILD=( "$PYTHON_BIN" "/home/${AGENT_USER}/work/acp_launch.py" /opt/deca-harness/acp_bridge.py "$ACP_RELAY_URL" )
else
  CHILD=( "$PYTHON_BIN" /opt/deca-harness/acp_bridge.py "$ACP_RELAY_URL" )
fi

BWRAP_BIN="$(command -v bwrap || true)"
if [ -z "$BWRAP_BIN" ]; then
  echo "deca-sandbox: bubblewrap is required" >&2
  exit 1
fi

BWRAP=(
  "$BWRAP_BIN"
  --die-with-parent
  --new-session
  --unshare-user --unshare-pid --unshare-ipc --unshare-uts --unshare-cgroup-try
  --share-net
  --uid "$AGENT_UID" --gid "$AGENT_GID"
  --cap-drop ALL
  --clearenv
  --setenv PATH "$PATH"
  --setenv HOME "/home/${AGENT_USER}"
  --proc /proc
  --dev /dev
  --tmpfs /tmp
  --tmpfs /run
  --dir /run/deca
  --ro-bind "$ENV_FILE" /run/deca/env
  --dir /etc
  --dir "/home/${AGENT_USER}"
  --dir "/home/${AGENT_USER}/work"
  --dir "/home/${AGENT_USER}/state"
  --bind "$WORK_DIR" "/home/${AGENT_USER}/work"
  --bind "${AGENT_HOME}/state" "/home/${AGENT_USER}/state"
)
bind_ro_if_exists() {
  if [ -e "$1" ]; then
    BWRAP+=( --ro-bind "$1" "$1" )
  fi
}
for path in /usr /bin /lib /lib64 /sbin /usr/local /opt \
  /etc/ssl /etc/ca-certificates /etc/alternatives /etc/ld.so.cache \
  /etc/passwd /etc/group /etc/nsswitch.conf /etc/hosts /etc/resolv.conf \
  /etc/localtime /etc/mime.types; do
  bind_ro_if_exists "$path"
done
# Mount the unsealed harness after /opt, or the /opt bind would cover it.
BWRAP+=( --ro-bind "${AGENT_HOME}/harness" /opt/deca-harness )

RUNNER_PATH="$PATH"
printf -v INNER_SCRIPT '%s' "set -a; . /run/deca/env; set +a; exec \"\$PYTHON_BIN\" /home/${AGENT_USER}/work/log_shroud.py -- \"\$@\""
BWRAP+=( --chdir "/home/${AGENT_USER}/work" -- /bin/bash -c "$INNER_SCRIPT" _ "${CHILD[@]}" )

run_limited() {
  if command -v systemd-run >/dev/null 2>&1 && [ -d /run/systemd/system ] \
      && as_root systemd-run --scope --quiet --collect true >/dev/null 2>&1; then
    as_root systemd-run --scope --quiet --collect \
      -p "MemoryMax=${SANDBOX_MEMORY_MB}M" \
      -p "MemorySwapMax=0" \
      -p "CPUQuota=${SANDBOX_CPU_QUOTA}" \
      -p "TasksMax=${SANDBOX_PIDS}" \
      -- "${BWRAP[@]}"
  else
    local fsize=$(( SANDBOX_DISK_MB * 1024 * 1024 ))
    as_root prlimit \
      --cpu="$SANDBOX_CPU_SECONDS" \
      --fsize="$fsize" \
      --nproc="$SANDBOX_PIDS" \
      --nofile=1024 \
      -- "${BWRAP[@]}"
  fi
}

set +e
run_limited
STATUS=$?
set -e
exit "$STATUS"
