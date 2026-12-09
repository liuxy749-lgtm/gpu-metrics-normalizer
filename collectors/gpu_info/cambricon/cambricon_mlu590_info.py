#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GPU 信息提取脚本 - cambricon (寒武纪 MLU590)
数据来源: cnmon info (列表模式, 每卡一段 "Card N")
提取: 利用率(MLU Activity)/显存(Physical Memory Usage Total/Used)/功耗/温度/型号/SN/UUID
依赖: 仅标准库
用法: python3 cambricon_mlu590_info.py [--json]
2026-09-09 大兴 kt 批实测: cnmon v6.5.48, MLU590-M9DE 8 卡 80GiB(81920MiB)
"""
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gpu_model_mapping import normalize_gpu_type, add_standard_metric_names
from gpu_process import attach_process_counts


def run_cmd(cmd, timeout=40):
    try:
        p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
        return p.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def base(util, mem_used_mib, mem_total_mib, power_w, temp_c, gpu_type, sn="", uuid=""):
    gpu_type = normalize_gpu_type(gpu_type)
    mem_total_b = int(mem_total_mib * 1048576)
    mem_used_b = int(mem_used_mib * 1048576)
    record = {
        "gpu_type": gpu_type, "gpu_sn": sn, "gpu_uuid": uuid,
        "memory_total_bytes": mem_total_b,
        "memory_free_bytes": mem_total_b - mem_used_b,
        "memory_used_bytes": mem_used_b,
        "memory_usage_ratio": round(mem_used_mib / mem_total_mib, 4) if mem_total_mib else 0.0,
        "gpu_utilization_percent": util,
        "memory_utilization_percent": round(mem_used_mib / mem_total_mib * 100, 2) if mem_total_mib else 0.0,
        "power_watts": power_w, "temperature_c": temp_c,
    }
    return add_standard_metric_names(record)


def collect():
    text = run_cmd("cnmon info")
    if not text:
        return []
    # 按 "Card N" 切段
    cards = re.split(r"\n\s*Card\s+(\d+)\s*\n", text)
    gpus = []
    # cards = ['', '0', '<body0>', '1', '<body1>', ...]
    for i in range(1, len(cards) - 1, 2):
        idx = int(cards[i])
        body = cards[i + 1]
        def field(name, default=""):
            m = re.search(r"^\s*" + re.escape(name) + r"\s*:\s*(.+?)\s*$", body, re.M)
            return m.group(1).strip() if m else default
        util = 0.0
        m = re.search(r"^\s*MLU Activity\s*:\s*([\d.]+)\s*%", body, re.M)
        if m:
            util = float(m.group(1))
        mem_total = 0.0
        m = re.search(r"^\s*Total\s*:\s*([\d.]+)\s*MiB", body, re.M)
        if m:
            mem_total = float(m.group(1))
        mem_used = 0.0
        m = re.search(r"^\s*Used\s*:\s*([\d.]+)\s*MiB", body, re.M)
        if m:
            mem_used = float(m.group(1))
        power = 0.0
        m = re.search(r"^\s*Usage\s*:\s*([\d.]+)\s*W", body, re.M)
        if m:
            power = float(m.group(1))
        temp = 0.0
        m = re.search(r"^\s*Board\s*:\s*([\d.]+)\s*C", body, re.M)
        if m:
            temp = float(m.group(1))
        g = base(util, mem_used, mem_total, power, temp,
                 field("Product Name", "MLU590"),
                 sn=field("SN"), uuid=field("UUID"))
        g["index"] = str(idx)
        gpus.append(g)
    attach_process_counts("cambricon", gpus)
    return gpus


def out(gpus):
    if "--json" in sys.argv:
        print(json.dumps(gpus, ensure_ascii=False, indent=2))
    else:
        print("GPU 数量: %d\n" % len(gpus))
        for g in gpus:
            print("--- GPU %s ---" % g["index"])
            print("  型号        : %s" % g["gpu_type"])
            print("  SN/UUID     : %s" % (g["gpu_sn"] or g["gpu_uuid"] or "N/A"))
            print("  GPU 利用率  : %.1f %%" % g["gpu_utilization_percent"])
            print("  显存利用率  : %.1f %%" % g["memory_utilization_percent"])
            print("  显存总量    : %.2f GiB" % (g["memory_total_bytes"] / 1073741824))
            print("  显存余量    : %.2f GiB" % (g["memory_free_bytes"] / 1073741824))
            print("  显存已用    : %.2f GiB" % (g["memory_used_bytes"] / 1073741824))
            print("  功耗        : %.1f W" % g["power_watts"])
            print("  温度        : %.1f C" % g["temperature_c"])
        if gpus:
            n = len(gpus)
            print("\n===== 汇总 =====")
            print("平均GPU利用率: %.1f%%  平均显存利用率: %.1f%%"
                  % (sum(g["gpu_utilization_percent"] for g in gpus) / n,
                     sum(g["memory_usage_ratio"] for g in gpus) / n * 100))
            print("显存总量/余量: %.2f GiB / %.2f GiB  整机功耗: %.1f W"
                  % (sum(g["memory_total_bytes"] for g in gpus) / 1073741824,
                     sum(g["memory_free_bytes"] for g in gpus) / 1073741824,
                     sum(g["power_watts"] for g in gpus)))


if __name__ == "__main__":
    gpus = collect()
    out(gpus)
