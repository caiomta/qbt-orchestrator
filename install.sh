#!/usr/bin/env bash
set -euo pipefail

# Portable user-scoped installer for qbt-orchestrator.
# Installs binaries to ~/.local/bin, config to ~/.config/qbt-orchestrator,
# state dir to ~/.local/share/qbt-orchestrator, and systemd --user units.

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

BIN_DIR="$HOME/.local/bin"
CONFIG_DIR="$HOME/.config/qbt-orchestrator"
STATE_DIR="$HOME/.local/share/qbt-orchestrator"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"

# Defaults
QBT_URL="http://127.0.0.1:5002"
STAGING_DIR="$HOME/staging"
MOUNT_DIR="$HOME/mnt/sftp-torrents"
REMOTE_HOST="198.51.100.10"
REMOTE_PORT="2022"
REMOTE_USER="${USER:-$(id -un)}"
REMOTE_DIR=""
SSH_KEY_PATH="$HOME/.ssh/id_ed25519_sftp_torrents"
KNOWN_HOSTS_PATH="$HOME/.ssh/known_hosts"
QBT_USER="${USER:-$(id -un)}"
PAUSE_GIB="10.0"
RESUME_GIB="15.0"
RESERVE_GIB="12.0"

NON_INTERACTIVE=0
FORCE=0
ENABLE_TIMER=0
CHECK_DEPS_ONLY=0
UNINSTALL=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]

Install qbt-orchestrator in user scope (~/.local/bin, ~/.config, systemd --user).

Options:
  --check-deps           Verify system dependencies and exit
  --non-interactive      Do not prompt; use defaults and CLI flags
  --force                Overwrite existing config.json / credentials.json
  --enable-timer         Enable and start qbt-orchestrator.timer (requires non-empty password)
  --uninstall            Disable timer and remove installed scripts and systemd units
  --qbt-url URL          qBittorrent WebUI URL (default: http://127.0.0.1:5002)
  --staging-dir DIR      Local SSD staging directory (default: ~/staging)
  --mount-dir DIR        Local SSHFS mountpoint (default: ~/mnt/sftp-torrents)
  --remote-host HOST     Remote SFTP host or IP (default: 198.51.100.10)
  --remote-port PORT     Remote SFTP port (default: 2022)
  --remote-user USER     Remote SFTP username (default: current user)
  --remote-dir DIR       Remote destination directory (default: /home/<remote-user>/Torrents)
  --ssh-key PATH         SSH private key for SFTP (default: ~/.ssh/id_ed25519_sftp_torrents)
  --known-hosts PATH     SSH known_hosts path (default: ~/.ssh/known_hosts)
  --qbt-user USER        qBittorrent WebUI username (default: current user)
  --pause-gib FLOAT      Disk guard pause threshold in GiB (default: 10.0)
  --resume-gib FLOAT     Disk guard resume threshold in GiB (default: 15.0)
  --reserve-gib FLOAT    Staging safety reserve in GiB (default: 12.0)
  -h, --help             Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check-deps) CHECK_DEPS_ONLY=1; shift ;;
    --non-interactive) NON_INTERACTIVE=1; shift ;;
    --force) FORCE=1; shift ;;
    --enable-timer) ENABLE_TIMER=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --qbt-url) QBT_URL="$2"; shift 2 ;;
    --staging-dir) STAGING_DIR="$2"; shift 2 ;;
    --mount-dir) MOUNT_DIR="$2"; shift 2 ;;
    --remote-host) REMOTE_HOST="$2"; shift 2 ;;
    --remote-port) REMOTE_PORT="$2"; shift 2 ;;
    --remote-user) REMOTE_USER="$2"; shift 2 ;;
    --remote-dir) REMOTE_DIR="$2"; shift 2 ;;
    --ssh-key) SSH_KEY_PATH="$2"; shift 2 ;;
    --known-hosts) KNOWN_HOSTS_PATH="$2"; shift 2 ;;
    --qbt-user) QBT_USER="$2"; shift 2 ;;
    --pause-gib) PAUSE_GIB="$2"; shift 2 ;;
    --resume-gib) RESUME_GIB="$2"; shift 2 ;;
    --reserve-gib) RESERVE_GIB="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

if [[ -z "$REMOTE_DIR" ]]; then
  REMOTE_DIR="/home/${REMOTE_USER}/Torrents"
fi

check_dependencies() {
  local missing_req=()
  local missing_opt=()

  echo "==> Checking dependencies..."

  if ! command -v python3 >/dev/null 2>&1; then
    missing_req+=("python3 (>= 3.10)")
  else
    if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
      missing_req+=("python3 >= 3.10 (found $(python3 --version 2>&1))")
    fi
  fi

  for cmd in rclone sshfs ssh mountpoint timeout; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
      missing_req+=("$cmd")
    fi
  done

  if ! command -v fusermount3 >/dev/null 2>&1 && ! command -v fusermount >/dev/null 2>&1; then
    missing_req+=("fusermount3/fusermount (fuse3)")
  fi

  for cmd in qbittorrent-nox systemctl systemd-run; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
      missing_opt+=("$cmd")
    fi
  done

  if [[ ${#missing_req[@]} -gt 0 ]]; then
    echo "ERROR: Missing required dependencies:" >&2
    printf '  - %s\n' "${missing_req[@]}" >&2
    cat <<'EOF' >&2

Install examples:
  Debian / Ubuntu:
    sudo apt update && sudo apt install -y python3 rclone sshfs fuse3 openssh-client util-linux coreutils qbittorrent-nox
  Fedora / RHEL:
    sudo dnf install -y python3 rclone fuse-sshfs fuse3 openssh-clients util-linux coreutils qbittorrent-nox
  Arch Linux:
    sudo pacman -S --needed python rclone sshfs fuse3 openssh util-linux coreutils qbittorrent-nox
EOF
    return 1
  fi

  echo "    Required dependencies: OK"
  if [[ ${#missing_opt[@]} -gt 0 ]]; then
    echo "    Optional/recommended tools not found in PATH: ${missing_opt[*]}"
  else
    echo "    Optional/recommended tools: OK"
  fi
  return 0
}

do_uninstall() {
  echo "==> Uninstalling qbt-orchestrator (user scope)..."
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now qbt-orchestrator.timer 2>/dev/null || true
    systemctl --user stop qbt-orchestrator.service 2>/dev/null || true
  fi

  rm -f \
    "$BIN_DIR/qbt-orchestrator" \
    "$BIN_DIR/mount-torrents" \
    "$SYSTEMD_USER_DIR/qbt-orchestrator.service" \
    "$SYSTEMD_USER_DIR/qbt-orchestrator.timer"

  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload 2>/dev/null || true
  fi

  echo "Removed scripts and systemd units."
  echo "Preserved data/config directories (remove manually if desired):"
  echo "  - $CONFIG_DIR"
  echo "  - $STATE_DIR"
  echo "  - $STAGING_DIR"
  echo "  - $MOUNT_DIR"
}

prompt_val() {
  local label="$1"
  local current="$2"
  local reply=""
  read -r -p "$label [$current]: " reply
  if [[ -n "$reply" ]]; then
    printf '%s' "$reply"
  else
    printf '%s' "$current"
  fi
}

if [[ "$UNINSTALL" -eq 1 ]]; then
  do_uninstall
  exit 0
fi

check_dependencies

if [[ "$CHECK_DEPS_ONLY" -eq 1 ]]; then
  exit 0
fi

if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
  echo ""
  echo "==> Configuration (press Enter to accept defaults)"
  QBT_URL="$(prompt_val 'qBittorrent WebUI URL' "$QBT_URL")"
  QBT_USER="$(prompt_val 'qBittorrent WebUI username' "$QBT_USER")"
  STAGING_DIR="$(prompt_val 'Local staging directory' "$STAGING_DIR")"
  MOUNT_DIR="$(prompt_val 'Local SSHFS mountpoint' "$MOUNT_DIR")"
  REMOTE_HOST="$(prompt_val 'Remote SFTP host/IP' "$REMOTE_HOST")"
  REMOTE_PORT="$(prompt_val 'Remote SFTP port' "$REMOTE_PORT")"
  REMOTE_USER="$(prompt_val 'Remote SFTP username' "$REMOTE_USER")"
  REMOTE_DIR="$(prompt_val 'Remote SFTP torrents directory' "$REMOTE_DIR")"
  SSH_KEY_PATH="$(prompt_val 'SSH private key path' "$SSH_KEY_PATH")"
  KNOWN_HOSTS_PATH="$(prompt_val 'SSH known_hosts path' "$KNOWN_HOSTS_PATH")"
  PAUSE_GIB="$(prompt_val 'Disk guard pause threshold (GiB)' "$PAUSE_GIB")"
  RESUME_GIB="$(prompt_val 'Disk guard resume threshold (GiB)' "$RESUME_GIB")"
  RESERVE_GIB="$(prompt_val 'Staging safety reserve (GiB)' "$RESERVE_GIB")"
fi

# Expand leading ~ if user typed it
STAGING_DIR="${STAGING_DIR/#\~/$HOME}"
MOUNT_DIR="${MOUNT_DIR/#\~/$HOME}"
SSH_KEY_PATH="${SSH_KEY_PATH/#\~/$HOME}"
KNOWN_HOSTS_PATH="${KNOWN_HOSTS_PATH/#\~/$HOME}"

echo ""
echo "==> Creating directories..."
mkdir -p "$BIN_DIR" "$CONFIG_DIR" "$STATE_DIR" "$SYSTEMD_USER_DIR" "$STAGING_DIR" "$MOUNT_DIR"
chmod 700 "$CONFIG_DIR" "$STATE_DIR" "$STAGING_DIR"
if ! mountpoint -q "$MOUNT_DIR" 2>/dev/null; then
  chmod 500 "$MOUNT_DIR"
fi

echo "==> Installing scripts to $BIN_DIR..."
install -m 700 "$REPO_DIR/bin/qbt-orchestrator" "$BIN_DIR/qbt-orchestrator"
install -m 700 "$REPO_DIR/bin/mount-torrents" "$BIN_DIR/mount-torrents"

CONFIG_FILE="$CONFIG_DIR/config.json"
if [[ ! -f "$CONFIG_FILE" || "$FORCE" -eq 1 ]]; then
  echo "==> Writing $CONFIG_FILE (chmod 600)..."
  (
    umask 077
    python3 - "$CONFIG_FILE" \
      "$QBT_URL" "$STAGING_DIR" "$MOUNT_DIR" "$BIN_DIR/mount-torrents" \
      "$REMOTE_HOST" "$REMOTE_PORT" "$REMOTE_USER" "$REMOTE_DIR" \
      "$SSH_KEY_PATH" "$KNOWN_HOSTS_PATH" \
      "$PAUSE_GIB" "$RESUME_GIB" "$RESERVE_GIB" <<'PY'
import json
import sys

(
    out_path, qbt_url, staging_dir, mount_dir, mount_script,
    remote_host, remote_port, remote_user, remote_dir,
    ssh_key_path, known_hosts_path,
    pause_gib, resume_gib, reserve_gib,
) = sys.argv[1:]

cfg = {
    "qbt_url": qbt_url,
    "staging_dir": staging_dir,
    "mount_dir": mount_dir,
    "mount_script": mount_script,
    "laptop_host": remote_host,
    "laptop_port": int(remote_port),
    "laptop_user": remote_user,
    "laptop_remote_dir": remote_dir,
    "ssh_key_path": ssh_key_path,
    "known_hosts_path": known_hosts_path,
    "disk_pause_threshold_gib": float(pause_gib),
    "disk_resume_threshold_gib": float(resume_gib),
    "staging_safety_reserve_gib": float(reserve_gib),
    "knapsack_unit_mib": 16,
    "recheck_cooldown_sec": 600,
    "tags": {
        "intake": "auto",
        "single": "auto-single",
        "batch": "auto-batch",
        "too_big": "too-big",
        "seed": "seed-laptop",
    },
}

with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(cfg, fh, indent=2)
    fh.write("\n")
PY
  )
  chmod 600 "$CONFIG_FILE"
else
  echo "==> Keeping existing $CONFIG_FILE (use --force to overwrite)"
fi

CREDS_FILE="$CONFIG_DIR/credentials.json"
if [[ ! -f "$CREDS_FILE" || "$FORCE" -eq 1 ]]; then
  echo "==> Writing $CREDS_FILE template (chmod 600)..."
  (
    umask 077
    python3 - "$CREDS_FILE" "$QBT_USER" <<'PY'
import json
import sys

out_path, username = sys.argv[1:]
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({"username": username, "password": ""}, fh, indent=2)
    fh.write("\n")
PY
  )
  chmod 600 "$CREDS_FILE"
else
  echo "==> Keeping existing $CREDS_FILE (use --force to overwrite)"
fi

echo "==> Installing systemd --user units..."
install -m 644 "$REPO_DIR/systemd/qbt-orchestrator.service" "$SYSTEMD_USER_DIR/qbt-orchestrator.service"
install -m 644 "$REPO_DIR/systemd/qbt-orchestrator.timer" "$SYSTEMD_USER_DIR/qbt-orchestrator.timer"

if command -v systemctl >/dev/null 2>&1; then
  if systemctl --user daemon-reload 2>/dev/null; then
    echo "    systemd --user daemon reloaded."
    if [[ "$ENABLE_TIMER" -eq 1 ]]; then
      HAS_PW="$(python3 - "$CREDS_FILE" <<'PY'
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        data = json.load(fh)
    print("yes" if str(data.get("password", "")).strip() else "no")
except Exception:
    print("no")
PY
)"
      if [[ "$HAS_PW" == "yes" ]]; then
        systemctl --user enable --now qbt-orchestrator.timer
        echo "    qbt-orchestrator.timer enabled and started."
      else
        echo "WARNING: --enable-timer skipped because $CREDS_FILE has an empty password." >&2
        echo "         Set your qBittorrent WebUI password first, then run:" >&2
        echo "         systemctl --user enable --now qbt-orchestrator.timer" >&2
      fi
    fi
  else
    echo "NOTE: Could not reach systemd --user D-Bus session; run 'systemctl --user daemon-reload' in a user session."
  fi
fi

cat <<EOF

Installation complete!

Next steps:
  1. Set your qBittorrent WebUI password in:
       $CREDS_FILE  (keep permissions at 600)
  2. Configure qBittorrent (stop qbittorrent-nox before editing ~/.config/qBittorrent/qBittorrent.conf):
       See $REPO_DIR/config/qBittorrent.conf.snippet
  3. Ensure SSH key auth and host key verification work for SFTP:
       ssh-keyscan -p $REMOTE_PORT -t ed25519 $REMOTE_HOST >> $KNOWN_HOSTS_PATH
  4. Test with dry-run:
       $BIN_DIR/qbt-orchestrator --dry-run --verbose
  5. Enable the systemd user timer (and linger for headless servers):
       systemctl --user enable --now qbt-orchestrator.timer
       loginctl enable-linger "\$USER"
EOF
