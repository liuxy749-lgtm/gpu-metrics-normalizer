#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AMD Radeon PRO（W7900D 等）信息提取脚本（纯 sysfs 实现）
=========================================================
不依赖 rocm-smi / amd-smi / 任何第三方库，直接读 amdgpu 驱动的 sysfs 接口：
  /sys/class/drm/cardN/device/            (gpu_busy_percent, mem_info_vram_*, unique_id)
  /sys/class/drm/cardN/device/hwmon/hwmonX/ (temp1_input, power1_average)

与 haiguang/hygon_bw1000_info.py 同一套接口（海光 DCU 走 ROCm/amdgpu 兼容栈），
差别只在 PCI vendor 过滤（AMD=0x1002 vs 海光=0x1d94）与型号映射。

⚠️ 0x1002 也会出现在带 AMD 集显（Raphael/iGPU）的 NVIDIA 机器上。
   所以必须用「有独立显存 mem_info_vram_total ≥ 8GiB」过滤，否则会把板载集显
   误判成 GPU 卡，整机 GPU 数虚高。

用法:
  python3 amd_radeon_info.py           # 可读文本输出
  python3 amd_radeon_info.py --json    # JSON 输出（exporter 用这个）
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gpu_model_mapping import normalize_gpu_type, add_standard_metric_names
from gpu_process import attach_process_counts

DRM = "/sys/class/drm"
AMD_VENDOR = "0x1002"
# 集显/亮机卡的显存门槛：低于 8GiB 的 0x1002 设备一律不认（W7900D 是 48GB）
MIN_VRAM_BYTES = 8 * 1024 ** 3

# AMD PCI device id -> 型号（按需扩展；找不到就给 vendor:device 原文）
PCI_MODEL = {
    ("0x1002", "0x744b"): "AMD-W7900D-48GB",   # Navi31 Radeon PRO W7900 / W7900D
    ("0x1002", "0x744c"): "AMD-W7900-48GB",
    ("0x1002", "0x73a3"): "AMD-W6800-32GB",
    ("0x1002", "0x73bf"): "AMD-6900XT-16GB",
}


def _read(path):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except Exception:
        return ""


def _read_float(path):
    try:
        return float(_read(path))
    except (ValueError, TypeError):
        return 0.0


def collect():
    cards = sorted(
        (d for d in os.listdir(DRM) if d.startswith("card") and d[4:].isdigit()),
        key=lambda x: int(x[4:]),
    )
    gpus = []
    for card in cards:
        dev = os.path.join(DRM, card, "device")
        if not os.path.isdir(dev):
            continue
        vendor = _read(os.path.join(dev, "vendor"))
        if vendor != AMD_VENDOR:
            continue

        mem_total = _read_float(os.path.join(dev, "mem_info_vram_total"))
        # 过滤板载集显 / 亮机卡：没有独立显存或显存过小
        if mem_total < MIN_VRAM_BYTES:
            continue

        mem_used = _read_float(os.path.join(dev, "mem_info_vram_used"))
        mem_free = max(0.0, mem_total - mem_used)
        mem_ratio = (mem_used / mem_total) if mem_total > 0 else 0.0

        hwmon = ""
        hwd = os.path.join(dev, "hwmon")
        if os.path.isdir(hwd):
            hmons = sorted(d for d in os.listdir(hwd) if d.startswith("hwmon"))
            if hmons:
                hwmon = os.path.join(hwd, hmons[0])

        temp_path = os.path.join(hwmon, "temp1_input") if hwmon else ""
        # amdgpu: power1_average 单位 µW；部分卡只有 power1_input
        power_path = os.path.join(hwmon, "power1_average") if hwmon else ""
        if power_path and not os.path.exists(power_path):
            power_path = os.path.join(hwmon, "power1_input") if hwmon else ""
        temp_raw = _read(temp_path) if temp_path else ""
        power_raw = _read(power_path) if power_path else ""
        temp_c = float(temp_raw) / 1000.0 if temp_raw else 0.0
        power_w = float(power_raw) / 1e6 if power_raw else 0.0

        uevent = _read(os.path.join(dev, "uevent"))
        pci = ""
        for line in uevent.splitlines():
            if line.startswith("PCI_SLOT_NAME="):
                pci = line.split("=", 1)[1]
                break

        device_id = _read(os.path.join(dev, "device"))
        raw_model = PCI_MODEL.get((vendor, device_id), "%s:%s" % (vendor, device_id))
        record = {
            "index": str(len(gpus)),
            "card": card,
            "gpu_type": normalize_gpu_type(raw_model),
            "gpu_sn": _read(os.path.join(dev, "unique_id")),
            "gpu_uuid": _read(os.path.join(dev, "unique_id")),
            "memory_total_bytes": int(mem_total),
            "memory_free_bytes": int(mem_free),
            "memory_used_bytes": int(mem_used),
            "memory_usage_ratio": round(mem_ratio, 4),
            "gpu_utilization_percent": _read_float(os.path.join(dev, "gpu_busy_percent")),
            "memory_utilization_percent": round(mem_ratio * 100, 2),
            "power_watts": power_w,
            "temperature_c": temp_c,
            "gpu_power_metrics_available": bool(power_raw),
            "gpu_temperature_metrics_available": bool(temp_raw),
            "pci_bus_id": pci,
        }
        gpus.append(add_standard_metric_names(record))
    attach_process_counts("amd", gpus)
    return gpus


def print_text(gpus):
    print("AMD GPU 数量: %d\n" % len(gpus))
    for g in gpus:
        print("--- GPU %s (%s) ---" % (g["index"], g["card"]))
        print("  型号        : %s" % g["gpu_type"])
        print("  SN          : %s" % g["gpu_sn"])
        print("  PCI Bus     : %s" % g["pci_bus_id"])
        print("  GPU 利用率  : %.1f %%" % g["gpu_utilization_percent"])
        print("  显存利用率  : %.1f %%" % g["memory_utilization_percent"])
        print("  显存总量    : %.2f GiB" % (g["memory_total_bytes"] / 1024 ** 3))
        print("  显存已用    : %.2f GiB" % (g["memory_used_bytes"] / 1024 ** 3))
        print("  功耗        : %.1f W" % g["power_watts"])
        print("  温度        : %.1f °C" % g["temperature_c"])


def main():
    gpus = collect()
    if "--json" in sys.argv:
        print(json.dumps(gpus, ensure_ascii=False, indent=2))
    else:
        print_text(gpus)


if __name__ == "__main__":
    main()
