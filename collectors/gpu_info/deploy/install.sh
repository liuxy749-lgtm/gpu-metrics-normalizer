#!/usr/bin/env bash
set -euo pipefail
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$(cd "${DEPLOY_DIR}/.." && pwd)"
source "${DEPLOY_DIR}/common.sh"
INSTALL_DIR="${GPU_INFO_INSTALL_DIR:-/opt/gpu-info}"
GPU_PORT="${GPU_INFO_PORT:-${1:-21001}}"
HOST_PORT="${HOST_INFO_PORT:-21002}"
GPU_INTERVAL="${GPU_INFO_INTERVAL:-30}"
HOST_INTERVAL="${HOST_INFO_INTERVAL:-15}"
PYTHON_BIN="${GPU_INFO_PYTHON:-$(command -v python3 || true)}"

require_root
require_command systemctl
[[ -n "${PYTHON_BIN}" && -x "${PYTHON_BIN}" ]] || die "python3 is required"
validate_port "${GPU_PORT}"
validate_port "${HOST_PORT}"
[[ "${GPU_PORT}" != "${HOST_PORT}" ]] || die "GPU and host exporters cannot share port ${GPU_PORT}"

required=(gpu_info_exporter.py host_info_exporter.py main_server_monitor.py gpu_model_mapping.py gpu_process.py deploy/install-host.sh deploy/setup-vendor-ld.sh)
for file in "${required[@]}"; do
  [[ -f "${SOURCE_DIR}/${file}" ]] || die "missing required file: ${SOURCE_DIR}/${file}"
done

systemctl stop gpu-info-exporter.service host-info-exporter.service 2>/dev/null || true
port_is_listening "${GPU_PORT}" && die "TCP port ${GPU_PORT} is occupied by another process"
port_is_listening "${HOST_PORT}" && die "TCP port ${HOST_PORT} is occupied by another process"

install -d -m 0755 "${INSTALL_DIR}"
for file in gpu_info_exporter.py host_info_exporter.py main_server_monitor.py gpu_model_mapping.py gpu_process.py; do
  install -m 0755 "${SOURCE_DIR}/${file}" "${INSTALL_DIR}/${file}"
done
for vendor in amd haiguang huawei kunlunxin moer muxi nvidia pingtouge qingwei suiyuan tianshu xiwang cambricon; do
  [[ -d "${SOURCE_DIR}/${vendor}" ]] || continue
  install -d -m 0755 "${INSTALL_DIR}/${vendor}"
  find "${SOURCE_DIR}/${vendor}" -maxdepth 1 -type f -name '*.py' -exec install -m 0644 {} "${INSTALL_DIR}/${vendor}/" \;
done
if [[ -f "${SOURCE_DIR}/env.conf" && ! -f "${INSTALL_DIR}/env.conf" ]]; then
  install -m 0640 "${SOURCE_DIR}/env.conf" "${INSTALL_DIR}/env.conf"
fi

cat > /etc/systemd/system/gpu-info-exporter.service <<EOF
[Unit]
Description=Normalized GPU Information Prometheus Exporter
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=root
WorkingDirectory=${INSTALL_DIR}
Environment=PYTHONUNBUFFERED=1
Environment=GPU_INFO_PORT=${GPU_PORT}
Environment=GPU_INFO_INTERVAL=${GPU_INTERVAL}
ExecStart=${PYTHON_BIN} ${INSTALL_DIR}/gpu_info_exporter.py
Restart=always
RestartSec=5s
TimeoutStopSec=20s
KillSignal=SIGTERM
[Install]
WantedBy=multi-user.target
EOF

HOST_INFO_PORT="${HOST_PORT}" HOST_INFO_INTERVAL="${HOST_INTERVAL}" \
GPU_INFO_INSTALL_DIR="${INSTALL_DIR}" GPU_INFO_PYTHON="${PYTHON_BIN}" \
SKIP_DAEMON_RELOAD=1 bash "${DEPLOY_DIR}/install-host.sh"
# 厂商 SMI 动态库探测（2026-10-27 某次天数驱动升级事故：corex 4.4.0 起 libixml.so 不在
# ld.so.conf 里，ixsmi 直接执行失败 → gpu_exporter_up=0 连续 18 天被当成 0% 闲置）。
# 放在 daemon-reload 之前，drop-in 可随本次 reload 一起生效；失败不阻断安装。
bash "${DEPLOY_DIR}/setup-vendor-ld.sh" || true
systemctl daemon-reload
systemctl enable gpu-info-exporter.service host-info-exporter.service
systemctl restart gpu-info-exporter.service host-info-exporter.service
wait_for_health "${GPU_PORT}" || { show_failure gpu-info-exporter; die "GPU exporter health check failed"; }
wait_for_health "${HOST_PORT}" || { show_failure host-info-exporter; die "host exporter health check failed"; }
echo "Installation completed"
echo "GPU metrics : http://127.0.0.1:${GPU_PORT}/metrics"
echo "Host metrics: http://127.0.0.1:${HOST_PORT}/metrics"
