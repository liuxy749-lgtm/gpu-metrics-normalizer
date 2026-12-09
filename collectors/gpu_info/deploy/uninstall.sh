#!/usr/bin/env bash
set -euo pipefail
[[ "${EUID}" -eq 0 ]] || { echo "ERROR: run as root" >&2; exit 1; }
for service in gpu-info-exporter host-info-exporter; do
  systemctl disable --now "${service}.service" 2>/dev/null || true
  rm -f "/etc/systemd/system/${service}.service"
done
systemctl daemon-reload
echo "Services removed. Program files under ${GPU_INFO_INSTALL_DIR:-/opt/gpu-info} were retained."
