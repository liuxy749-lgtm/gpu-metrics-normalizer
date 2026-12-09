#!/usr/bin/env bash
set -euo pipefail
die() { echo "ERROR: $*" >&2; exit 1; }
require_root() { [[ "${EUID}" -eq 0 ]] || die "run installer as root"; }
require_command() { command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"; }
validate_port() {
  local value="$1"
  [[ "${value}" =~ ^[0-9]+$ ]] || die "invalid port: ${value}"
  (( value >= 1 && value <= 65535 )) || die "invalid port: ${value}"
}
port_is_listening() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -ltnH 2>/dev/null | awk '{print $4}' | grep -Eq "(^|:)$port$"
  elif command -v netstat >/dev/null 2>&1; then
    netstat -lnt 2>/dev/null | awk '{print $4}' | grep -Eq "(^|:)$port$"
  else
    return 1
  fi
}
wait_for_health() {
  local port="$1" attempts="${2:-15}" i
  for ((i=1; i<=attempts; i++)); do
    if command -v curl >/dev/null 2>&1; then
      curl -fsS --max-time 2 "http://127.0.0.1:${port}/healthz" >/dev/null && return 0
    elif command -v wget >/dev/null 2>&1; then
      wget -q -T 2 -O /dev/null "http://127.0.0.1:${port}/healthz" && return 0
    else
      return 0
    fi
    sleep 1
  done
  return 1
}
show_failure() {
  local service="$1"
  systemctl status "${service}.service" --no-pager -l || true
  journalctl -u "${service}.service" -n 80 --no-pager || true
}
