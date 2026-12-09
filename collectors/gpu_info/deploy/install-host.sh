#!/usr/bin/env bash
set -euo pipefail
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$(cd "${DEPLOY_DIR}/.." && pwd)"
source "${DEPLOY_DIR}/common.sh"
INSTALL_DIR="${GPU_INFO_INSTALL_DIR:-/opt/gpu-info}"
PORT="${HOST_INFO_PORT:-${1:-21002}}"
INTERVAL="${HOST_INFO_INTERVAL:-15}"
PYTHON_BIN="${GPU_INFO_PYTHON:-$(command -v python3 || true)}"
require_root
require_command systemctl
[[ -n "${PYTHON_BIN}" && -x "${PYTHON_BIN}" ]] || die "python3 is required"
validate_port "${PORT}"
[[ -f "${SOURCE_DIR}/host_info_exporter.py" ]] || die "missing host_info_exporter.py"
install -d -m 0755 "${INSTALL_DIR}"
install -m 0755 "${SOURCE_DIR}/host_info_exporter.py" "${INSTALL_DIR}/host_info_exporter.py"
cat > /etc/systemd/system/host-info-exporter.service <<EOF
[Unit]
Description=Dependency-free Host Information Prometheus Exporter
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=root
WorkingDirectory=${INSTALL_DIR}
Environment=PYTHONUNBUFFERED=1
Environment=HOST_INFO_PORT=${PORT}
Environment=HOST_INFO_INTERVAL=${INTERVAL}
ExecStart=${PYTHON_BIN} ${INSTALL_DIR}/host_info_exporter.py
Restart=always
RestartSec=5s
TimeoutStopSec=20s
KillSignal=SIGTERM
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
[Install]
WantedBy=multi-user.target
EOF
if [[ "${SKIP_DAEMON_RELOAD:-0}" != "1" ]]; then
  systemctl daemon-reload
  systemctl enable host-info-exporter.service
  systemctl restart host-info-exporter.service
  wait_for_health "${PORT}" || { show_failure host-info-exporter; die "host exporter health check failed"; }
  echo "Host metrics: http://127.0.0.1:${PORT}/metrics"
fi
