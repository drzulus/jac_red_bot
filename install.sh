#!/usr/bin/env bash
#
# Automated installer for jac_red_bot on a clean Debian/Ubuntu server.
# Installs system dependencies, creates a virtualenv, prepares .env and
# registers a systemd service with autostart (it does NOT start the service).
#
# One-liner (piped mode is supported):
#     curl -fsSL https://raw.githubusercontent.com/drzulus/jac_red_bot/main/install.sh | bash
#
# From an existing clone:
#     git clone https://github.com/drzulus/jac_red_bot.git && cd jac_red_bot && ./install.sh
#
set -euo pipefail

REPO_URL="https://github.com/drzulus/jac_red_bot.git"
REPO_RAW_URL="${JRB_RAW_URL:-https://raw.githubusercontent.com/drzulus/jac_red_bot/main/install.sh}"
REPO_NAME="jac_red_bot"
SERVICE_NAME="jac_red_bot"
INSTALL_DIR="/opt/${REPO_NAME}"
VENV_DIR=".venv"
PYTHON="python3"
SYSTEMD_DIR="${JRB_SYSTEMD_DIR:-/etc/systemd/system}"
DEFAULT_WATCH_FOLDER="/downloads/watch"

# --- Helpers --------------------------------------------------------------
info() { echo "[INFO] $*"; }
warn() { echo "[WARN] $*" >&2; }
error() { echo "[ERROR] $*" >&2; exit 1; }

# --- Piped mode -----------------------------------------------------------
# `curl ... | bash` has no script file on disk ($0 is "bash"), so materialise
# the real script and run that instead. Without this, the sudo re-exec and the
# "is this a local clone?" check below both break.
SELF="${BASH_SOURCE[0]:-}"
case "${SELF}" in
  ""|bash|sh|-bash)
    command -v curl >/dev/null 2>&1 || error "curl is required for the one-liner install."
    TMP_SCRIPT="$(mktemp "${TMPDIR:-/tmp}/${REPO_NAME}-install.XXXXXX.sh")"
    info "Downloading installer from ${REPO_RAW_URL} ..."
    curl -fsSL "${REPO_RAW_URL}" -o "${TMP_SCRIPT}" || error "Failed to download ${REPO_RAW_URL}."
    set +e
    bash "${TMP_SCRIPT}" "$@"
    STATUS=$?
    set -e
    rm -f "${TMP_SCRIPT}"
    exit "${STATUS}"
    ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${SELF}")" && pwd)"

# --- Privileges -----------------------------------------------------------
# apt and /etc/systemd/system need root; re-exec through sudo when possible.
if [[ $EUID -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    info "Requesting root privileges via sudo ..."
    exec sudo -E bash "${SELF}" "$@"
  fi
  error "Run as root or install sudo: this script needs root for apt and systemd."
fi

# --- System dependencies --------------------------------------------------
info "Updating package index ..."
apt-get update -qq || warn "apt-get update reported an error; continuing."

info "Installing git, python3, venv and pip ..."
apt-get install -y --no-install-recommends \
  ca-certificates git "${PYTHON}" python3-venv python3-pip \
  || error "Failed to install core packages."

# Installed separately: on some images python3-libtorrent is unavailable, and a
# missing package name would otherwise abort the whole apt call above.
info "Installing python3-libtorrent (fallback metadata retrieval) ..."
if apt-get install -y --no-install-recommends python3-libtorrent; then
  info "python3-libtorrent installed."
else
  warn "python3-libtorrent unavailable here: the bot will only use HTTP torrent caches."
fi

# --- Project directory ----------------------------------------------------
if [[ -f "${SCRIPT_DIR}/bot.py" ]]; then
  info "Using existing clone at ${SCRIPT_DIR}"
  PROJECT_DIR="${SCRIPT_DIR}"
else
  info "Cloning ${REPO_URL} into ${INSTALL_DIR} ..."
  rm -rf "${INSTALL_DIR}"
  git clone "${REPO_URL}" "${INSTALL_DIR}" || error "git clone failed."
  PROJECT_DIR="${INSTALL_DIR}"
fi
cd "${PROJECT_DIR}"

# Run the bot as the invoking user (not root) when we came through sudo.
SERVICE_USER="${SUDO_USER:-}"
if [[ -z "${SERVICE_USER}" || "${SERVICE_USER}" == "root" ]]; then
  SERVICE_USER="root"
  warn "Running as root without SUDO_USER: the service will run as root."
fi

# --- Virtualenv -----------------------------------------------------------
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  info "Creating virtualenv in ${PROJECT_DIR}/${VENV_DIR} ..."
  "${PYTHON}" -m venv "${VENV_DIR}" || error "venv creation failed (is python3-venv installed?)"
else
  info "Reusing existing virtualenv ${PROJECT_DIR}/${VENV_DIR}"
fi

info "Installing Python requirements ..."
"${VENV_DIR}/bin/pip" install --quiet --upgrade pip || warn "pip upgrade failed; continuing."
"${VENV_DIR}/bin/pip" install -r requirements.txt || error "Failed to install requirements.txt"

# --- .env -----------------------------------------------------------------
if [[ ! -f .env ]]; then
  cp .env.example .env
  chmod 600 .env
  info "Created ${PROJECT_DIR}/.env from .env.example (edit it before starting)."
else
  warn ".env already exists; left untouched."
fi

# --- Watch folder (bot writes .torrent files and .libtorrent/fetch.py here) -
WATCH_FOLDER="$(sed -n 's/^WATCH_FOLDER=//p' .env | tail -1 | tr -d '"' | tr -d "'")"
WATCH_FOLDER="${WATCH_FOLDER:-${DEFAULT_WATCH_FOLDER}}"
case "${WATCH_FOLDER}" in
  /*) ;;
  *) warn "WATCH_FOLDER='${WATCH_FOLDER}' is not absolute; using ${DEFAULT_WATCH_FOLDER} for the service."; WATCH_FOLDER="${DEFAULT_WATCH_FOLDER}" ;;
esac
mkdir -p "${WATCH_FOLDER}"
if [[ "${SERVICE_USER}" != "root" ]]; then
  chown "${SERVICE_USER}" "${WATCH_FOLDER}" 2>/dev/null || warn "Could not chown ${WATCH_FOLDER}."
fi
info "Watch folder: ${WATCH_FOLDER}"

# --- systemd service ------------------------------------------------------
# ProtectHome hides /home and /root; disable it when the project lives there.
PROTECT_HOME=true
case "${PROJECT_DIR}" in
  /home/*|/root/*) PROTECT_HOME=false ;;
esac

info "Writing ${SYSTEMD_DIR}/${SERVICE_NAME}.service ..."
mkdir -p "${SYSTEMD_DIR}"
cat > "${SYSTEMD_DIR}/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=JacRed Telegram bot (qBittorrent watch-folder delivery)
Documentation=https://github.com/drzulus/jac_red_bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
WorkingDirectory=${PROJECT_DIR}
Environment=PYTHONUNBUFFERED=1
Environment=PATH=${PROJECT_DIR}/${VENV_DIR}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=${PROJECT_DIR}/${VENV_DIR}/bin/python ${PROJECT_DIR}/bot.py --env-file ${PROJECT_DIR}/.env
Restart=on-failure
RestartSec=5s
StandardOutput=journal
StandardError=journal

# Hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=${PROTECT_HOME}
# The bot writes .torrent files (and .libtorrent/fetch.py) into WATCH_FOLDER.
ReadWritePaths=${PROJECT_DIR} ${WATCH_FOLDER}

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}" >/dev/null 2>&1 || warn "systemctl enable failed; enable it manually."
info "Service enabled for autostart (not started)."

# --- Summary --------------------------------------------------------------
cat <<EOF

================================================================================
  Installation complete
================================================================================

  Project dir:   ${PROJECT_DIR}
  Virtualenv:    ${PROJECT_DIR}/${VENV_DIR}
  Config:        ${PROJECT_DIR}/.env
  Watch folder:  ${WATCH_FOLDER}
  Service:       ${SERVICE_NAME}.service (enabled, NOT started)

NEXT STEPS

1. Fill in the configuration:
     nano ${PROJECT_DIR}/.env

   Required fields:
     BOT_TOKEN=        token from @BotFather
     ALLOWED_USERS=    your Telegram id (comma-separated for several)
     SYNO_URL=         NAS address, e.g. http://192.168.1.10:5000
     SYNO_USER=        Synology username
     SYNO_PASS=        Synology password
     SYNO_DESTINATION= folder qBittorrent monitors for .torrent files (e.g. /video/watch)

   Optional: JACRED_* endpoints, WATCH_FOLDER, TORRENT_CACHE_URLS,
   LIBTORRENT_PYTHON, EXTRA_TRACKERS, TOP_LIMIT, REQUEST_TIMEOUT,
   MAX_RETRIES, LOG_LEVEL, and the qBittorrent magnet fallback
   (QBIT_URL, QBIT_USER, QBIT_PASS, QBIT_CATEGORY, QBIT_SAVEPATH)
   (see comments in .env.example).

2. Start the service:
     sudo systemctl start ${SERVICE_NAME}

3. Watch the logs:
     sudo journalctl -u ${SERVICE_NAME} -f

4. Management:
     sudo systemctl status ${SERVICE_NAME}
     sudo systemctl restart ${SERVICE_NAME}
     sudo systemctl stop ${SERVICE_NAME}
     sudo systemctl disable ${SERVICE_NAME}   # remove autostart

Note: if you change WATCH_FOLDER in .env later, add the new path to
ReadWritePaths in ${SYSTEMD_DIR}/${SERVICE_NAME}.service and restart.

================================================================================

EOF
