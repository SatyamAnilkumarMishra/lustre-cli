#!/usr/bin/env bash
# Install lustre-cli on Ubuntu/RHEL Linux hosts.
set -euo pipefail

PREFIX="${PREFIX:-/usr/local}"
CONFIG_DIR="/etc/lustre-cli"
LOG_DIR="/var/log"
STATE_DIR="/var/lib/lustre-cli"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

echo "==> Installing OS packages (adjust for your distro)..."
if command -v apt-get &>/dev/null; then
  apt-get update -qq
  apt-get install -y python3 python3-pip python3-yaml \
    open-iscsi targetcli-fb fio util-linux curl
  apt-get install -y lustre-client-utils 2>/dev/null || \
    echo "Note: lustre-client-utils not in default apt repos (iSCSI & control plane still work; install Lustre packages separately if needed)."
elif command -v dnf &>/dev/null; then
  dnf install -y python3 python3-pip python3-pyyaml \
    iscsi-initiator-utils targetcli fio util-linux curl
  dnf install -y lustre-client 2>/dev/null || \
    echo "Note: lustre-client not in default dnf repos; install Lustre packages separately if needed."
else
  echo "Install manually: python3, PyYAML, targetcli, open-iscsi, lustre-utils, fio"
fi

REPO_URL="${LUSTRE_CLI_REPO:-https://github.com/YOUR_USERNAME/lustre-cli.git}"
BRANCH="${LUSTRE_CLI_BRANCH:-main}"
RAW_URL="${LUSTRE_CLI_RAW_URL:-https://raw.githubusercontent.com/YOUR_USERNAME/lustre-cli/${BRANCH}}"
SOURCE_PATH="${BASH_SOURCE[0]:-}"
SCRIPT_DIR=""
if [[ -n "${SOURCE_PATH}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${SOURCE_PATH}")/.." && pwd)"
fi

if [[ -n "${SCRIPT_DIR}" && -f "${SCRIPT_DIR}/pyproject.toml" ]]; then
  echo "==> Installing lustre-cli from local directory: ${SCRIPT_DIR}"
  pip3 install --upgrade "${SCRIPT_DIR}" --break-system-packages 2>/dev/null || pip3 install --upgrade "${SCRIPT_DIR}"
else
  echo "==> Installing lustre-cli from repository: ${REPO_URL} (${BRANCH})"
  if ! command -v git &>/dev/null; then
    if command -v apt-get &>/dev/null; then
      apt-get install -y git
    elif command -v dnf &>/dev/null; then
      dnf install -y git
    fi
  fi
  pip3 install --upgrade "git+${REPO_URL}@${BRANCH}" --break-system-packages 2>/dev/null || \
    pip3 install --upgrade "git+${REPO_URL}@${BRANCH}"
fi

mkdir -p "${CONFIG_DIR}" "${STATE_DIR}/benchmarks"
if [[ ! -f "${CONFIG_DIR}/config.yaml" ]]; then
  if [[ -n "${SCRIPT_DIR}" && -f "${SCRIPT_DIR}/config/config.yaml.example" ]]; then
    cp "${SCRIPT_DIR}/config/config.yaml.example" "${CONFIG_DIR}/config.yaml"
    echo "Created ${CONFIG_DIR}/config.yaml"
  elif command -v curl &>/dev/null; then
    curl -fsSL "${RAW_URL}/config/config.yaml.example" -o "${CONFIG_DIR}/config.yaml"
    echo "Downloaded ${CONFIG_DIR}/config.yaml"
  fi
fi

if [[ ! -f "${CONFIG_DIR}/secrets.yaml" ]]; then
  echo -e "iscsi:\n  chap_username: \"\"\n  chap_password: \"\"" > "${CONFIG_DIR}/secrets.yaml"
  chmod 600 "${CONFIG_DIR}/secrets.yaml"
  chown root:root "${CONFIG_DIR}/secrets.yaml" 2>/dev/null || true
  echo "Created secrets.yaml template with restricted permissions (chmod 600)."
fi

touch "${LOG_DIR}/lustre-cli.log"
chmod 640 "${LOG_DIR}/lustre-cli.log"
chown root:root "${LOG_DIR}/lustre-cli.log" 2>/dev/null || true

systemctl enable iscsid 2>/dev/null || true
systemctl enable target 2>/dev/null || true

echo "==> Installed. Verify with: lustre-cli --version && lustre-cli check-deps"
