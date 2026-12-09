#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")"
OUT_DIR="${ROOT_DIR}/dist"
OUT_FILE="${OUT_DIR}/gpu_info-${VERSION}.tar.gz"
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT
mkdir -p "${OUT_DIR}"
cp -R "${ROOT_DIR}" "${STAGE_DIR}/gpu_info"
rm -rf "${STAGE_DIR}/gpu_info/dist"
find "${STAGE_DIR}/gpu_info" -type d -name __pycache__ -prune -exec rm -rf {} +
find "${STAGE_DIR}/gpu_info" -type f \( -name '*.pyc' -o -name '*.before-*' -o -name '._*' -o -name '.DS_Store' \) -delete
COPYFILE_DISABLE=1 tar -C "${STAGE_DIR}" -czf "${OUT_FILE}" gpu_info
(cd "${OUT_DIR}" && sha256sum "$(basename "${OUT_FILE}")" > "$(basename "${OUT_FILE}").sha256")
echo "Created ${OUT_FILE}"
