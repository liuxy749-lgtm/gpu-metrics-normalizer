#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"
python3 -m compileall -q gpu_info_exporter.py host_info_exporter.py main_server_monitor.py gpu_model_mapping.py gpu_process.py haiguang huawei cambricon kunlunxin amd moer muxi nvidia pingtouge qingwei suiyuan tianshu xiwang
python3 - <<'PY'
from nvidia import nvidia_gpu_info
from gpu_model_mapping import normalize_gpu_type

nvidia_gpu_info.run_cmd = lambda *_args, **_kwargs: (
    "0, NVIDIA A800 80GB PCIe, serial, uuid, 81920, 1024, 80896, "
    "25, 2, 80.5, 42\n"
)
rows = nvidia_gpu_info.collect()
assert len(rows) == 1, rows
assert rows[0]["gpu_power_metrics_available"] is True
assert rows[0]["gpu_temperature_metrics_available"] is True
assert rows[0]["gpu_memory_total_bytes"] == 81920 * 1048576
assert normalize_gpu_type("NVIDIA H20-3e") == "英伟达-H20-141G"
assert normalize_gpu_type("NVIDIA H20 96GB") == "英伟达-H20-96G"

# 进程占用解析（fixture 取自真机输出）
import gpu_process as gp

gpus = [{"index": "0", "gpu_uuid": "GPU-aaaa"}, {"index": "1", "gpu_uuid": "GPU-bbbb"}]
assert gp._by_uuid(gpus, "GPU-aaaa, 111\nGPU-bbbb, 222\nGPU-aaaa, 333\n") == {"0": 2, "1": 1}
assert gp._by_uuid(gpus, "No running compute processes found") == {"0": 0, "1": 0}
# 新版驱动（H20-3e 实测）无进程时直接空输出 + rc=0，调用方传 allow_empty=True 才写 0
assert gp._by_uuid(gpus, "   \n") is None
assert gp._by_uuid(gpus, "", allow_empty=True) == {"0": 0, "1": 0}
# 有进程但 uuid 全对不上（格式变了）→ 不输出，不能报 0
assert gp._by_uuid(gpus, "nvidia-smi: something changed\n") is None
# AMD：fdinfo 的 drm-pdev 归卡（rocm-smi --showpids 的 GPU(s) 是 KFD id，实测偏一位）
amd_gpus = [{"index": "0", "pci_bus_id": "0000:03:00.0"}, {"index": "1", "pci_bus_id": "0000:43:00.0"}]
_orig_listdir = gp.os.listdir


def _fake_listdir(path):
    if path == "/proc":
        return ["1", "2", "self", "267252"]
    if path == "/proc/1/fdinfo":
        return []
    if path == "/proc/2/fdinfo":
        return ["9"]
    if path == "/proc/267252/fdinfo":
        return ["9"]
    raise OSError(path)


class _FakeFH(object):
    def __init__(self, text):
        self._t = text

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, _n=-1):
        return self._t


def _fake_open(path, mode="r"):
    if path == "/proc/2/fdinfo/9":
        return _FakeFH("pos:\t0\ndrm-driver:\tamdgpu\ndrm-pdev:\t0000:43:00.0\n")
    if path == "/proc/267252/fdinfo/9":
        return _FakeFH("pos:\t0\ndrm-driver:\tamdgpu\ndrm-pdev:\t0000:43:00.0\n")
    raise OSError(path)


gp.os.listdir = _fake_listdir
gp.__dict__["open"] = _fake_open
try:
    assert gp._amd_fdinfo_counts(amd_gpus)[0] == {"0": 0, "1": 2}
finally:
    gp.os.listdir = _orig_listdir
    gp.__dict__.pop("open", None)

# AMD 空载机：fdinfo 无占用 + rocm-smi 也无进程 → 写 0；rocm-smi 有进程而 fdinfo 抓不到 → 不输出
_orig_first_exec, _orig_run = gp._first_exec, gp._run
gp._first_exec = lambda candidates: "/usr/bin/rocm-smi"
try:
    gp._run = lambda cmd, timeout=12: (0, "No KFD processes found\n")
    assert gp._amd(amd_gpus) == {"0": 0, "1": 0}
    gp._run = lambda cmd, timeout=12: (0, "267252\tpython\t1\t1495748608\n")
    assert gp._amd(amd_gpus) is None
    gp._run = lambda cmd, timeout=12: (1, "driver not loaded\n")
    assert gp._amd(amd_gpus) is None
finally:
    gp._first_exec, gp._run = _orig_first_exec, _orig_run

# 海光空载机只打印 "No KFD PIDs currently running!"，要写 0；表在但归不到卡则不出
hg = [{"index": "0", "pci_bus_id": "0000:03:00.0"}, {"index": "1", "pci_bus_id": "0000:43:00.0"}]
gp._first_exec = lambda candidates: "/opt/hyhal/bin/hy-smi"
try:
    gp._run = lambda cmd, timeout=12: (0, "\nNo KFD PIDs currently running!\n")
    assert gp._haiguang(hg) == {"0": 0, "1": 0}
    gp._run = lambda cmd, timeout=12: (
        0, "PIDs for KFD processes\nPID: 123\n    PCI BUS: 0000:43:00.0\n")
    assert gp._haiguang(hg) == {"0": 0, "1": 1}
    gp._run = lambda cmd, timeout=12: (0, "PIDs for KFD processes\nPID: 123\n    PCI BUS: \n    VRAM USED(MiB): 0\n")
    # PCI 全空 + 卡侧显存在基线（2MiB/卡）→ 残留 KFD 引用，真空闲，要写 0
    hg_idle = [{"index": "0", "pci_bus_id": "0000:03:00.0", "memory_used_bytes": 2 * 1024 * 1024},
               {"index": "1", "pci_bus_id": "0000:43:00.0", "memory_used_bytes": 2 * 1024 * 1024}]
    assert gp._haiguang(hg_idle) == {"0": 0, "1": 0}
    # PCI 全空但卡上有显存占用 → 确有进程、归卡不可靠，不能写 0
    hg_busy = [{"index": "0", "pci_bus_id": "0000:03:00.0", "memory_used_bytes": 399 * 1024 * 1024},
               {"index": "1", "pci_bus_id": "0000:43:00.0", "memory_used_bytes": 2 * 1024 * 1024}]
    assert gp._haiguang(hg_busy) is None
    # 没有卡侧显存字段时保守处理：按 0 视为基线，仍可判空闲
    assert gp._haiguang(hg) == {"0": 0, "1": 0}
    gp._run = lambda cmd, timeout=12: (1, "hy-smi: driver not loaded\n")
    assert gp._haiguang(hg) is None
finally:
    gp._first_exec, gp._run = _orig_first_exec, _orig_run

blocks = ("XPU 00000000:18:00.0\n    Processes\n        Process ID                        : 886077\n"
          "XPU 00000000:3A:00.0\n    Processes                             : None\n")
assert gp._by_blocks(gpus, blocks) == {"0": 1, "1": 0}

table = ("Processes:\nID   PID           Process name                           GPU Memory\n"
         "0    265749        /root/tileops/busy           36MiB\n"
         "0    759146        /root/tileops/busy           44MiB\n")
assert gp._by_table(gpus, table, "Processes:", __import__("re").compile(r"^(\d+)\s+\d+\s+\S")) == {"0": 2, "1": 0}

gp._COLLECTORS["__fixture"] = lambda _gpus, _raw=None: {"0": 3, "1": 0}
gp.attach_process_counts("__fixture", gpus)
assert gpus[0]["gpu_process_count"] == 3 and gpus[0]["gpu_process_occupied"] == 1
assert gpus[1]["gpu_process_count"] == 0 and gpus[1]["gpu_process_occupied"] == 0

unsupported = [{"index": "0"}]
gp.attach_process_counts("suiyuan", unsupported)
assert "gpu_process_occupied" not in unsupported[0]

# 昇腾 910B（每 NPU 单 die）与 910C（双 die 同 PID）两种进程表
ascend = [{"index": str(i)} for i in range(8)]
ascend_text = (
    "| 0       0                 | 54130         | python3                  | 148                     |\n"
    "| 0       0                 | 55226         | sglangschedul            | 44611                   |\n"
    "| 1       0                 | 55226         | sglangschedul            | 44611                   |\n"
    "| No running processes found in NPU 7                                                            |\n"
)
assert gp._huawei(ascend, ascend_text) == {"0": 2, "1": 1, "2": 0, "3": 0, "4": 0, "5": 0, "6": 0, "7": 0}
assert gp._huawei(ascend, "| 1       0                 | 1184578       | VLLMEngineCor            | 9448 |\n"
                            "| 1       1                 | 1184578       | VLLMEngineCor            | 9448 |\n")["1"] == 1

# uuid 缺失的卡不写 0（未知不能当空闲）
assert gp._by_uuid([{"index": "0", "gpu_uuid": "GPU-aaaa"}, {"index": "1"}],
                   "GPU-aaaa, 1\n") == {"0": 1}

# 寒武纪 cnmon all（fixture = 192.0.2.15 实机，MI 列为 "/"，旧正则按纯数字匹配会漏成 0 进程）
camb = [{"index": str(i)} for i in range(8)]
camb_text = (
    "| Processes:                                                                   |\n"
    "|  Card  MI  PID     Command Line                             MLU Memory Usage |\n"
    "|==============================================================================|\n"
    "|  0     /   2831985 /usr/bin/python3                                   34 MiB |\n"
    "|  0     /   2511046 /usr/bin/python3                                  548 MiB |\n"
)
expect = {str(i): 0 for i in range(8)}
expect["0"] = 2
assert gp._cambricon(camb, camb_text) == expect
# 无 MI 列的排版也要认
assert gp._cambricon(camb, "| Processes: |\n| Card MI PID Command Line MLU Memory Usage |\n"
                           "|  3    777    python3    10 MiB |\n")["3"] == 1
# 明确写了「没有进程」→ 0；只给表头却解析不出行 → None（不许把未知写成 0）
assert gp._cambricon(camb, "| Processes: |\n|  No running processes found |\n") == {str(i): 0 for i in range(8)}
assert gp._cambricon(camb, "| Processes: |\n|  Card  MI  PID  Cmdline  Mem |\n| ??? 格式全变了 |\n") is None

# 清微 tsm_smi：进程表首列是 chip id（0..31），必须按 chip→card 归并
qing = [{"index": "0"}, {"index": "1"}]
qing_text = (
    "|  Card  Name              | Chip    Bus-Id      Temp   Pwr-Usage      Mem-Usage      NPU-Util |\n"
    "|==========================+===================================================================|\n"
    "|  0    TX8110-256-00      |  0    0000:a3:00.0   44C   62W / 200W   38458M / 65536M     0%    |\n"
    "|                          |  1    0000:a1:00.0   44C   65W / 200W   38459M / 65536M     0%    |\n"
    "|--------------------------+-------------------------------------------------------------------|\n"
    "|  1    TX8110-256-00      |  2    0000:b0:00.0   44C   65W / 200W   38459M / 65536M     0%    |\n"
    "|                          |  3    0000:ae:00.0   44C   65W / 200W   38314M / 65536M     0%    |\n"
    "+-----------------------------------------------------------------------------+\n"
    "| Processes:                                                                  |\n"
    "|  Card   PID      Process name                            Memory Usage       |\n"
    "|=============================================================================|\n"
    "|   0     695514     python3                                 23731M           |\n"
    "|   3     4142473    python                                  23815M           |\n"
)
assert gp._qingwei(qing, qing_text) == {"0": 1, "1": 1}, gp._qingwei(qing, qing_text)
# 8 card × 4 chip：进程表首列 24/25 是 chip 号，须归到 card 6（不能当成 card 24）
q8 = ["|  Card  Name              | Chip    Bus-Id      Temp   Pwr-Usage      Mem-Usage      NPU-Util |"]
for _card in range(8):
    for _j in range(4):
        _head = "|  %d    TX8110-256-00      " % _card if _j == 0 else "|                          "
        q8.append(_head + ("|  %d    0000:a3:00.0   44C   62W / 200W   8224M / 65536M     0%%    |" % (_card * 4 + _j)))
q8 += ["| Processes:                                                                  |",
       "|  Card   PID      Process name                            Memory Usage       |",
       "|  24     695514     python3                                 23731M           |",
       "|  25     4142473    python                                  23815M           |"]
qing2 = [{"index": str(i)} for i in range(8)]
assert gp._qingwei(qing2, "\n".join(q8)) == dict({str(i): 0 for i in range(8)}, **{"6": 2})
assert gp._qingwei(qing2, "| Processes: |\n|  No running processes found |\n") == {str(i): 0 for i in range(8)}
assert gp._qingwei(qing2, "| Processes: |\n|  Card PID Process name Mem |\n| xx yy zz |\n") is None

# 沐曦空闲标记（fixture = 198.51.100.101 实机）
assert gp._muxi([{"index": "0"}], "| Process: |\n|  GPU  PID  Process Name  Usage(MiB) |\n"
                                 "|==========| \n|  no process found |\n") == {"0": 0}

# 燧原 efsmi pmon（fixture = 203.0.113.41 实机）：只把 DevMem%>=1 的算占卡，
# 0.2% 是「仅挂上下文」（uvicorn / 残留 spawn_main），不能算占用
sui = [{"index": str(i)} for i in range(8)]
pmon = (
    "*Dev Pid      DevMem  SysMem  Command           \n"
    "*Idx #        %       M       Name              \n"
    "0    2779124  0.2     172.0   /opt/venv/bin/python vllm serve\n"
    "0    2779820  91.6    514.8   VLLM::Worker_TP0\n"
    "1    2779124  0.2     172.0   /opt/venv/bin/python vllm serve\n"
    "1    2779821  91.6    514.8   VLLM::Worker_TP1\n"
    "4    2779124  0.2     172.0   /opt/venv/bin/python vllm serve\n"
    "4    2779820  0.2     172.0   VLLM::Worker_TP0\n"
)
expect = {str(i): 0 for i in range(8)}
expect["0"] = 1
expect["1"] = 1
assert gp._suiyuan(sui, pmon) == expect
# 空闲机：显式 "no process running on" + 只有 0.2% 的常驻服务 → 全 0
idle_pmon = ("*Dev Pid      DevMem  SysMem  Command\n*Idx #        %       M       Name\n"
             "0    1428818  0.2     172.0   spawn_main\n"
             + "".join("%d    N/A      N/A     N/A     no process running on\n" % i for i in range(1, 8)))
assert gp._suiyuan(sui, idle_pmon) == {str(i): 0 for i in range(8)}
# 没有 pmon 表头（版本不支持 pmon）→ 不输出，不能当 0
assert gp._suiyuan(sui, "DEV ID 0\n    Driver Info\n") is None
# 老版 efsmi 用长选项 --pmon：_COLLECTORS 里两种命令都会试，这里断言候选顺序与解析共用
assert gp._SUIYUAN_CMDS[0] == "efsmi pmon -c 1" and "efsmi --pmon 1" in gp._SUIYUAN_CMDS[1]
# 老版 pmon 不退出、会刷多份快照 → 只取第一份，不能重复计数
multi = ("*Dev Pid      DevMem  SysMem  Command\n*Idx #        %       M       Name\n"
         "0    111  91.6  514.8  Worker\n"
         "*Dev Pid      DevMem  SysMem  Command\n*Idx #        %       M       Name\n"
         "0    111  91.6  514.8  Worker\n0    222  88.0  514.8  Worker2\n")
assert gp._suiyuan(sui, multi)["0"] == 1, gp._suiyuan(sui, multi)
PY
bash -n install.sh install-host.sh deploy/common.sh deploy/install.sh deploy/install-host.sh deploy/uninstall.sh scripts/build-tar.sh
if grep -E '^(import|from) (psutil|prometheus_client)' host_info_exporter.py; then
  echo "ERROR: host exporter contains a third-party Python dependency" >&2
  exit 1
fi
echo "Validation passed"
