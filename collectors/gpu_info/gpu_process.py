#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GPU 卡进程占用采集，供各厂商 adapter 调用。

attach_process_counts(vendor, gpus, raw) 给每条卡记录补三个字段：
    process_count / gpu_process_count / gpu_process_occupied(0|1)

命令不存在、执行失败或输出对不上卡数时不补字段，导出端因此不输出该指标，
避免把「查不到」写成「没有进程」。raw 传入 adapter 已抓到的同一条命令输出时不再重复执行。
"""

import glob
import os
import re
import subprocess

TIMEOUT = 12

# 卡侧显存基线：驱动自身占用通常 1~8MiB（实测海光 BW1000 空载 2MiB/卡）。
# 低于该阈值才认为"没有任何进程在这张卡上"，用于驱动不给 PCI 时的兜底判定。
VRAM_BASELINE_BYTES = 32 * 1024 * 1024

_BLOCK_RE = re.compile(r"^(XPU|PPU|GPU)\s+[0-9A-Fa-f:.]+\s*$")
_UUID_RE = re.compile(r"^GPU-[0-9A-Za-z-]{4,}$")
_PCI_RE = re.compile(r"([0-9A-Fa-f]{4}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}\.[0-7])")


def _run(cmd, timeout=TIMEOUT):
    try:
        p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=_ENV)
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out.decode("utf-8", "replace")
    except Exception:
        return -1, ""


_ENV = dict(os.environ)


def _with_lib(path):
    """corex 等厂商运行时不写 ld.so.conf：把 SMI 同级 lib 目录塞进子进程环境。"""
    if path and os.path.isdir(path):
        _ENV["LD_LIBRARY_PATH"] = path + ":" + _ENV.get("LD_LIBRARY_PATH", "")


def _find_ixsmi():
    """天数 corex 运行时按驱动版本分目录安装，优先用默认软链，再取最高版本。"""
    default_link = "/usr/local/corex/bin/ixsmi"
    if os.path.exists(default_link) and os.access(default_link, os.X_OK):
        base = os.path.dirname(os.path.dirname(os.path.realpath(default_link)))
        for name in ("lib", "lib64"):
            if os.path.isdir(os.path.join(base, name)):
                return default_link, os.path.join(base, name)
        return default_link, ""
    found = []
    for path in glob.glob("/usr/local/corex-*/bin/ixsmi"):
        if not os.access(path, os.X_OK):
            continue
        ver = re.search(r"corex-([\d.]+)", path)
        found.append(([int(n) for n in re.findall(r"\d+", ver.group(1) if ver else "0")], path))
    if found:
        found.sort(key=lambda item: item[0])
        path = found[-1][1]
        base = os.path.dirname(os.path.dirname(path))
        for name in ("lib", "lib64"):
            if os.path.isdir(os.path.join(base, name)):
                return path, os.path.join(base, name)
        return path, ""
    for path in ("/usr/bin/ixsmi", "/usr/local/bin/ixsmi"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path, ""
    return "", ""


def _first_exec(candidates):
    for pattern in candidates:
        paths = glob.glob(pattern) if any(c in pattern for c in "*?[") else [pattern]
        for path in paths:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return ""


def _id(gpu, position):
    for key in ("index", "gpu_id", "dev_id"):
        value = gpu.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return str(position)


def _all_zero(gpus):
    return {_id(gpu, pos): 0 for pos, gpu in enumerate(gpus)}


# ---------- uuid 口径：nvidia / tianshu ----------
def _by_uuid(gpus, text, allow_empty=False):
    """allow_empty：调用方已确认 SMI 返回码为 0，此时「完全没有输出」就是零个进程。

    新版驱动（实测 H20-3e / 驱动 570 系）在没有计算进程时 --query-compute-apps
    不打印 "No running processes found"，而是直接空输出 + rc=0；旧代码只认那句英文，
    会把整机进程指标吞掉（漏报成「采不到」）。rc!=0 时调用方仍返回 None。
    """
    if not text.strip():
        return _all_zero(gpus) if allow_empty else None
    if "No running" in text:
        return _all_zero(gpus)
    counts = {}
    for line in text.splitlines():
        first = line.split(",")[0].strip()
        if _UUID_RE.match(first):
            counts[first] = counts.get(first, 0) + 1
    if not counts:  # 有输出但一行 uuid 都没解析出来 = 输出格式变了，不能当「零个进程」
        return None
    out = {}
    hit = 0
    for pos, gpu in enumerate(gpus):
        uuid = (gpu.get("gpu_uuid") or "").strip()
        if not uuid:
            continue
        out[_id(gpu, pos)] = counts.get(uuid, 0)
        if uuid in counts:
            hit += 1
    if counts and not hit:
        return None
    return out


def _nvidia(gpus, raw=None):
    rc, text = _run("nvidia-smi --query-compute-apps=gpu_uuid --format=csv,noheader")
    if rc != 0:  # 报错文本不能当成「零个进程」
        return None
    return _by_uuid(gpus, text, allow_empty=True)


def _tianshu(gpus, raw=None):
    smi, lib_dir = _find_ixsmi()
    if not smi:
        return None
    _with_lib(lib_dir)
    rc, text = _run("%s --query-compute-apps=gpu_uuid --format=csv,noheader" % smi)
    if rc != 0:
        return None
    return _by_uuid(gpus, text, allow_empty=True)


# ---------- 卡块口径：kunlunxin / pingtouge / xiwang ----------
def _by_blocks(gpus, text):
    if not text.strip():
        return None
    flags, cur = [], None
    for line in text.splitlines():
        stripped = line.strip()
        if _BLOCK_RE.match(stripped):
            if cur is not None:
                flags.append(cur)
            cur = False
            continue
        if cur is None:
            continue
        if "Process ID" in stripped:
            cur = True
        elif re.match(r"^Processes\s*:\s*None", stripped):
            cur = False
    if cur is not None:
        flags.append(cur)
    if len(flags) != len(gpus):
        return None
    return {_id(gpu, pos): (1 if flags[pos] else 0) for pos, gpu in enumerate(gpus)}


def _kunlunxin(gpus, raw=None):
    _, text = _run("xpu-smi -q -d PIDS")
    return _by_blocks(gpus, text)


def _pingtouge(gpus, raw=None):
    _, text = _run("ppu-smi -q -d PIDS")
    return _by_blocks(gpus, text)


def _xiwang(gpus, raw=None):
    _, text = _run("pt_smi -q -d PIDS")
    return _by_blocks(gpus, text)


# ---------- 表格口径：moer / muxi / cambricon / qingwei ----------
_EMPTY_MARKERS = ("no running processes", "no process found", "no running process", "no processes found")


def _by_table(gpus, text, anchor, row_re, empty_markers=_EMPTY_MARKERS,
              zero_when_empty=False, header_hint=None, key_map=None):
    """解析表格型进程段。

    - 段内有明确「没有进程」字样 → 全 0（确定性空闲）
    - 解析到 ≥1 行且能归到卡 → 按卡计数
    - 一行都归不上、又没有空标记 → None（格式不认，宁缺不误报 0）
    zero_when_empty 仅对已在真机确认「空闲时就是空表」的厂商打开（moer/muxi）。
    """
    if not text.strip():
        return None
    counts = _all_zero(gpus)
    started = False
    attributed = 0
    seen_header = False
    for line in text.splitlines():
        stripped = line.strip()
        if anchor in stripped:
            started = True
            continue
        if not started:
            continue
        low = stripped.lower()
        if any(marker in low for marker in empty_markers):
            return counts
        match = row_re.match(stripped)
        if not match:
            if header_hint and header_hint.lower() in low:
                seen_header = True
            continue
        key = str(int(match.group(1)))
        if key_map:
            key = key_map.get(key, key)
        if key in counts:
            counts[key] += 1
            attributed += 1
    if attributed:
        return counts
    if zero_when_empty and (not header_hint or seen_header):
        return counts
    return None


_MOER_ROW_RE = re.compile(r"^(\d+)\s+\d+\s+\S")
_MUXI_ROW_RE = re.compile(r"^\|\s*(\d+)\s+\d+\s+\S")
# 寒武纪 MI 列在非虚拟化下是 "/"（MLU590-M9DE 实测），不能按纯数字匹配
_CAMB_ROW_RE = re.compile(r"^\|\s*(\d+)\s+(?:(?:\d+|/|-)\s+)?\d+\s+\S")
_QINGWEI_ROW_RE = re.compile(r"^\|\s*(\d+)\s+\d+\s+\S")


def _moer(gpus, raw=None):
    text = raw if raw is not None else _run("mthreads-gmi")[1]
    return _by_table(gpus, text, "Processes:", _MOER_ROW_RE,
                     zero_when_empty=True, header_hint="Process name")


def _muxi(gpus, raw=None):
    rc, text = (0, raw) if raw is not None else _run("mx-smi --show-process")
    if rc != 0:
        return None
    return _by_table(gpus, text, "Process:", _MUXI_ROW_RE,
                     zero_when_empty=True, header_hint="Process Name")


def _cambricon(gpus, raw=None):
    rc, text = (0, raw) if raw is not None else _run("cnmon all")
    if rc != 0:
        return None
    return _by_table(gpus, text, "Processes:", _CAMB_ROW_RE)


def _qingwei_chip_map(text, n_cards):
    """tsm_smi 进程表首列其实是 chip id（0..Chip count-1），不是 card id。

    实测 TX8110-256-00 是 8 card × 4 chip = 32 chip，进程行出现 8/24/27/30/31 等
    >7 的号，直接当 card 会错标。从设备表的 card 块反查 chip→card；取不到就按
    chip 数均分推断，仍不一致则返回空（上层不输出，避免错标）。
    """
    chip_to_card, cur = {}, None
    for line in text.splitlines():
        if "Processes:" in line:
            break
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3:
            continue
        head, body = parts[1], parts[2]
        hp = head.split()
        if len(hp) >= 2 and hp[0].isdigit():
            cur = hp[0]
        elif head:
            continue
        if cur is None:
            continue
        mm = re.match(r"^(\d+)\s+\S", body)
        if mm:
            chip_to_card.setdefault(str(int(mm.group(1))), cur)
    if chip_to_card and set(chip_to_card.values()) <= set(str(i) for i in range(max(n_cards, 1))):
        return chip_to_card
    chips = len(chip_to_card)
    if n_cards > 0 and chips and chips % n_cards == 0:
        per = chips // n_cards
        return {str(i): str(i // per) for i in range(chips)}
    return {}


def _qingwei(gpus, raw=None):
    rc, text = _run("tsm_smi") if raw is None else (0, raw)
    if rc != 0 or not text.strip():
        return None
    return _by_table(gpus, text, "Processes:", _QINGWEI_ROW_RE,
                     key_map=_qingwei_chip_map(text, len(gpus)))


# ---------- 昇腾：按 NPU 汇总 chip ----------
def _huawei(gpus, raw=None):
    text = raw if raw is not None else _run("npu-smi info")[1]
    if not text.strip():
        return None
    counts = _all_zero(gpus)
    pids = {}
    seen = False
    for line in text.splitlines():
        stripped = line.strip()
        if "No running processes found in NPU" in stripped:
            seen = True
            continue
        if not stripped.startswith("|"):
            continue
        cols = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cols) < 3:
            continue
        head = cols[0].split()
        # 910B/910C: 首列是 "<NPU> <Chip>" 两段；950DT 新版只给 "<NPU>" 一段
        if not head or not all(h.isdigit() for h in head) or not cols[1].isdigit():
            continue
        npu = str(int(head[0]))
        if npu in counts:
            # 同一进程可能同时占一个 NPU 的两个 die，按 PID 去重
            pids.setdefault(npu, set()).add(cols[1])
            seen = True
    for npu, items in pids.items():
        counts[npu] = len(items)
    return counts if seen else None


# ---------- 海光：hy-smi --showpids 按 PCI 归属 ----------
def _haiguang(gpus, raw=None):
    smi = _first_exec(["hy-smi", "/opt/hyhal/bin/hy-smi", "/usr/local/hyhal/bin/hy-smi",
                       "/opt/dtk-*/bin/hy-smi", "/opt/dtk-*/.hyhal/bin/hy-smi"])
    if not smi:
        smi = _first_exec(["rocm-smi", "/opt/rocm/bin/rocm-smi", "/opt/dtk-*/bin/rocm-smi"])
    if not smi:
        return None
    rc, text = _run("%s --showpids" % smi)
    if rc != 0:
        return None
    # 空载机只打印 "No KFD PIDs currently running!"，没有进程表 —— 这是真空闲，要写 0；
    # 有表但一行都归不到卡（PCI 为空/格式变了）才不输出。
    if "No KFD PIDs" in text or "no KFD PIDs" in text:
        return _all_zero(gpus)
    if "PIDs for KFD processes" not in text:
        return None
    by_pci = {}
    for line in text.splitlines():
        match = re.search(r"PCI BUS:\s*\[?'?([0-9A-Fa-f:.]+)", line)
        if not match:
            continue
        pci = match.group(1).rstrip("', ").lower()
        if _PCI_RE.fullmatch(pci):
            by_pci[pci] = by_pci.get(pci, 0) + 1
    if not by_pci:
        # 有进程表但一条都没归到卡。两种成因：
        #  a) 真空闲：hy-smi 仍列出若干 PID，但 PCI BUS 全空、VRAM 0、%nan/inf —— 是残留 KFD
        #     引用（实测 192.0.2.25：PID 3036 是存活 44 天的 python3，全机无进程持有 /dev/kfd，
        #     8 张卡显存都是 2MiB 基线）。
        #  b) 确实有进程在算，只是驱动不给 PCI —— 实测 192.0.2.15 有 4 张卡显存 83~399MiB。
        # 用卡侧显存区分：全部卡都在基线附近才敢写 0，否则不输出（宁可"未知"也不误报"空闲"）。
        max_used = 0
        for gpu in gpus:
            try:
                max_used = max(max_used, int(gpu.get("memory_used_bytes") or 0))
            except (TypeError, ValueError):
                return None
        if max_used <= VRAM_BASELINE_BYTES:
            counts = _all_zero(gpus)
            for pos, gpu in enumerate(gpus):
                gpu["process_detect_note"] = "kfd_pci_unavailable_vram_baseline"
            return counts
        return None
    counts = _all_zero(gpus)
    for pos, gpu in enumerate(gpus):
        pci = (gpu.get("pci_bus_id") or "").strip().lower()
        if pci in by_pci:
            counts[_id(gpu, pos)] = by_pci[pci]
    return counts


# ---------- AMD：/proc/*/fdinfo 的 drm-pdev 按 PCI 归属 ----------
# rocm-smi --showpids 的 GPU(s) 列是 KFD gpu_id，不是 --showbus 的 GPU[i] 序号：
# 实测 192.0.2.66 上进程报 GPU(s)=1，实际 drm-pdev 是 0000:43:00.0（showbus 的 GPU[2]，
# 也是显存 1.45GB 的那张卡）→ 按 GPU(s) 会错标到空闲卡。改用 fdinfo 的 drm-pdev 精确归卡。
_FDINFO_PDEV_RE = re.compile(
    r"drm-pdev:\s*([0-9A-Fa-f]{4}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}\.[0-7])")


def _amd_fdinfo_counts(gpus):
    """扫 /proc/*/fdinfo 的 drm-pdev，按 PCI 把 PID 归到卡。返回 (counts, 是否抓到过)。"""
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return None, False
    by_pci = {}
    for pid in pids:
        fddir = os.path.join("/proc", pid, "fdinfo")
        try:
            fds = os.listdir(fddir)
        except OSError:
            continue
        for fd in fds:
            try:
                with open(os.path.join(fddir, fd), "r") as fh:
                    head = fh.read(512)
            except OSError:
                continue
            if "drm-pdev" not in head:
                continue
            match = _FDINFO_PDEV_RE.search(head)
            if match:
                by_pci.setdefault(match.group(1).lower(), set()).add(pid)
    counts = _all_zero(gpus)
    for pos, gpu in enumerate(gpus):
        pci = (gpu.get("pci_bus_id") or "").strip().lower()
        if pci and pci in by_pci:
            counts[_id(gpu, pos)] = len(by_pci[pci])
    return counts, bool(by_pci)


def _amd(gpus, raw=None):
    counts, found = _amd_fdinfo_counts(gpus)
    if counts is not None and found:
        return counts
    # fdinfo 一个 amdgpu 占用都没看到：真空闲，还是读不到 /proc？
    # 用 rocm-smi 交叉确认：它也没进程 → 真空闲写 0；它有进程而 fdinfo 抓不到 → 归卡不可靠，不输出。
    # 注意空载机上 rocm-smi 只打印 "No KFD processes found" 之类，不再有 "KFD process information" 段。
    smi = _first_exec(["rocm-smi", "/opt/rocm/bin/rocm-smi", "/opt/rocm-*/bin/rocm-smi"])
    if not smi:
        return None
    rc, text = _run("%s --showpids" % smi)
    if rc != 0:
        return None
    if re.search(r"^\d+\s", text, re.M):
        return None
    return counts


# ---------- 无进程查询能力的厂商 ----------
def _unsupported(gpus, raw=None):
    return None


# ---------- 燧原：efsmi pmon（无 -q 进程段，但有 pmon 子命令） ----------
# pmon 会把「只是打开了设备上下文」的进程也列出来（实测 uvicorn / 已退出任务的
# 残留 spawn_main 都是 0.2%），按行数统计会让空闲卡全变「占用」。真实占卡的进程
# DevMem% 在 84%~92% 量级，故用 1% 作为门槛区分「占用」与「仅挂上下文」。
_SUIYUAN_MIN_DEVMEM_PCT = 1.0
# efsmi 有两种版本：新版把 pmon 做成子命令（efsmi pmon -c 1），
# 老版（copyright 2024-2025）只有长选项（--pmon <loop>），传子命令会被当垃圾参数、
# 静默打印默认卡表 → 必须两种都试，且以输出里有没有 *Idx 表头为准。
_SUIYUAN_CMDS = ("efsmi pmon -c 1", "efsmi --pmon 1 2>/dev/null | head -n 200")


def _run_partial(cmd, timeout=8):
    """跑会一直刷屏、不会自己退出的命令（老版 efsmi --pmon）：超时杀掉并保留已拿到的输出。

    stderr 必须丢到 /dev/null：老版 efsmi 会往 stderr 大量输出，接成 PIPE 会写满 64KB
    缓冲区把进程卡死，表现为「stdout 一个字节都读不到」。
    """
    try:
        proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=_ENV)
    except Exception:
        return -1, ""
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            out, _ = proc.communicate(timeout=5)
        except Exception:
            out = b""
        return 0, out.decode("utf-8", "replace")


def _first_snapshot(text):
    """pmon 是周期刷新，多份快照会重复计数 → 只留第一份表。

    快照边界是第二份表头（`*Dev Pid` / `*Idx`）；注意同一份快照里两行表头都出现，
    所以只能按「同一个 marker 的第二次出现」切，不能按任何一个表头切。
    """
    marker = "*Dev Pid" if "*Dev Pid" in text else "*Idx"
    first = text.find(marker)
    if first < 0:
        return text
    nxt = text.find(marker, first + 1)
    return text[:nxt] if nxt > first else text


def _suiyuan(gpus, raw=None):
    if raw is not None:
        text = raw
    else:
        text = ""
        for cmd in _SUIYUAN_CMDS:
            _, out = _run_partial(cmd)
            if "*Idx" in out or "*Dev Pid" in out:
                text = out
                break
        if not text:
            return None  # 两个版本都拿不到 pmon 表 → 不输出
    if "*Idx" not in text and "*Dev Pid" not in text:
        return None  # 不是 pmon 表（版本不支持），不输出
    text = _first_snapshot(text)
    counts = _all_zero(gpus)
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or not parts[0].isdigit() or not parts[1].isdigit():
            continue  # "1 N/A N/A N/A no process running on" 走这里
        try:
            devmem = float(parts[2])
        except ValueError:
            continue
        if devmem < _SUIYUAN_MIN_DEVMEM_PCT:
            continue
        key = str(int(parts[0]))
        if key in counts:
            counts[key] += 1
    return counts


_COLLECTORS = {
    "nvidia": _nvidia,
    "tianshu": _tianshu,
    "kunlunxin": _kunlunxin,
    "pingtouge": _pingtouge,
    "xiwang": _xiwang,
    "moer": _moer,
    "muxi": _muxi,
    "cambricon": _cambricon,
    "qingwei": _qingwei,
    "huawei": _huawei,
    "haiguang": _haiguang,
    "amd": _amd,
    "suiyuan": _suiyuan,
    "enflame": _suiyuan,
}


def attach_process_counts(vendor, gpus, raw=None):
    if not gpus:
        return gpus
    collector = _COLLECTORS.get(str(vendor or "").strip().lower())
    if collector is None:
        return gpus
    try:
        counts = collector(gpus, raw)
    except Exception:
        counts = None
    if not counts:
        return gpus
    for pos, gpu in enumerate(gpus):
        key = _id(gpu, pos)
        if key not in counts:
            continue
        count = int(counts[key] or 0)
        gpu["process_count"] = count
        gpu["gpu_process_count"] = count
        gpu["gpu_process_occupied"] = 1 if count > 0 else 0
    return gpus
