#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GPU 信息提取脚本 - ascend
数据来源: 厂商 SMI 工具
提取: GPU利用率/显存利用率/显存总量/显存余量/显存已用/功耗/温度/型号/SN(UUID)
依赖: 仅标准库
用法: python3 gpu_info_ascend.py [--json]
"""
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gpu_model_mapping import normalize_gpu_type, add_standard_metric_names
from gpu_process import attach_process_counts


def run_cmd(cmd, timeout=25):
    try:
        p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def segs(line):
    return [s.strip() for s in line.split("|") if s.strip()]


def base(util, mem_used, mem_total, power_w, temp_c, gpu_type, sn="", uuid=""):
    gpu_type = normalize_gpu_type(gpu_type)
    mem_total_b = int(mem_total * 1048576)
    mem_used_b = int(mem_used * 1048576)
    record = {
        "gpu_type": gpu_type, "gpu_sn": sn, "gpu_uuid": uuid,
        "memory_total_bytes": mem_total_b, "memory_free_bytes": mem_total_b - mem_used_b,
        "memory_used_bytes": mem_used_b,
        "memory_usage_ratio": round(mem_used / mem_total, 4) if mem_total else 0.0,
        "gpu_utilization_percent": util,
        "memory_utilization_percent": round(mem_used / mem_total * 100, 2) if mem_total else 0.0,
        "power_watts": power_w, "temperature_c": temp_c,
    }
    return add_standard_metric_names(record)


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

HEALTH_WORDS = ("OK", "Warning", "Alarm", "Critical", "NA", "Bad")


def nums(s):
    return re.findall(r"-?\d+(?:\.\d+)?", s)


def collect_new_layout(lines):
    """新版 npu-smi（如 Ascend950DT / 25.1.rc2）：
    Health 独立成列，显存同时给 Memory-Usage 与 HBM-Usage 两段；
    第一行 | id | name | health | power temp hugepage |
    第二行 | busid | util mem_used/mem_total hbm_used/hbm_total |
    Memory 均为 0 时用 HBM 作为显存口径。
    """
    gpus = []
    i = 0
    while i < len(lines) - 1:
        s1 = segs(lines[i]); s2 = segs(lines[i + 1])
        if len(s1) >= 4 and s1[2] in HEALTH_WORDS and len(s2) >= 2:
            p0 = s1[0].split()
            if p0 and p0[0].isdigit():
                gid = p0[0]
                # 新布局里 ID 与 Name 是两列（s1[1] 才是型号）
                name = s1[1] if len(s1) >= 2 else ""
                pt = nums(s1[3]); uu = nums(s2[1])
                if len(pt) >= 2 and len(uu) >= 3:
                    power = float(pt[0]); temp = float(pt[1])
                    util = float(uu[0])
                    mem_used, mem_total = float(uu[1]), float(uu[2])
                    if mem_total == 0 and len(uu) >= 5:
                        mem_used, mem_total = float(uu[3]), float(uu[4])
                    if mem_total > 0:
                        sn = ""
                        b = run_cmd("npu-smi info -t board -i %s" % gid)
                        ms = re.search(r"Serial Number\s*:\s*(\S+)", b)
                        if ms:
                            sn = ms.group(1)
                        g = base(util, mem_used, mem_total, power, temp, name, sn=sn)
                        g["gpu_power_metrics_available"] = True
                        g["gpu_temperature_metrics_available"] = True
                        g["index"] = gid
                        gpus.append(g)
            i += 2
            continue
        i += 1
    return gpus


def collect():
    text = run_cmd("npu-smi info")
    gpus = []
    lines = text.splitlines()
    i = 0
    while i < len(lines) - 1:
        s1 = segs(lines[i]); s2 = segs(lines[i+1])
        if s1 and s1[0][0].isdigit() and len(s1) >= 3 and len(s2) >= 3:
            p0 = s1[0].split()
            gid = p0[0]; name = " ".join(p0[1:])
            p1 = re.search(r"([-\d.]+)\s+([-\d.]+)", s1[2])
            u1 = re.search(r"([-\d.]+)\s+([-\d.]+)\s*/\s*([-\d.]+)\s+([-\d.]+)\s*/\s*([-\d.]+)", s2[2])
            if p1 and u1:
                power = float(p1.group(1)) if p1.group(1) != "-" else 0.0
                temp = float(p1.group(2))
                util = float(u1.group(1))
                mem_used = float(u1.group(4)); mem_total = float(u1.group(5))
                sn = ""
                b = run_cmd("npu-smi info -t board -i %s" % gid)
                ms = re.search(r"Serial Number\s*:\s*(\S+)", b)
                if ms: sn = ms.group(1)
                g = base(util, mem_used, mem_total, power, temp, name, sn=sn)
                g["gpu_power_metrics_available"] = p1.group(1) != "-"
                g["gpu_temperature_metrics_available"] = p1.group(2) != "-"
                g["index"] = gid
                gpus.append(g)
            i += 2
            continue
        i += 1
    seen = {}
    for g in gpus:
        seen.setdefault(g["index"], g)
    if not seen:
        # 新版布局（Ascend950DT 等）：Health 独立列 + HBM 显存段
        for g in collect_new_layout(lines):
            seen.setdefault(g["index"], g)
    gpus = [seen[k] for k in sorted(seen, key=lambda x: int(x))]
    attach_process_counts("huawei", gpus, text)
    return gpus


def main():
    out(collect())


if __name__ == "__main__":
    main()
