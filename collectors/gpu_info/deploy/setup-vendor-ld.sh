#!/usr/bin/env bash
# 自动探测厂商 SMI 的动态库依赖，必要时给 gpu-info-exporter 注入 LD_LIBRARY_PATH
# ---------------------------------------------------------------
# 背景（2026-10-27 某次天数驱动升级事故）：
#   corex 从 4.4.0 起把 ixsmi 装在 /usr/local/corex-<ver>/bin/，libixml.so 在
#   /usr/local/corex-<ver>/lib64/，且**没有写进 /etc/ld.so.conf**。于是 ixsmi
#   直接执行报 "libixml.so: cannot open shared object file"，exporter 只能报
#   gpu_exporter_up=0 / gpu_count=0 —— 机器和卡都没问题，是动态库搜索路径缺失。
#   后果：9 台机器连续 18 天在报表里显示 GPU 0%，被误判成闲置。
#
# 本脚本做的事（对任何厂商通用，不硬编码版本号）：
#   1) 找到厂商 SMI 二进制；
#   2) `ldd` 检查是否有 not found；
#   3) 若有，尝试把 SMI 同级的 lib/lib64 目录加入 LD_LIBRARY_PATH，看 SMI 能否正常执行；
#   4) 能执行则写 systemd drop-in（不改原 unit），交由 install.sh 的 daemon-reload 生效。
set -uo pipefail

DROPIN_DIR=/etc/systemd/system/gpu-info-exporter.service.d
DROPIN="$DROPIN_DIR/10-vendor-ld.conf"

log() { echo "[vendor-ld] $*"; }

# 收集候选 SMI（按 detect_gpu_vendor 的顺序，命中一个就够）
find_smi() {
  local c
  for c in "$@"; do
    command -v "$c" 2>/dev/null && return 0
  done
  return 1
}

SMI=""
SMI=$(find_smi npu-smi cnmon mthreads-gmi mx-smi ppu-smi xpu-smi tsm_smi pt_smi efsmi nvidia-smi) || true
if [[ -z "$SMI" ]]; then
  # 天数：ixsmi 常在 corex 版本目录下，深度不定，放宽到 5
  SMI=$(find /usr/local /opt -maxdepth 5 -name ixsmi -type f 2>/dev/null | head -1)
fi
if [[ -z "$SMI" ]]; then
  log "未找到厂商 SMI，跳过（海光走 sysfs，无需 SMI）"
  exit 0
fi
log "SMI = $SMI"

# 已经能跑就不用动
if "$SMI" >/dev/null 2>&1; then
  log "SMI 可直接执行，无需注入"
  exit 0
fi

MISSING=$(ldd "$SMI" 2>/dev/null | grep -c "not found")
log "ldd 缺失库数量 = ${MISSING:-0}"
[[ "${MISSING:-0}" -eq 0 ]] && { log "SMI 运行失败但无缺失库，跳过"; exit 0; }

# 候选 lib 目录：SMI 上级目录的 lib64 / lib，以及 corex / dtk 版本目录
BASE_DIR="$(dirname "$(dirname "$SMI")")"
CANDIDATES=(
  "$BASE_DIR/lib64"
  "$BASE_DIR/lib"
  "$(dirname "$SMI")/../lib64"
)
# corex / dtk 多版本共存时，同目录下所有 corex-*/lib64
for d in "$BASE_DIR"/../corex-*/lib64 "$BASE_DIR"/lib64; do
  [[ -d "$d" ]] && CANDIDATES+=("$(cd "$d" && pwd)")
done

FOUND_LIB=""
for cand in "${CANDIDATES[@]}"; do
  [[ -d "$cand" ]] || continue
  if LD_LIBRARY_PATH="$cand" "$SMI" >/dev/null 2>&1; then
    FOUND_LIB="$cand"
    break
  fi
done

if [[ -z "$FOUND_LIB" ]]; then
  log "候选 lib 目录都试过仍无法执行：${CANDIDATES[*]}"
  log "需要人工确认 SMI 依赖，跳过注入（exporter 会报 gpu_exporter_up=0）"
  exit 0
fi

log "可用 lib 目录 = $FOUND_LIB"
install -d -m 0755 "$DROPIN_DIR"
cat > "$DROPIN" <<EOF
# 由 deploy/setup-vendor-ld.sh 自动生成（2026-10-27）
# $SMI 依赖 $FOUND_LIB 下的动态库，但该目录未进 ld.so.conf
[Service]
Environment=LD_LIBRARY_PATH=$FOUND_LIB
EOF
log "已写入 drop-in: $DROPIN"
cat "$DROPIN"
