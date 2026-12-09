#!/usr/bin/env python3
"""Small, dependency-free Prometheus exporter for bare-metal host metrics."""

import os
import platform
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
try:
    from http.server import ThreadingHTTPServer as _THS
except ImportError:  # Python 3.6 及更早：ThreadingHTTPServer 是 3.7 才引入的
    from socketserver import ThreadingMixIn

    class _THS(ThreadingMixIn, HTTPServer):
        daemon_threads = True


ThreadingHTTPServer = _THS  # type: ignore[assignment]


PORT = int(os.environ.get("HOST_INFO_PORT", "21002"))
INTERVAL = max(5, int(os.environ.get("HOST_INFO_INTERVAL", "15")))
DMI_PATH = "/sys/class/dmi/id"


def read_text(path, default=""):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            return stream.read().strip()
    except OSError:
        return default


def label(value):
    return str(value or "").replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _usable_ip(value):
    """回环、空值、0.0.0.0 都不算有效的主机 IP。"""
    value = (value or "").strip()
    if not value or value.startswith("127.") or value == "0.0.0.0":
        return ""
    return value


def primary_ip():
    """取本机业务 IP，优先级：HOST_INFO_IP 环境变量 > 路由探测 > 主机名解析。

    回环地址一律视为无效：网络未就绪时 connect() 可能失败或返回 127.x，
    若把该值缓存进 ip 标签，进程生命周期内都不会再纠正。
    """
    forced = _usable_ip(os.environ.get("HOST_INFO_IP", "") or os.environ.get("HOST_IP", ""))
    if forced:
        return forced
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        got = _usable_ip(sock.getsockname()[0])
        if got:
            return got
    except OSError:
        pass
    finally:
        sock.close()
    try:
        return _usable_ip(socket.gethostbyname(socket.gethostname()))
    except OSError:
        return ""



def machine_type():
    product = (read_text(os.path.join(DMI_PATH, "product_name")) + " " +
               read_text(os.path.join(DMI_PATH, "sys_vendor"))).lower()
    keywords = ("kvm", "qemu", "vmware", "virtual", "openstack", "xen", "hyper-v")
    return "vm" if any(item in product for item in keywords) else "physical"


def os_release():
    values = {}
    for line in read_text("/etc/os-release").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value.strip().strip('"')
    return values.get("NAME", platform.system()), values.get("VERSION_ID", "")


def cpu_model():
    fallback = ""
    for line in read_text("/proc/cpuinfo").splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key in ("model name", "hardware") and value:
            return value.strip()
        if key == "processor" and value and not value.isdigit() and not fallback:
            fallback = value
    return fallback or platform.processor()


def cpu_times():
    fields = read_text("/proc/stat").splitlines()[0].split()[1:]
    values = [int(item) for item in fields]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def memory_values():
    values = {}
    for line in read_text("/proc/meminfo").splitlines():
        match = re.match(r"([^:]+):\s+(\d+)", line)
        if match:
            values[match.group(1)] = int(match.group(2)) * 1024
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", values.get("MemFree", 0))
    return total, available, max(0, total - available)


def disk_metrics():
    result = []
    valid = set(os.listdir("/sys/block")) if os.path.isdir("/sys/block") else set()
    for line in read_text("/proc/diskstats").splitlines():
        fields = line.split()
        if len(fields) < 14 or fields[2] not in valid:
            continue
        device = fields[2]
        if device.startswith(("loop", "ram", "fd", "sr")):
            continue
        sector_size_text = read_text("/sys/block/%s/queue/hw_sector_size" % device, "512")
        try:
            sector_size = int(sector_size_text)
        except ValueError:
            sector_size = 512
        result.append({
            "device": device,
            "reads": int(fields[3]),
            "read_bytes": int(fields[5]) * sector_size,
            "writes": int(fields[7]),
            "written_bytes": int(fields[9]) * sector_size,
            "io_seconds": int(fields[12]) / 1000.0,
        })
    return result


def network_metrics():
    result = []
    for line in read_text("/proc/net/dev").splitlines()[2:]:
        if ":" not in line:
            continue
        device, payload = line.split(":", 1)
        device = device.strip()
        if device == "lo":
            continue
        fields = payload.split()
        if len(fields) < 16:
            continue
        result.append({
            "device": device,
            "rx_bytes": int(fields[0]),
            "rx_packets": int(fields[1]),
            "rx_errors": int(fields[2]),
            "rx_dropped": int(fields[3]),
            "tx_bytes": int(fields[8]),
            "tx_packets": int(fields[9]),
            "tx_errors": int(fields[10]),
            "tx_dropped": int(fields[11]),
        })
    return result


class Collector:
    def __init__(self):
        self.hostname = socket.gethostname()
        self.ip = primary_ip()
        self.machine_type = machine_type()
        self.board_manufacturer = read_text(os.path.join(DMI_PATH, "board_vendor"))
        self.board_serial = read_text(os.path.join(DMI_PATH, "board_serial"))
        self.os_name, self.os_version = os_release()
        self.os_type = platform.system()
        self.kernel_version = platform.release()
        self.architecture = platform.machine()
        self.cpu_model = cpu_model()
        self.previous_cpu = cpu_times()
        self.snapshot = ""
        self.errors = 0
        self.lock = threading.Lock()

    @property
    def common(self):
        return 'hostname="%s",ip="%s",machine_type="%s"' % (
            label(self.hostname), label(self.ip), label(self.machine_type))

    def collect(self):
        try:
            if not self.ip or self.ip.startswith("127."):
                # 启动瞬间网络可能未就绪，取到过回环地址；每轮采集自愈重取一次
                self.ip = primary_ip()
            current_cpu = cpu_times()
            total_delta = current_cpu[0] - self.previous_cpu[0]
            idle_delta = current_cpu[1] - self.previous_cpu[1]
            self.previous_cpu = current_cpu
            cpu_ratio = (total_delta - idle_delta) / total_delta if total_delta > 0 else 0.0

            mem_total, mem_available, mem_used = memory_values()
            mem_ratio = mem_used / mem_total if mem_total else 0.0
            load1, load5, load15 = os.getloadavg()
            stat = os.statvfs("/")
            fs_total = stat.f_blocks * stat.f_frsize
            fs_available = stat.f_bavail * stat.f_frsize
            fs_used = max(0, fs_total - fs_available)
            fs_ratio = fs_used / fs_total if fs_total else 0.0
            uptime = float(read_text("/proc/uptime", "0").split()[0])
            boot_time = time.time() - uptime

            metric_lines = [
                '# HELP node_host_info Static host identity information.',
                '# TYPE node_host_info gauge',
                'node_host_info{%s,board_manufacturer="%s",board_serial="%s"} 1' % (
                    self.common, label(self.board_manufacturer), label(self.board_serial)),
                '# HELP node_system_info Static operating system, kernel, architecture and CPU information.',
                '# TYPE node_system_info gauge',
                'node_system_info{%s,os_type="%s",os_name="%s",os_version="%s",kernel_version="%s",architecture="%s",cpu_model="%s"} 1' % (
                    self.common, label(self.os_type), label(self.os_name), label(self.os_version),
                    label(self.kernel_version), label(self.architecture), label(self.cpu_model)),
                '# HELP node_cpu_usage_ratio Host CPU utilization ratio from 0 to 1.',
                '# TYPE node_cpu_usage_ratio gauge',
                'node_cpu_usage_ratio{%s} %.12g' % (self.common, cpu_ratio),
                '# HELP node_cpu_usage_percent Host CPU utilization percentage.',
                '# TYPE node_cpu_usage_percent gauge',
                'node_cpu_usage_percent{%s} %.12g' % (self.common, cpu_ratio * 100),
                '# HELP node_memory_total_bytes Host physical memory in bytes.',
                '# TYPE node_memory_total_bytes gauge',
                'node_memory_total_bytes{%s} %d' % (self.common, mem_total),
                '# HELP node_memory_available_bytes Host available memory in bytes.',
                '# TYPE node_memory_available_bytes gauge',
                'node_memory_available_bytes{%s} %d' % (self.common, mem_available),
                '# HELP node_memory_used_bytes Host used memory in bytes.',
                '# TYPE node_memory_used_bytes gauge',
                'node_memory_used_bytes{%s} %d' % (self.common, mem_used),
                '# HELP node_memory_usage_ratio Host memory utilization ratio from 0 to 1.',
                '# TYPE node_memory_usage_ratio gauge',
                'node_memory_usage_ratio{%s} %.12g' % (self.common, mem_ratio),
                '# HELP node_memory_usage_percent Host memory utilization percentage.',
                '# TYPE node_memory_usage_percent gauge',
                'node_memory_usage_percent{%s} %.12g' % (self.common, mem_ratio * 100),
                '# HELP node_load_avg Host load average.',
                '# TYPE node_load_avg gauge',
                'node_load_avg{%s,period="1m"} %.12g' % (self.common, load1),
                'node_load_avg{%s,period="5m"} %.12g' % (self.common, load5),
                'node_load_avg{%s,period="15m"} %.12g' % (self.common, load15),
                '# HELP node_filesystem_total_bytes Root filesystem size in bytes.',
                '# TYPE node_filesystem_total_bytes gauge',
                'node_filesystem_total_bytes{%s,mountpoint="/"} %d' % (self.common, fs_total),
                '# HELP node_filesystem_available_bytes Root filesystem available bytes.',
                '# TYPE node_filesystem_available_bytes gauge',
                'node_filesystem_available_bytes{%s,mountpoint="/"} %d' % (self.common, fs_available),
                '# HELP node_filesystem_used_bytes Root filesystem used bytes.',
                '# TYPE node_filesystem_used_bytes gauge',
                'node_filesystem_used_bytes{%s,mountpoint="/"} %d' % (self.common, fs_used),
                '# HELP node_filesystem_usage_ratio Root filesystem utilization ratio from 0 to 1.',
                '# TYPE node_filesystem_usage_ratio gauge',
                'node_filesystem_usage_ratio{%s,mountpoint="/"} %.12g' % (self.common, fs_ratio),
                '# HELP node_uptime_seconds Seconds since host boot.',
                '# TYPE node_uptime_seconds gauge',
                'node_uptime_seconds{%s} %.3f' % (self.common, uptime),
                '# HELP node_boot_time_seconds Unix timestamp of host boot.',
                '# TYPE node_boot_time_seconds gauge',
                'node_boot_time_seconds{%s} %.3f' % (self.common, boot_time),
            ]

            disk_defs = (
                ("node_disk_reads_completed_total", "reads"),
                ("node_disk_read_bytes_total", "read_bytes"),
                ("node_disk_writes_completed_total", "writes"),
                ("node_disk_written_bytes_total", "written_bytes"),
                ("node_disk_io_time_seconds_total", "io_seconds"),
            )
            for metric, key in disk_defs:
                metric_lines.extend(("# TYPE %s counter" % metric,))
                for item in disk_metrics():
                    metric_lines.append('%s{%s,device="%s"} %.12g' % (
                        metric, self.common, label(item["device"]), item[key]))

            network_defs = (
                ("node_network_receive_bytes_total", "rx_bytes"),
                ("node_network_receive_packets_total", "rx_packets"),
                ("node_network_receive_errors_total", "rx_errors"),
                ("node_network_receive_drop_total", "rx_dropped"),
                ("node_network_transmit_bytes_total", "tx_bytes"),
                ("node_network_transmit_packets_total", "tx_packets"),
                ("node_network_transmit_errors_total", "tx_errors"),
                ("node_network_transmit_drop_total", "tx_dropped"),
            )
            network = network_metrics()
            for metric, key in network_defs:
                metric_lines.extend(("# TYPE %s counter" % metric,))
                for item in network:
                    metric_lines.append('%s{%s,device="%s"} %d' % (
                        metric, self.common, label(item["device"]), item[key]))

            metric_lines.extend((
                '# HELP node_host_exporter_scrape_errors_total Host collection errors.',
                '# TYPE node_host_exporter_scrape_errors_total counter',
                'node_host_exporter_scrape_errors_total{%s} %d' % (self.common, self.errors),
            ))
            rendered = "\n".join(metric_lines) + "\n"
            with self.lock:
                self.snapshot = rendered
        except Exception:
            self.errors += 1

    def render(self):
        with self.lock:
            return self.snapshot

    def loop(self):
        while True:
            time.sleep(INTERVAL)
            self.collect()


COLLECTOR = Collector()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.rstrip("/") == "/metrics":
            body = COLLECTOR.render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.rstrip("/") in ("", "/healthz", "/-/healthy"):
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):
        return


def main():
    COLLECTOR.collect()
    threading.Thread(target=COLLECTOR.loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("host_info exporter listening on 0.0.0.0:%d/metrics" % PORT, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
