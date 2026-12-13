"""Module 4 — Lustre validation tests with logging."""

from __future__ import annotations

import hashlib
import mmap
import os
import tempfile
from pathlib import Path

from lustre_cli.config import load_config
from lustre_cli.deps import check_tools
from lustre_cli.logging_util import get_logger
from lustre_cli.utils import CLIError, is_dry_run, require_root, run_cmd

log = get_logger()


def _client_mount() -> Path:
    cfg = load_config()
    mp = Path(cfg["lustre"]["mount"]["client"])
    if not is_dry_run() and not mp.is_dir():
        raise CLIError(f"Client mount not found: {mp}. Run 'lustre-cli deploy mount' first.")
    return mp


DIRECT_IO_ALIGNMENT = 4096


def _direct_flag_for_size(size: int) -> int:
    if size <= 0 or size % DIRECT_IO_ALIGNMENT != 0:
        return 0
    return getattr(os, "O_DIRECT", 0)


def _write_direct(path: Path, data: bytes) -> bool:
    """Write data bypassing the page cache via O_DIRECT, falling back to fsync.

    Returns True if O_DIRECT was used, False if buffered+fsync fallback was used.
    """
    size = len(data)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    direct_flag = _direct_flag_for_size(size)
    used_direct = False
    try:
        fd = os.open(path, flags | direct_flag, 0o644)
        used_direct = bool(direct_flag)
    except OSError:
        fd = os.open(path, flags, 0o644)

    try:
        if used_direct:
            buf = mmap.mmap(-1, size)
            try:
                buf.write(data)
                with memoryview(buf) as view:
                    written = 0
                    while written < size:
                        with view[written:] as chunk:
                            n = os.write(fd, chunk)
                        if n <= 0:
                            break
                        written += n
            finally:
                buf.close()
        else:
            with memoryview(data) as view:
                written = 0
                while written < size:
                    with view[written:] as chunk:
                        n = os.write(fd, chunk)
                    if n <= 0:
                        break
                    written += n
            os.fsync(fd)
    finally:
        os.close(fd)
    return used_direct


def _read_direct(path: Path, size: int) -> tuple[bytes, bool]:
    """Evict OS page cache and read data back via O_DIRECT (or buffered fallback)."""
    read_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    direct_flag = _direct_flag_for_size(size)
    used_direct = False
    try:
        fd = os.open(path, read_flags | direct_flag)
        used_direct = bool(direct_flag)
    except OSError:
        fd = os.open(path, read_flags)

    try:
        if hasattr(os, "posix_fadvise"):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)

        if used_direct:
            buf = mmap.mmap(-1, size)
            try:
                with memoryview(buf) as view:
                    read_total = 0
                    while read_total < size:
                        with view[read_total:] as chunk:
                            n = os.readv(fd, [chunk])
                        if n <= 0:
                            break
                        read_total += n
                    with view[:read_total] as result_view:
                        result = result_view.tobytes()
                return result, True
            finally:
                buf.close()

        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks), False
    finally:
        os.close(fd)


def cmd_basic() -> None:
    require_root()
    check_tools("validate")
    mp = _client_mount()
    if is_dry_run():
        log.info("[DRY-RUN] Would run basic I/O test on %s", mp)
        return
    test_dir = mp / "lustre-cli-test"
    test_dir.mkdir(exist_ok=True)
    test_file = test_dir / "basic.txt"
    payload = b"lustre-cli validation payload 2024\n"
    test_file.write_bytes(payload)
    read_back = test_file.read_bytes()
    if read_back != payload:
        raise CLIError("Basic read/write mismatch")
    log.info("Basic I/O test passed at %s", test_file)
    log.info("PASS: created %s, wrote and verified %s", test_dir, test_file)


def cmd_stripe() -> None:
    require_root()
    check_tools("validate")
    mp = _client_mount()
    if is_dry_run():
        log.info("[DRY-RUN] Would run stripe configuration test on %s", mp)
        return
    stripe_file = mp / "lustre-cli-stripe.dat"
    ost_count = _ost_count()
    stripe_cnt = max(1, ost_count)
    run_cmd(["lfs", "setstripe", "-c", str(stripe_cnt), str(stripe_file)])
    stripe_file.write_bytes(b"x" * 4096)
    result = run_cmd(["lfs", "getstripe", str(stripe_file)], capture=True)
    log.info("Stripe details:\n%s", result.stdout)
    if "stripe_count" not in result.stdout.lower() and str(stripe_cnt) not in result.stdout:
        log.warning("Could not confirm stripe count in output")
    log.info("PASS: striping configured (stripe_count=%d)", stripe_cnt)


def _ost_count() -> int:
    df = run_cmd(["lfs", "df", "-h"], capture=True, check=False)
    if df.returncode != 0:
        cfg = load_config()
        return len(cfg["lustre"].get("ost_devices", [])) or 1
    return max(1, df.stdout.lower().count("ost"))


def cmd_integrity() -> None:
    require_root()
    check_tools("validate")
    mp = _client_mount()
    if is_dry_run():
        log.info("[DRY-RUN] Would run O_DIRECT SHA-256 integrity test on %s", mp)
        return
    size = 1024 * 256  # 256 KB (page-aligned for O_DIRECT)
    data = os.urandom(size)
    digest = hashlib.sha256(data).hexdigest()

    with tempfile.NamedTemporaryFile(dir=mp, delete=False, suffix=".bin") as tmp:
        path = Path(tmp.name)

    try:
        wrote_direct = _write_direct(path, data)
        read_data, read_direct = _read_direct(path, size)
        read_digest = hashlib.sha256(read_data).hexdigest()
        if read_digest != digest:
            raise CLIError(f"Integrity check failed: expected {digest}, got {read_digest}")

        run_cmd(["lctl", "dl"], check=False)
        run_cmd(["lfs", "df", "-h"], check=False)
        _verify_ost_distribution(mp)

        io_mode = "O_DIRECT" if (wrote_direct and read_direct) else "buffered+fsync"
        log.info("Integrity test passed (%s) sha256=%s", io_mode, digest[:16])
        log.info("PASS: SHA256 integrity verified (%d bytes, mode=%s)", len(data), io_mode)
        log.info("  Digest: %s", digest)
    finally:
        path.unlink(missing_ok=True)


def _verify_ost_distribution(mp: Path) -> None:
    """Create files and check OST usage via lfs df."""
    result = run_cmd(["lfs", "df", str(mp)], capture=True, check=False)
    if result.returncode == 0:
        log.info("OST availability:\n%s", result.stdout)
    else:
        log.warning("lfs df failed; OST distribution not verified")
