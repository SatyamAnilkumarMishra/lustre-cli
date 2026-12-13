"""Unit tests for direct I/O buffer handling and fallback paths in validate.py."""

from __future__ import annotations

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lustre_cli.validate import _read_direct, _write_direct


class TestValidateDirectIO(unittest.TestCase):
    def test_direct_io_path_releases_memoryview_before_mmap_close(self):
        fake_direct = 1 << 30
        payload = os.urandom(4096 * 2)
        real_open = os.open
        real_read = os.read

        def fake_open(path, flags, *args):
            return real_open(path, flags & ~fake_direct, *args)

        def fake_readv(fd, buffers):
            data = real_read(fd, len(buffers[0]))
            buffers[0][: len(data)] = data
            return len(data)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "direct.bin"
            with (
                mock.patch.object(os, "O_DIRECT", fake_direct, create=True),
                mock.patch.object(os, "open", side_effect=fake_open),
                mock.patch.object(os, "readv", side_effect=fake_readv, create=True),
            ):
                wrote_direct = _write_direct(path, payload)
                read_back, read_direct = _read_direct(path, len(payload))

        self.assertTrue(wrote_direct)
        self.assertTrue(read_direct)
        self.assertEqual(read_back, payload)

    def test_falls_back_when_o_direct_rejected(self):
        fake_direct = 1 << 30
        payload = os.urandom(4096)
        real_open = os.open

        def reject_direct_open(path, flags, *args):
            if flags & fake_direct:
                raise OSError(errno.EINVAL, "Invalid argument")
            return real_open(path, flags, *args)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fallback.bin"
            with (
                mock.patch.object(os, "O_DIRECT", fake_direct, create=True),
                mock.patch.object(os, "open", side_effect=reject_direct_open),
            ):
                wrote_direct = _write_direct(path, payload)
                read_back, read_direct = _read_direct(path, len(payload))

        self.assertFalse(wrote_direct)
        self.assertFalse(read_direct)
        self.assertEqual(read_back, payload)

    def test_unaligned_payload_uses_buffered_fallback(self):
        fake_direct = 1 << 30
        payload = os.urandom(1234)
        open_flags: list[int] = []
        real_open = os.open

        def capture_open(path, flags, *args):
            open_flags.append(flags)
            return real_open(path, flags, *args)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unaligned.bin"
            with (
                mock.patch.object(os, "O_DIRECT", fake_direct, create=True),
                mock.patch.object(os, "open", side_effect=capture_open),
            ):
                wrote_direct = _write_direct(path, payload)
                read_back, read_direct = _read_direct(path, len(payload))

        self.assertFalse(wrote_direct)
        self.assertFalse(read_direct)
        self.assertEqual(read_back, payload)
        self.assertTrue(all((f & fake_direct) == 0 for f in open_flags))


if __name__ == "__main__":
    unittest.main()
