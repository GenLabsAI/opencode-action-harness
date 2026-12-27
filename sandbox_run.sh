#!/usr/bin/env bash
# Tight sandbox launcher for a Deca cloud runner job.
#
# What it does for one job:
#   * creates a separate low-privilege user (no sudo, password locked);
#   * mounts a size-limited private filesystem for the workspace;
#   * copies only the public checkout, the unsealed harness and this
#     session's state file into private paths, then runs the agent in a
#     bubblewrap sandbox that exposes only a minimal root filesystem (no
#     host home, no other job workspaces, no host /tmp, no docker socket);
#   * drops every capability, uses a new user/pid/ipc/uts/cgroup namespace
#     and no_new_privs;
#   * limits egress with iptables owner rules: public internet on TCP 80
#     and 443 plus DNS, and a hard reject for host addresses, private
#     ranges, link-local addresses and cloud metadata endpoints;
#   * applies CPU, memory, task and disk limits;
#   * runs the agent through log_shroud.py, so no command output reaches the
#     public job log;
#   * on exit (success or failure) copies the state file back, removes the
#     workspace, harness copy and user, and removes the firewall rules.
#
# The sandbox never receives the workflow job token, the seal key or the
# state password. A job that genuinely needs a user-supplied GitHub token
# gets that one token from SANDBOX_GITHUB_TOKEN.
#
# Required env (set by the workflow):
#   DECA_SESSION_ID, ACP_RELAY_URL, HARNESS_SRC, WORKSPACE_SRC
# Optional env:
#   DECA_API_KEY, DECA_API_BASE_URL, ACP_SESSION_TOKEN,
#   DECA_AGENT_CHAT_SESSION_ID, SANDBOX_GITHUB_TOKEN, COMMAND,
#   ACP_STATE_DIR, SANDBOX_MODE (acp|claude|terminal|probe),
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
RUNNER_HOME="${HOME:-}"

if [ ! -f "$SHROUD_SRC" ]; then
  exit 1
fi
if [ ! -f "${WORKSPACE_SRC}/sandbox_run.sh" ]; then
  exit 1
fi
PYTHON_BIN="$(command -v python3 || true)"
if [ -z "$PYTHON_BIN" ]; then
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
    as_root cp -a "${AGENT_HOME}/state/." "$HOST_STATE_DIR/" 2>/dev/null
    as_root chown -R "${RUNNER_UID}:${RUNNER_GID}" "$HOST_STATE_DIR" 2>/dev/null
  fi
  if [ "$SANDBOX_MODE" = "terminal" ] && [ -n "$AGENT_HOME" ]; then
    if [ -d "${AGENT_HOME}/.config/crush" ]; then
      as_root rm -rf "${HOST_STATE_DIR}/terminal-config"
      as_root cp -a "${AGENT_HOME}/.config/crush" "${HOST_STATE_DIR}/terminal-config" 2>/dev/null
    fi
    if [ -d "${AGENT_HOME}/.local" ]; then
      as_root rm -rf "${HOST_STATE_DIR}/terminal-local"
      as_root cp -a "${AGENT_HOME}/.local" "${HOST_STATE_DIR}/terminal-local" 2>/dev/null
    fi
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
as_root chown -R "${AGENT_UID}:${AGENT_GID}" "${WORK_DIR}"
as_root chmod 700 "$WORK_DIR"

# Copy the unsealed harness into a private directory for this job only.
as_root install -d -m 700 -o "${AGENT_UID}" -g "${AGENT_GID}" \
  "${AGENT_HOME}/harness" "${AGENT_HOME}/state" \
  "${AGENT_HOME}/.config" "${AGENT_HOME}/.local"
as_root cp -a "${HARNESS_SRC}/." "${AGENT_HOME}/harness/"
as_root chown -R "${AGENT_UID}:${AGENT_GID}" "${AGENT_HOME}/harness"
as_root chmod -R go-rwx "${AGENT_HOME}/harness"

# Bring in the restored state file, if any.
if [ -d "$HOST_STATE_DIR" ]; then
  as_root cp -a "${HOST_STATE_DIR}/." "${AGENT_HOME}/state/" 2>/dev/null || true
  as_root chown -R "${AGENT_UID}:${AGENT_GID}" "${AGENT_HOME}/state"
fi
as_root chmod 700 "${AGENT_HOME}/state"

# The terminal agent needs its config and local installs inside the sandbox.
if [ "$SANDBOX_MODE" = "terminal" ]; then
  if [ -n "$RUNNER_HOME" ] && [ -d "${RUNNER_HOME}/.config/crush" ]; then
    as_root cp -a "${RUNNER_HOME}/.config/crush" "${AGENT_HOME}/.config/crush"
  fi
  if [ -n "$RUNNER_HOME" ] && [ -d "${RUNNER_HOME}/.local" ]; then
    as_root cp -a "${RUNNER_HOME}/.local/." "${AGENT_HOME}/.local/"
  fi
  as_root chown -R "${AGENT_UID}:${AGENT_GID}" "${AGENT_HOME}/.config" "${AGENT_HOME}/.local"
  as_root chmod 700 "${AGENT_HOME}/.config" "${AGENT_HOME}/.local"
fi

# ── Environment file (never printed; 0600 for the sandbox user) ──────
as_root install -m 600 -o "${AGENT_UID}" -g "${AGENT_GID}" /dev/null "$ENV_FILE"
ENV_CONTENT="$(SANDBOX_MODE="$SANDBOX_MODE" python3 - "$AGENT_HOME" "$PYTHON_BIN" "$DECA_API_BASE_URL" "$DECA_SESSION_ID" "$ACP_RELAY_URL" "${COMMAND:-crush}" <<'PY'
import os, shlex, sys
home, py_bin, api_base, session_id, relay_url, command = sys.argv[1:7]
mode = os.environ.get("SANDBOX_MODE", "acp")
# Never pass the workflow job token, the seal key, the state password or
# the worker token. Only the per-session API key and relay token go in.
keys = [
    "PATH", "ACP_SESSION_TOKEN", "DECA_API_KEY", "DECA_AGENT_CHAT_SESSION_ID",
    "ACP_IDLE_S", "ACP_IDLE_KEEPALIVE_S",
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
if mode == "terminal":
    values.update({
        "TERM": "xterm-256color",
        "COLUMNS": "120",
        "LINES": "40",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/deca-harness/git-askpass.sh",
        "DECA_AGENT_COMMAND": command,
    })
    # A user-supplied GitHub token is passed only when the job got one.
    pat = os.environ.get("SANDBOX_GITHUB_TOKEN", "")
    if pat:
        values["GH_TOKEN"] = pat
        values["GITHUB_TOKEN"] = pat
for key, value in values.items():
    print(f"{key}={shlex.quote(value)}")
PY
)"
if [ -z "$ENV_CONTENT" ]; then
  exit 1
fi
printf '%s\n' "$ENV_CONTENT" | as_root tee "$ENV_FILE" >/dev/null

# ── Egress firewall: public internet (80/443) and DNS, nothing local ─
# The runner's own addresses are blocked explicitly. Private ranges,
# link-local, loopback, multicast and cloud metadata (169.254.169.254 and
# similar) are rejected before the public allow rule.
HOST_V4="$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | sort -u | tr '\n' ' ' || true)"
HOST_V6="$(ip -6 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | sort -u | tr '\n' ' ' || true)"

set_firewall() {
  local tool="$1"
  local uid="$2"
  local reject="$3"
  local block_v4="0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.0.2.0/24 192.168.0.0/16 198.18.0.0/15 198.51.100.0/24 203.0.113.0/24 224.0.0.0/4 240.0.0.0/4"
  local block_v6="::/128 ::1/128 ::ffff:0:0/96 fc00::/7 fe80::/10 ff00::/8 2001:db8::/32"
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
  if [ "$tool" = "iptables" ]; then
    for cidr in $block_v4; do
      as_root "$tool" -w -A DECA_SANDBOX_OUT -d "$cidr" -j REJECT
    done
    for ip in $HOST_V4; do
      as_root "$tool" -w -A DECA_SANDBOX_OUT -d "${ip}/32" -j REJECT
    done
  else
    for cidr in $block_v6; do
      as_root "$tool" -w -A DECA_SANDBOX_OUT -d "$cidr" -j REJECT
    done
    for ip in $HOST_V6; do
      as_root "$tool" -w -A DECA_SANDBOX_OUT -d "${ip}/128" -j REJECT
    done
  fi
  as_root "$tool" -w -A DECA_SANDBOX_OUT -p tcp -m multiport --dports 80,443 -j ACCEPT
  as_root "$tool" -w -A DECA_SANDBOX_OUT -j REJECT --reject-with "$reject"
  as_root "$tool" -w -I OUTPUT 1 -m owner --uid-owner "$uid" -j DECA_SANDBOX_OUT
}

set_firewall iptables "$AGENT_UID" icmp-admin-prohibited
FW4_ACTIVE=1
if command -v ip6tables >/dev/null 2>&1; then
  set_firewall ip6tables "$AGENT_UID" icmp6-adm-prohibited
  FW6_ACTIVE=1
else
  exit 1
fi

# ── Build the child command and the sandbox ──────────────────────────
if [ "$SANDBOX_MODE" = "probe" ]; then
  CHILD=( "$PYTHON_BIN" "/home/${AGENT_USER}/work/sandbox_probe.py" )
elif [ "$SANDBOX_MODE" = "terminal" ]; then
  CHILD=( "$PYTHON_BIN" "/deca-harness/terminal_runner.py"
    --relay-url "$ACP_RELAY_URL"
    --session-token "${ACP_SESSION_TOKEN:-}"
    --api-base-url "$DECA_API_BASE_URL"
    --deca-api-key "${DECA_API_KEY:-}"
    --session-id "$DECA_SESSION_ID"
    --command "${COMMAND:-crush}" )
elif [ "$SANDBOX_MODE" = "claude" ]; then
  CHILD=( "$PYTHON_BIN" "/home/${AGENT_USER}/work/acp_claude.py" "$ACP_RELAY_URL" )
elif [ -f "${WORKSPACE_SRC}/acp_launch.py" ]; then
  CHILD=( "$PYTHON_BIN" "/home/${AGENT_USER}/work/acp_launch.py" /deca-harness/acp_bridge.py "$ACP_RELAY_URL" )
else
  CHILD=( "$PYTHON_BIN" /deca-harness/acp_bridge.py "$ACP_RELAY_URL" )
fi

BWRAP_BIN="$(command -v bwrap || true)"
if [ -z "$BWRAP_BIN" ]; then
  exit 1
fi

BWRAP=(
  sudo -n -u "$AGENT_USER" -- "$BWRAP_BIN"
  --die-with-parent
  --new-session
  --unshare-user --unshare-pid --unshare-ipc --unshare-uts --unshare-cgroup-try
  --share-net
  --hostname deca-sandbox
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
  --bind "${AGENT_HOME}/.config" "/home/${AGENT_USER}/.config"
  --bind "${AGENT_HOME}/.local" "/home/${AGENT_USER}/.local"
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
# Mount the unsealed harness outside /opt, which is itself a read-only bind.
BWRAP+=( --ro-bind "${AGENT_HOME}/harness" /deca-harness )

if [ "$SANDBOX_MODE" = "probe" ]; then
  # The self-test probe must return its JSON result to the test step.
  printf -v INNER_SCRIPT '%s' "set -a; . /run/deca/env; set +a; exec \"\$@\""
else
  printf -v INNER_SCRIPT '%s' "set -a; . /run/deca/env; set +a; exec \"\$PYTHON_BIN\" /home/${AGENT_USER}/work/log_shroud.py -- \"\$@\""
fi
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
