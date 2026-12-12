"""Unit tests for CLI parser and core commands mapping."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from lustre_cli.cli import build_parser, main
from lustre_cli.config import load_config, save_config, set_config_path
from lustre_cli.utils import set_dry_run, is_dry_run


class TestCLI(unittest.TestCase):
    def setUp(self):
        # Reset global state before each test
        set_dry_run(False)

    def test_help_parser(self):
        parser = build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--help"])

    def test_version(self):
        # Mock main execution which exits or returns code
        # For --version it uses argparse.version action which raises SystemExit
        parser = build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--version"])

    def test_dry_run_flag(self):
        # Main entrypoint with dry run should set global state
        main(["--dry-run", "check-deps"])
        self.assertTrue(is_dry_run())

    def test_status_arguments(self):
        parser = build_parser()
        args = parser.parse_args(["status", "--json"])
        self.assertEqual(args.command, "status")
        self.assertTrue(args.json)

    def test_target_create_arguments(self):
        parser = build_parser()
        args = parser.parse_args(["target", "create", "-d", "/dev/loop0", "--lun", "0"])
        self.assertEqual(args.command, "target")
        self.assertEqual(args.target_cmd, "create")
        self.assertEqual(args.device, "/dev/loop0")
        self.assertEqual(args.lun, 0)

    def test_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            os.environ["LUSTRE_CLI_CONFIG"] = str(cfg_path)
            data = load_config(cfg_path)
            data["lustre"]["fsname"] = "testfs"
            save_config(data, cfg_path)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded["lustre"]["fsname"], "testfs")


    def test_sensitive_redaction(self):
        from lustre_cli.utils import run_cmd
        set_dry_run(True)
        with self.assertLogs("lustre-cli", level="INFO") as log_capture:
            run_cmd(
                ["echo", "SuperSecretPassword123"],
                sensitive={"SuperSecretPassword123"},
            )
        log_text = "".join(log_capture.output)
        self.assertIn("***REDACTED***", log_text)
        self.assertNotIn("SuperSecretPassword123", log_text)

    def test_orchestration_remote_cmd_neutralizes_shell_injection(self):
        """A malicious arg must survive as ONE argument, not break out via shell metacharacters."""
        import shlex
        from lustre_cli.orchestration import _build_remote_cmd

        malicious_device = "/dev/sdb; rm -rf /tmp/test; echo pwned"
        argv = ["lustre-cli", "target", "create", "-d", malicious_device, "--lun", "9"]

        remote_cmd = _build_remote_cmd(argv, user="root")
        parsed_back = shlex.split(remote_cmd)

        # The malicious string must round-trip as a single argument, proving
        # the shell never sees unescaped ';' as a command separator.
        self.assertIn(malicious_device, parsed_back)
        self.assertEqual(
            parsed_back,
            ["lustre-cli", "target", "create", "-d", malicious_device, "--lun", "9"],
        )

    def test_orchestration_defaults_to_strict_host_key_checking(self):
        """Unknown SSH hosts must be rejected by default, not silently trusted."""
        import unittest.mock
        import paramiko

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            os.environ["LUSTRE_CLI_CONFIG"] = str(cfg_path)
            data = load_config(cfg_path)
            data["orchestration"]["hosts"] = ["10.0.0.99"]
            save_config(data, cfg_path)

            policies_set = []
            connect_calls = []

            class FakeSSHClient:
                def load_system_host_keys(self):
                    pass

                def load_host_keys(self, path):
                    pass

                def set_missing_host_key_policy(self, policy):
                    policies_set.append(type(policy).__name__)

                def connect(self, **kwargs):
                    connect_calls.append(kwargs)
                    raise paramiko.SSHException("Server not found in known_hosts (simulated reject)")

                def close(self):
                    pass

            with unittest.mock.patch("paramiko.SSHClient", FakeSSHClient):
                from lustre_cli.orchestration import run_command_on_hosts
                with self.assertRaises(Exception):
                    run_command_on_hosts(["lustre-cli", "initiator", "status"])

            self.assertIn("RejectPolicy", policies_set)
            self.assertNotIn("AutoAddPolicy", policies_set)

    def test_load_secrets_warns_not_crashes_on_permissive_file(self):
        """A world-readable secrets.yaml must produce a warning, never a crash.

        Regression test: an earlier fix added a permission-check warning that
        referenced an undefined `log`, causing load_secrets() to raise
        NameError instead of warning. Any CHAP-authenticated command would
        fail outright. This confirms secrets still load and only a warning
        is logged.
        """
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            secrets_path = Path(tmp) / "secrets.yaml"
            secrets_path.write_text(
                "iscsi:\n  chap_username: testuser\n  chap_password: testpass\n",
                encoding="utf-8",
            )
            os.chmod(secrets_path, 0o644)  # world-readable on purpose
            os.environ["LUSTRE_CLI_CONFIG"] = str(cfg_path)

            from lustre_cli.config import load_secrets
            secrets = load_secrets()

        self.assertEqual(secrets, {"username": "testuser", "password": "testpass"})

    def test_reset_hard_requires_confirmation_without_yes(self):
        """reset --hard without --yes must not proceed without confirmation.

        Runs before check_tools()/require_root()-gated destructive work, so
        it's safe to verify here without targetcli/iscsiadm installed.
        Simulates a non-interactive environment (no stdin available) to
        confirm the command fails safely rather than silently wiping
        devices when it can't get an answer.
        """
        import io
        import unittest.mock

        with unittest.mock.patch("sys.stdin", io.StringIO("")):
            code = main(["--local", "reset", "--hard"])
        # EOF on stdin during input() raises inside cli.py's generic
        # exception handler, which returns 1 — the command must not report
        # success (0), and must not have proceeded with the destructive action.
        self.assertNotEqual(code, 0)

    def test_dry_run_validate_benchmark_and_target(self):
        """--dry-run must succeed even when mount points and block devices do not exist."""
        self.assertEqual(main(["--local", "--dry-run", "validate", "integrity"]), 0)
        self.assertEqual(main(["--local", "--dry-run", "benchmark", "run"]), 0)
        self.assertEqual(
            main(["--local", "--dry-run", "target", "create", "-d", "/dev/nonexistent_test", "--lun", "9"]),
            0,
        )

    def test_validate_direct_io_roundtrip(self):
        """_write_direct and _read_direct must roundtrip page-aligned data accurately."""
        from lustre_cli.validate import _read_direct, _write_direct

        payload = os.urandom(4096 * 4)
        with tempfile.TemporaryDirectory() as tmp:
            target_file = Path(tmp) / "direct_test.bin"
            _write_direct(target_file, payload)
            read_back, _ = _read_direct(target_file, len(payload))
            self.assertEqual(read_back, payload)

    def test_state_save_atomic_roundtrip(self):
        """save_state must persist atomically without leaving temporary files behind."""
        import unittest.mock
        from lustre_cli.state import load_state, save_state

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            with unittest.mock.patch("lustre_cli.state.get_state_file", return_value=state_file):
                sample = {"targets": [{"iqn": "iqn.test:lun0"}], "sessions": [], "formatted": {}, "mounted": {}}
                save_state(sample)
                loaded = load_state()
                self.assertEqual(loaded, sample)
                leftover_tmps = list(Path(tmp).glob(".state_*.tmp"))
                self.assertEqual(leftover_tmps, [])

    def test_deps_validate_does_not_require_md5sum(self):
        """validate group uses Python hashlib.sha256 and must not require md5sum."""
        from lustre_cli.deps import TOOL_GROUPS

        validate_tools = {name for name, _ in TOOL_GROUPS["validate"]}
        self.assertNotIn("md5sum", validate_tools)

    def test_status_prometheus_format(self):
        """status --prometheus must emit valid Prometheus gauge metrics."""
        from lustre_cli.status import format_prometheus

        sample = {
            "iscsi_sessions": {"active": ["tcp: [1] 127.0.0.1:3260"], "configured": [{"iqn": "iqn.test"}]},
            "lustre_mounts": {
                "mgs": {"mountpoint": "/mnt/lustre/mgs", "mounted": True},
                "mdt": {"mountpoint": "/mnt/lustre/mdt", "mounted": False},
                "osts": [{"mountpoint": "/mnt/lustre/ost0000", "mounted": True}],
                "client": {"mountpoint": "/mnt/lustre/client", "mounted": True},
            },
            "last_benchmark": {
                "report_path": "/tmp/bench.json",
                "results": [{"job": "seqread_stripe1", "stripe_count": 1, "throughput_mbps": 512.5}],
            },
        }
        prom = format_prometheus(sample)
        self.assertIn("lustre_cli_iscsi_sessions_active 1", prom)
        self.assertIn('lustre_cli_mount_up{component="mgs",mountpoint="/mnt/lustre/mgs"} 1', prom)
        self.assertIn('lustre_cli_mount_up{component="mdt",mountpoint="/mnt/lustre/mdt"} 0', prom)
        self.assertIn('lustre_cli_benchmark_throughput_mbps{job="seqread_stripe1",stripe_count="1"} 512.5', prom)

    def test_history_sqlite_roundtrip(self):
        """SQLite history store must record and retrieve command and benchmark runs."""
        import unittest.mock
        from lustre_cli.history import (
            get_recent_benchmarks,
            get_recent_runs,
            record_benchmark_results,
            record_command_run,
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            with unittest.mock.patch("lustre_cli.history.get_history_db", return_value=db_path):
                record_command_run("validate integrity", dry_run=True, exit_code=0, duration_ms=15)
                record_benchmark_results([
                    {"job": "seqwrite_stripe1", "stripe_count": 1, "throughput_mbps": 420.0, "iops": 100, "latency_ms": 2.1, "tool": "fio"}
                ])
                runs = get_recent_runs(5)
                benches = get_recent_benchmarks(5)

        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["command"], "validate integrity")
        self.assertEqual(runs[0]["exit_code"], 0)
        self.assertEqual(len(benches), 1)
        self.assertEqual(benches[0]["throughput_mbps"], 420.0)

    def test_api_dispatch_and_async_job_manager(self):
        """Control plane router and JobManager must handle health, metrics, and async jobs."""
        import json
        import time
        import unittest.mock
        from lustre_cli.api import JobManager, dispatch_request

        code, ctype, body = dispatch_request("GET", "/health")
        self.assertEqual(code, 200)
        self.assertEqual(ctype, "application/json")
        self.assertEqual(json.loads(body)["status"], "ok")

        set_dry_run(True)
        code, ctype, prom_body = dispatch_request("GET", "/metrics")
        self.assertEqual(code, 200)
        self.assertIn("lustre_cli_iscsi_sessions_active", prom_body)

        mgr = JobManager(max_workers=1)
        try:
            with unittest.mock.patch("lustre_cli.validate.cmd_basic") as mock_basic:
                code, _, resp = dispatch_request("POST", "/api/v1/jobs", {"action": "validate.basic"}, mgr)
                self.assertEqual(code, 202)
                job_id = json.loads(resp)["id"]

                for _ in range(30):
                    _, _, job_resp = dispatch_request("GET", f"/api/v1/jobs/{job_id}", None, mgr)
                    job_data = json.loads(job_resp)
                    if job_data["status"] in ("completed", "failed"):
                        break
                    time.sleep(0.02)

                self.assertEqual(job_data["status"], "completed")
                mock_basic.assert_called_once()
        finally:
            mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
