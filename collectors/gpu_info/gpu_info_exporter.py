#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Expose the normalized gpu_info collectors as Prometheus metrics."""

import math
import os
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

from gpu_model_mapping import add_standard_metric_names
from main_server_monitor import (
    CONFIG,
    collect_gpu,
    detect_gpu_vendor,
    get_primary_ip,
    load_env_conf,
)


PORT = int(os.environ.get("GPU_INFO_PORT", "21001"))
COLLECT_INTERVAL = max(5, int(os.environ.get("GPU_INFO_INTERVAL", "30")))
# 公开版默认关闭资产唯一标识（SN/UUID），需要资产级定位时显式开启。
ENABLE_DEVICE_ID = os.environ.get("ENABLE_DEVICE_ID", "0").strip().lower() in ("1", "true", "yes", "on")


def escape_label(value):
    return str(value or "").replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else 0.0
    except (TypeError, ValueError):
        return 0.0


class Collector:
    def __init__(self):
        load_env_conf()
        # The installer copies this project to /opt/gpu-info.  Always resolve
        # vendor adapters relative to the running copy, not a source path that
        # may remain in env.conf from the build host.
        CONFIG["GPU_INFO_DIR"] = os.path.dirname(os.path.abspath(__file__))
        self.vendor, self.script = detect_gpu_vendor()
        self.hostname = socket.gethostname()
        self.ip = get_primary_ip()
        self.gpus = []
        self.error = ""
        self.last_success = 0.0
        self.duration = 0.0
        self.lock = threading.Lock()

    def collect(self):
        started = time.time()
        # 启动瞬间网络可能未就绪，回环/空 IP 不作为有效标签，每轮重取一次。
        if not self.ip or self.ip.startswith("127."):
            self.ip = get_primary_ip()
        # Vendor detection can fail when the service starts before the driver
        # or the vendor CLI is ready (e.g. right after a reboot).  Re-detect on
        # every cycle while nothing is detected, otherwise the process would
        # cache vendor=None for its whole lifetime and never report GPUs.
        if not self.vendor or not self.script:
            self.vendor, self.script = detect_gpu_vendor()
        if not self.vendor or not self.script:
            error = "unsupported or undetected GPU vendor"
            gpus = []
        else:
            gpus, error = collect_gpu(self.vendor, self.script)
            normalized = []
            for gpu in gpus or []:
                # Current vendor adapters already provide canonical fields.
                # Only normalize legacy-only records to avoid overwriting a
                # canonical value when the corresponding legacy key is absent.
                if "gpu_utilization_ratio" not in gpu or "gpu_memory_total_bytes" not in gpu:
                    gpu = add_standard_metric_names(gpu)
                normalized.append(gpu)
            gpus = normalized
            if not error and not gpus:
                error = "collector returned no GPU"
        with self.lock:
            self.duration = time.time() - started
            self.error = error or ""
            if not error:
                self.gpus = gpus
                self.last_success = time.time()

    def loop(self):
        while True:
            time.sleep(COLLECT_INTERVAL)
            self.collect()

    def render(self):
        with self.lock:
            gpus = list(self.gpus)
            error = self.error
            last_success = self.last_success
            duration = self.duration

        lines = [
            "# HELP gpu_exporter_up Whether the latest GPU collection succeeded.",
            "# TYPE gpu_exporter_up gauge",
            "gpu_exporter_up %d" % (0 if error else 1),
            "# HELP gpu_exporter_last_success_timestamp_seconds Unix timestamp of the last successful collection.",
            "# TYPE gpu_exporter_last_success_timestamp_seconds gauge",
            "gpu_exporter_last_success_timestamp_seconds %.3f" % last_success,
            "# HELP gpu_exporter_scrape_duration_seconds Duration of the latest vendor collection.",
            "# TYPE gpu_exporter_scrape_duration_seconds gauge",
            "gpu_exporter_scrape_duration_seconds %.6f" % duration,
            "# HELP gpu_count Number of GPUs detected on this host.",
            "# TYPE gpu_count gauge",
            "gpu_count %d" % len(gpus),
        ]

        definitions = (
            ("gpu_utilization_ratio", "GPU utilization ratio from 0 to 1."),
            ("gpu_memory_usage_ratio", "GPU memory utilization ratio from 0 to 1."),
            ("gpu_memory_total_bytes", "Total GPU memory in bytes."),
            ("gpu_memory_used_bytes", "Used GPU memory in bytes."),
            ("gpu_memory_free_bytes", "Free GPU memory in bytes."),
            ("gpu_power_usage_watts", "GPU power usage in watts."),
            ("gpu_temperature", "GPU temperature in degrees Celsius."),
            ("gpu_process_occupied", "1 when the GPU has at least one compute process."),
            ("gpu_process_count", "Number of compute processes on the GPU."),
        )
        for metric, help_text in definitions:
            lines.extend(("# HELP %s %s" % (metric, help_text), "# TYPE %s gauge" % metric))

        lines.extend(("# HELP gpu_info Static GPU identity information.", "# TYPE gpu_info gauge"))
        for position, gpu in enumerate(gpus):
            gpu_id = gpu.get("index", gpu.get("gpu_id", gpu.get("dev_id", position)))
            common = {
                "gpu_id": gpu_id,
                "gpu_type": gpu.get("gpu_type", ""),
                "gpu_vendor": self.vendor or "",
                "hostname": self.hostname,
                "ip": self.ip,
            }
            labels = ",".join('%s="%s"' % (key, escape_label(value)) for key, value in common.items())
            gpu_uuid = gpu.get("gpu_uuid") if ENABLE_DEVICE_ID else ""
            gpu_sn = gpu.get("gpu_sn") if ENABLE_DEVICE_ID else ""
            lines.append('gpu_info{%s,gpu_uuid="%s",gpu_sn="%s"} 1' % (
                labels, escape_label(gpu_uuid), escape_label(gpu_sn)))
            for metric, _ in definitions:
                if metric == "gpu_power_usage_watts" and not gpu.get("gpu_power_metrics_available", True):
                    continue
                if metric == "gpu_temperature" and not gpu.get("gpu_temperature_metrics_available", True):
                    continue
                # Vendor without a process query leaves the field unset: emit nothing
                # rather than 0, so "unknown" never reads as "idle".
                if metric in ("gpu_process_occupied", "gpu_process_count") and gpu.get("gpu_process_occupied") is None:
                    continue
                lines.append("%s{%s} %.12g" % (metric, labels, number(gpu.get(metric))))
        return "\n".join(lines) + "\n"


COLLECTOR = None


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
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):
        return


def main():
    global COLLECTOR
    COLLECTOR = Collector()
    COLLECTOR.collect()
    worker = threading.Thread(target=COLLECTOR.loop, name="gpu-collector", daemon=True)
    worker.start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("gpu_info exporter listening on 0.0.0.0:%d/metrics vendor=%s" % (PORT, COLLECTOR.vendor), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
