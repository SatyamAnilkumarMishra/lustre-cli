# Architecture: iSCSI + Lustre Control Plane

## Overview

`lustre-cli` is a modular Linux storage automation CLI and REST control plane that chains two storage layers:

1. **iSCSI SAN Layer** -- presents remote block devices (LUNs) over TCP/IP (`targetcli` + `open-iscsi`).
2. **Lustre Parallel Filesystem Layer** -- formats those block devices as MGS, MDT, and OST targets and mounts a unified parallel namespace over LNet.

```
+-------------------- STORAGE SERVER --------------------+
|  /dev/sdb, /dev/sdc, ...  (local disks or loopbacks)   |
|           |                                            |
|           v                                            |
|  targetcli: backstore -> iSCSI target (IQN) -> portal  |
|           |                              :3260/tcp     |
+-----------|--------------------------------------------+
            |  iSCSI protocol (optional CHAP auth)
            v
+-------------------- LUSTRE CLIENT / OSS NODE ----------+
|  iscsiadm: discovery -> login -> /dev/sdX (SCSI disks) |
|           |                                            |
|           v                                            |
|  mkfs.lustre:  MGS | MDT | OST0 | OST1 | ...           |
|           |                                            |
|           v                                            |
|  mount.lustre + LNet (tcp) -> /mnt/lustre/client       |
+--------------------------------------------------------+
```

## Control Plane & Execution Flow

1. **CLI Entry (`cli.py`)** parses subcommands, configures logging/dry-run/config overrides, and records command execution metadata in SQLite (`history.py`).
2. **Multi-Node Orchestration (`orchestration.py`)** intercepts cluster-wide commands (`deploy`, `initiator`, `teardown`, `reset`, `validate`, `benchmark`) when `orchestration.hosts` is configured and `--local` is not passed. Commands are `shlex`-quoted and executed over Paramiko SSH with `RejectPolicy` enabled by default.
3. **Subprocess Seam (`utils.py`)** executes system tools (`targetcli`, `iscsiadm`, `mkfs.lustre`, `mount.lustre`, `lctl`, `lfs`, `lnetctl`, `fio`, `wipefs`) without a shell (`subprocess.run(list(args))`), with default `120s` timeouts and secret redaction.
4. **REST Control Plane (`api.py`)** exposes `JobManager` (thread-safe `ThreadPoolExecutor` async jobs) and HTTP endpoints (`/health`, `/metrics`, `/api/v1/status`, `/api/v1/history`, `/api/v1/jobs`) via FastAPI/Uvicorn when installed or Python's built-in `ThreadingHTTPServer`.

## Direct I/O & Data Integrity (`validate.py`)

To avoid false-positive integrity checks served from the Linux OS page cache:
- `validate integrity` allocates 4096-byte page-aligned `mmap.mmap` buffers and writes/reads with `os.O_DIRECT`.
- Before reading back, `os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)` evicts cached pages.
- `memoryview` slices are closed via context managers before `mmap.close()` to prevent `BufferError`.
- When a filesystem rejects `O_DIRECT` or a payload is not 4096-byte aligned, the helpers fall back to buffered I/O with `os.fsync()`.

## Persistence & Observability

| Store / Endpoint | Module | Purpose |
|------------------|--------|---------|
| `/etc/lustre-cli/config.yaml` | `config.py` | Cluster topology, mount points, LNet, orchestration hosts |
| `/etc/lustre-cli/secrets.yaml` | `config.py` | iSCSI CHAP credentials (checked for `chmod 600`) |
| `/var/lib/lustre-cli/state.json` | `state.py` | Crash-safe atomic state (`NamedTemporaryFile` + `fsync` + `os.replace`) |
| `/var/lib/lustre-cli/history.db` | `history.py` | SQLite tables `command_runs` and `benchmark_runs` |
| `status --json` / `--prometheus` | `status.py` | Live iSCSI session, Lustre mount, disk, and benchmark gauges |
| `serve --port 8080` | `api.py` | Async job runner and Prometheus `/metrics` endpoint |

## Module Map

| Module | Responsibility |
|--------|----------------|
| `target.py` | iSCSI target/backstore creation, CHAP ACLs, listing, deletion |
| `initiator.py` | Portal discovery, CHAP login, session-to-device resolution, logout |
| `deploy.py` | Kernel module loading, LNet setup, `mkfs.lustre` formatting with rollback, mounting |
| `validate.py` | Basic I/O, Lustre striping (`lfs setstripe`/`getstripe`), Direct I/O SHA-256 integrity |
| `benchmark.py` | Multi-stripe `fio` (with `dd` fallback) throughput/IOPS/latency profiling |
| `fault.py` | Simulated OST unmount, bad MGS config, and network drop with remediation keys |
| `teardown.py` | Ordered unmount, iSCSI logout, device signature wipe (`wipefs`), hard reset |
| `deps.py` | Per-command binary dependency verification |
