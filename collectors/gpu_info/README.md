# GPU Info Collectors

`gpu_info` 是一组轻量级主机侧采集组件，把不同厂商 GPU/NPU/加速卡的本机 SMI 输出统一成 Prometheus 指标或 JSON。它适合做本机巡检、边缘节点自采集，或作为 OTel 归一化链路之外的旁路校验。

本项目是 `gpu-metrics-normalizer` 的采集端实现，与仓库根目录 `configs/` 下的 OTel exporter 归一化配置互补：

- `configs/`：基于各厂商 exporter 的 OTel 指标归一化；
- `collectors/gpu_info/`：直接调用本机 SMI/sysfs，不依赖厂商私有 SDK 或 exporter。

当前同步版本：`1.1.15`。仅依赖 Python 3.6+ 标准库，不需要 pip 安装依赖。

## 组件

| 组件 | 说明 | 默认端口 |
|---|---|---|
| `gpu_info_exporter.py` | 统一 GPU 指标 exporter，Prometheus 格式 | `21001/metrics` |
| `host_info_exporter.py` | 主机指标 exporter（CPU/内存/磁盘/网卡/OS） | `21002/metrics` |
| `main_server_monitor.py` | 厂商检测、采集路由与旧版 JSON 上报（兼容历史接收端） | 无 |
| `<vendor>/*_info.py` | 各厂商采集 adapter，输出统一 JSON | 无 |

两个 exporter 均由 systemd 托管，采集在后台线程执行，`/metrics` 直接返回最近一次快照，不会被厂商 SMI 阻塞。

## 支持厂商

| 厂商 | 型号/系列 | adapter | 数据源 |
|---|---|---|---|
| NVIDIA | A100/A800/H100/H800/H20/B200/V100/4090 等 | `nvidia/nvidia_gpu_info.py` | `nvidia-smi` |
| AMD | Radeon PRO W7900D-48G | `amd/amd_radeon_info.py` | `rocm-smi` + sysfs |
| 华为昇腾 | 910B/910C/950DT | `huawei/ascend_910c_info.py` | `npu-smi` |
| 寒武纪 | MLU590 | `cambricon/cambricon_mlu590_info.py` | `cnmon` |
| 天数智芯 | BI-V100/BI-V150/MR-V100/TG-V200 | `tianshu/tianshu_iluvatar_info.py` | `ixsmi` |
| 摩尔线程 | MTT S5000 | `moer/moer_s5000_info.py` | `mthreads-gmi` |
| 沐曦 | MetaX C550/C588 | `muxi/muxi_mc550.py` | `mx-smi` |
| 平头哥 | PPU ZW810E | `pingtouge/ppu_zw810e_info.py` | `ppu-smi` |
| 昆仑芯 | P800 | `kunlunxin/kunlunxin_p800_info.py` | `xpu-smi` |
| 清微 | TX81/TX8110 | `qingwei/qingwei_tx81_info.py` | `tsm_smi` |
| 燧原 | S60 | `suiyuan/enflame_s60_info.py` | `efsmi` |
| 海光 | BW1000/BW1100 | `haiguang/hygon_bw1000_info.py` | sysfs（无需 SMI） |
| 曦望 | Sunrise S2 | `xiwang/sunrise_s2_info.py` | `pt_smi` |

厂商检测按 PCI vendor 优先，再按厂商专有 SMI 命令探测；`nvidia-smi` 放在最后，避免部分国产卡的兼容 stub 被误判为 NVIDIA。AMD 与海光通过 PCI vendor ID（`0x1002` / `0x1d94`）区分。

## GPU 指标

| 指标 | 说明 | 单位 |
|---|---|---|
| `gpu_utilization_ratio` | GPU/NPU 利用率 | 0–1 |
| `gpu_memory_usage_ratio` | 显存/HBM 使用率 | 0–1 |
| `gpu_memory_total_bytes` | 显存总量 | bytes |
| `gpu_memory_used_bytes` | 显存已用 | bytes |
| `gpu_memory_free_bytes` | 显存空闲 | bytes |
| `gpu_power_usage_watts` | 当前功耗 | watts |
| `gpu_temperature` | 温度 | ℃ |
| `gpu_process_occupied` | 卡上是否有计算进程 | 0/1 |
| `gpu_process_count` | 卡上计算进程数 | count |
| `gpu_info` | 型号/厂商/hostname/ip 等静态标签 | gauge |

进程指标由 `gpu_process.py` 统一解析。**查不到进程信息时不输出该序列**，而不是写 0，避免把“未知”误判成“空闲”；只有厂商工具明确返回“无进程”时才写 0。

exporter 自监控指标：`gpu_exporter_up`、`gpu_exporter_last_success_timestamp_seconds`、`gpu_exporter_scrape_duration_seconds`、`gpu_count`。

## 主机指标

`host_info_exporter.py` 只读 Linux `/proc`、`/sys`，不依赖 `psutil` / `prometheus_client`：

- `node_host_info`、`node_system_info`（OS/内核/架构/CPU 型号/主板）
- `node_cpu_usage_*`、`node_memory_*`、`node_load_avg`、`node_filesystem_*`、`node_uptime_seconds`
- `node_disk_*_total`、`node_network_*_total`（按设备）
- `node_host_exporter_scrape_errors_total`

## 安装

在解压后的目录以 root 运行：

```bash
GPU_INFO_PORT=21001 HOST_INFO_PORT=21002 bash install.sh
```

即安装到 `/opt/gpu-info` 并创建两个 systemd 服务。只装主机指标：

```bash
HOST_INFO_PORT=21002 bash install-host.sh
```

验证：

```bash
systemctl status gpu-info-exporter host-info-exporter
curl -fsS http://127.0.0.1:21001/metrics | head
curl -fsS http://127.0.0.1:21002/metrics | head
```

不使用 systemd 时可直接运行：

```bash
python3 gpu_info_exporter.py     # :21001
python3 host_info_exporter.py    # :21002
python3 nvidia/nvidia_gpu_info.py --json   # 单厂商调试
```

## 配置

| 变量 | 默认值 | 说明 |
|---|---:|---|
| `GPU_INFO_INSTALL_DIR` | `/opt/gpu-info` | 安装目录 |
| `GPU_INFO_PORT` | `21001` | GPU exporter 端口 |
| `HOST_INFO_PORT` | `21002` | 主机 exporter 端口 |
| `GPU_INFO_INTERVAL` | `30` | GPU 采集周期（秒） |
| `HOST_INFO_INTERVAL` | `15` | 主机采集周期（秒） |
| `GPU_INFO_PYTHON` | 自动探测 | Python 解释器 |
| `ENABLE_DEVICE_ID` | `0` | 是否输出 GPU SN/UUID 等资产唯一标识 |
| `HOST_INFO_IP` / `HOST_IP` | 空 | 手动指定主机 IP 标签 |

## 隐私与资产标识

设备 SN、UUID、主板序列号属于资产可识别信息，**公开版默认不输出**：

- exporter 的 `gpu_info` 标签中 `gpu_sn` / `gpu_uuid` 默认为空；
- `main_server_monitor` 上报 JSON 时默认移除 `gpu_sn` / `gpu_uuid` / `unique_id`；
- 需要资产级定位时显式开启：`ENABLE_DEVICE_ID=1`，并确保只在内网/受控环境使用。

## 校验与打包

```bash
bash scripts/validate.sh    # 编译检查 + 各厂商解析器单元测试（使用脱敏 fixture）
bash scripts/build-tar.sh   # 生成 dist/gpu_info-<version>.tar.gz 与 sha256
```

`scripts/validate.sh` 覆盖了 NVIDIA、华为昇腾、寒武纪、清微、燧原、沐曦、AMD、海光等解析器的真实输出格式，包括进程表格式变化、空载、表头不匹配等边界情况。

## 说明

- 厂商 adapter 需要对应驱动与 SMI 工具；海光通过 sysfs 采集，不需要 `hy-smi`。
- 沐曦 C588（`MXC588`，128G）复用 `mx-smi` 两行表格解析，型号归一化为 `沐曦-C588-128G`。
- 进程指标依赖厂商 SMI 的进程表格式；工具升级后若格式变化，指标会暂时缺失而不是误报为 0。
- 本目录随根仓库的 OTel 配置一起维护；采集脚本能解析某厂商，不代表 `configs/` 中一定已有对应的归一化配置。
