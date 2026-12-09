# Architecture

```text
vendor CLI/sysfs -> vendor adapter -> gpu_info_exporter.py -> :21001/metrics
/proc + /sys     -> host_info_exporter.py                  -> :21002/metrics
```

`main_server_monitor.py` owns hardware detection, adapter routing and optional
JSON reporting. `gpu_info_exporter.py` reuses those functions and exposes the
normalized Prometheus metrics.

- Root Python files are stable runtime entrypoints.
- Vendor directories contain one adapter per vendor or CLI family.
- `deploy/` owns installation and systemd lifecycle.
- `scripts/` owns validation and release packaging.
- `dist/` contains generated release artifacts only.

Vendor adapters must return a JSON list using the canonical fields documented
in the README. The host exporter intentionally uses only Python's standard
library and Linux `/proc` and `/sys` interfaces.
