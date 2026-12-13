"""Unit tests verifying external command construction without root or hardware."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lustre_cli import benchmark, deploy, fault, history, initiator, state, status, target, teardown
from lustre_cli.utils import CLIError, set_dry_run


class CommandRecorder:
    def __init__(self, responses: dict[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.responses = responses or {}

    def __call__(self, args, **kwargs):
        cmd = list(args)
        self.calls.append((cmd, kwargs))
        key = tuple(cmd)
        if key in self.responses:
            return self.responses[key]
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    @property
    def commands(self) -> list[list[str]]:
        return [c for c, _ in self.calls]


class TestCommandConstruction(unittest.TestCase):
    def setUp(self) -> None:
        set_dry_run(False)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.cfg_path = self.tmp_dir / "config.yaml"
        self.state_path = self.tmp_dir / "state.json"
        self.history_path = self.tmp_dir / "history.db"
        self.recorder = CommandRecorder()

        self._patches = [
            mock.patch("lustre_cli.utils.subprocess.run", side_effect=self.recorder),
            mock.patch("lustre_cli.utils.shutil.which", return_value="/usr/sbin/mock"),
            mock.patch("lustre_cli.config.config_path", return_value=self.cfg_path),
            mock.patch("lustre_cli.state.get_state_file", return_value=self.state_path),
            mock.patch("lustre_cli.history.get_history_db", return_value=self.history_path),
            mock.patch("lustre_cli.target.require_root"),
            mock.patch("lustre_cli.initiator.require_root"),
            mock.patch("lustre_cli.deploy.require_root"),
            mock.patch("lustre_cli.benchmark.require_root"),
            mock.patch("lustre_cli.fault.require_root"),
            mock.patch("lustre_cli.teardown.require_root"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_target_create_and_delete_commands(self) -> None:
        dev = self.tmp_dir / "disk0.img"
        dev.write_bytes(b"")
        target.cmd_create(str(dev), lun=0, portal_ip="10.0.0.1", portal_port=3260, backstore_type="block")

        self.assertEqual(self.recorder.commands, [["targetcli"]])
        stdin_text = self.recorder.calls[0][1]["input"]
        lines = stdin_text.strip().splitlines()
        self.assertEqual(lines[0], f"/backstores/block create name=bs_lun0 {dev}")
        self.assertEqual(lines[1], "/iscsi create iqn.2024-05.com.lustre-cli:lun0")
        self.assertEqual(lines[2], "/iscsi/iqn.2024-05.com.lustre-cli:lun0/tpg1/luns create /backstores/block/bs_lun0")
        self.assertEqual(lines[3], "/iscsi/iqn.2024-05.com.lustre-cli:lun0/tpg1/portals/10.0.0.1:3260 create 10.0.0.1 3260")
        self.assertEqual(lines[-1], "saveconfig")

        self.recorder.calls.clear()
        target.cmd_delete(iqn="iqn.2024-05.com.lustre-cli:lun0")
        self.assertEqual(self.recorder.commands, [["targetcli"]])
        delete_lines = self.recorder.calls[0][1]["input"].strip().splitlines()
        self.assertEqual(
            delete_lines,
            [
                "/iscsi/iqn.2024-05.com.lustre-cli:lun0 delete",
                "/backstores/block delete bs_lun0",
                "saveconfig",
            ],
        )

    def test_target_create_nonzero_raises(self) -> None:
        dev = self.tmp_dir / "disk_fail.img"
        dev.write_bytes(b"")
        self.recorder.responses[("targetcli",)] = subprocess.CompletedProcess(
            args=["targetcli"], returncode=1, stdout="", stderr="boom"
        )
        with self.assertRaises(CLIError):
            target.cmd_create(str(dev), lun=1)

    def test_initiator_discover_login_logout_order(self) -> None:
        initiator.cmd_discover("10.0.0.1", 3260)
        self.assertEqual(
            self.recorder.commands,
            [["iscsiadm", "-m", "discovery", "-t", "sendtargets", "-p", "10.0.0.1:3260"]],
        )
        self.assertEqual(self.recorder.calls[0][1]["timeout"], 30)

        self.recorder.calls.clear()
        self.recorder.responses[("iscsiadm", "-m", "session")] = subprocess.CompletedProcess(
            args=["iscsiadm", "-m", "session"], returncode=21, stdout="", stderr="no active sessions"
        )
        initiator.cmd_login("10.0.0.1", "iqn.2024-05.com.lustre-cli:lun0", 3260)
        self.assertEqual(
            self.recorder.commands[:4],
            [
                ["iscsiadm", "-m", "session"],
                ["iscsiadm", "-m", "node", "-o", "new", "-T", "iqn.2024-05.com.lustre-cli:lun0", "-p", "10.0.0.1:3260"],
                ["iscsiadm", "-m", "node", "-T", "iqn.2024-05.com.lustre-cli:lun0", "-p", "10.0.0.1:3260", "--login"],
                ["iscsiadm", "-m", "node", "-T", "iqn.2024-05.com.lustre-cli:lun0", "-p", "10.0.0.1:3260", "-o", "update", "-n", "node.startup", "-v", "automatic"],
            ],
        )
        self.assertEqual(self.recorder.calls[2][1]["timeout"], 30)

        self.recorder.calls.clear()
        initiator.cmd_logout("10.0.0.1", "iqn.2024-05.com.lustre-cli:lun0", 3260)
        self.assertEqual(
            self.recorder.commands,
            [["iscsiadm", "-m", "node", "-T", "iqn.2024-05.com.lustre-cli:lun0", "-p", "10.0.0.1:3260", "--logout"]],
        )
        self.assertEqual(self.recorder.calls[0][1]["timeout"], 30)

    def test_deploy_format_order_and_rollback_on_failure(self) -> None:
        mgs = self.tmp_dir / "mgs"
        mdt = self.tmp_dir / "mdt"
        ost = self.tmp_dir / "ost0"
        for p in (mgs, mdt, ost):
            p.write_bytes(b"")

        deploy.cmd_format(
            mgs_device=str(mgs),
            mdt_device=str(mdt),
            ost_devices=[str(ost)],
            mgsnode="10.0.0.1@tcp",
            fsname="testfs",
            force=True,
            yes=True,
        )
        self.assertEqual(
            self.recorder.commands,
            [
                ["modprobe", "libcfs"],
                ["modprobe", "lnet"],
                ["modprobe", "lustre"],
                ["lnetctl", "net", "del", "--net", "tcp"],
                ["lnetctl", "lnet", "configure", "--all"],
                ["lnetctl", "lnet", "up"],
                ["mkfs.lustre", "--mgs", "--fsname=testfs", "--reformat", "--force", str(mgs)],
                ["mkfs.lustre", "--mdt", "--mgsnode=10.0.0.1@tcp", "--fsname=testfs", "--index=0", "--reformat", "--force", str(mdt)],
                ["mkfs.lustre", "--ost", "--mgsnode=10.0.0.1@tcp", "--fsname=testfs", "--index=0", "--reformat", "--force", str(ost)],
            ],
        )

        self.recorder.calls.clear()
        fail_cmd = ("mkfs.lustre", "--mdt", "--mgsnode=10.0.0.1@tcp", "--fsname=testfs", "--index=0", "--reformat", "--force", str(mdt))
        self.recorder.responses[fail_cmd] = subprocess.CompletedProcess(
            args=list(fail_cmd), returncode=1, stdout="", stderr="mkfs failed"
        )
        with self.assertRaises(CLIError):
            deploy.cmd_format(
                mgs_device=str(mgs),
                mdt_device=str(mdt),
                ost_devices=[str(ost)],
                mgsnode="10.0.0.1@tcp",
                fsname="testfs",
                force=True,
                yes=True,
            )
        self.assertIn(["wipefs", "-a", str(mgs)], self.recorder.commands)

    def test_benchmark_dd_fallback_commands(self) -> None:
        mp = self.tmp_dir / "client"
        out = self.tmp_dir / "bench"
        mp.mkdir()
        cfg = {
            "lustre": {"mount": {"client": str(mp)}, "ost_devices": ["/dev/sdd", "/dev/sde"]},
            "benchmark": {"output_dir": str(out), "fio_runtime_sec": 5},
        }
        with mock.patch("lustre_cli.benchmark.load_config", return_value=cfg):
            benchmark.cmd_run(stripe_counts=[2], use_dd_fallback=True)

        self.assertEqual(
            self.recorder.commands,
            [
                ["lfs", "setstripe", "-c", "2", str(mp / "dd-stripe2.dat")],
                ["dd", "bs=1M", "count=64", "if=/dev/zero", f"of={mp / 'dd-stripe2.dat'}", "status=none"],
                ["dd", "bs=1M", "count=64", f"if={mp / 'dd-stripe2.dat'}", "of=/dev/null", "status=none"],
            ],
        )
        self.assertEqual(len(history.get_recent_benchmarks(5)), 2)

    def test_fault_simulate_ost_failure_commands(self) -> None:
        ost_mp = self.tmp_dir / "ost0000"
        ost_mp.mkdir()
        cfg = {"lustre": {"mount": {"ost_base": str(self.tmp_dir / "ost")}}}
        with mock.patch("lustre_cli.fault.load_config", return_value=cfg):
            fault.cmd_simulate_ost_failure(ost_index=0)

        self.assertEqual(
            self.recorder.commands,
            [["umount", str(ost_mp)], ["lfs", "df", "-h"]],
        )

    def test_teardown_order_with_wipe(self) -> None:
        state.save_state({
            "targets": [],
            "sessions": [{"host": "10.0.0.1", "iqn": "iqn.2024-05.com.lustre-cli:lun0", "port": 3260}],
            "formatted": {},
            "mounted": {},
        })
        cfg = {
            "lustre": {
                "mgs_device": "/dev/sdb",
                "mdt_device": "/dev/sdc",
                "ost_devices": ["/dev/sdd"],
                "mount": {
                    "mgs": "/mnt/lustre/mgs",
                    "mdt": "/mnt/lustre/mdt",
                    "ost_base": "/mnt/lustre/ost",
                    "client": "/mnt/lustre/client",
                },
            },
            "initiator": {"sessions": []},
        }
        with (
            mock.patch("lustre_cli.teardown.load_config", return_value=cfg),
            mock.patch("lustre_cli.deploy.cmd_unmount") as mock_unmount,
        ):
            teardown.cmd_teardown(wipe=True)

        mock_unmount.assert_called_once()
        self.assertEqual(
            self.recorder.commands,
            [
                ["iscsiadm", "-m", "node", "-T", "iqn.2024-05.com.lustre-cli:lun0", "-p", "10.0.0.1:3260", "--logout"],
                ["wipefs", "-a", "/dev/sdb"],
                ["wipefs", "-a", "/dev/sdc"],
                ["wipefs", "-a", "/dev/sdd"],
            ],
        )

    def test_status_collect_parses_sample_command_outputs(self) -> None:
        self.recorder.responses[("iscsiadm", "-m", "session")] = subprocess.CompletedProcess(
            args=["iscsiadm", "-m", "session"],
            returncode=0,
            stdout="tcp: [1] 10.0.0.1:3260,1 iqn.2024-05.com.lustre-cli:lun0 (non-flash)\n",
            stderr="",
        )
        self.recorder.responses[("findmnt", "-n", "/mnt/lustre/mgs")] = subprocess.CompletedProcess(
            args=["findmnt", "-n", "/mnt/lustre/mgs"], returncode=0, stdout="/mnt/lustre/mgs /dev/sdb lustre rw\n", stderr=""
        )
        self.recorder.responses[("findmnt", "-n", "/mnt/lustre/mdt")] = subprocess.CompletedProcess(
            args=["findmnt", "-n", "/mnt/lustre/mdt"], returncode=1, stdout="", stderr=""
        )
        self.recorder.responses[("findmnt", "-n", "/mnt/lustre/client")] = subprocess.CompletedProcess(
            args=["findmnt", "-n", "/mnt/lustre/client"], returncode=0, stdout="/mnt/lustre/client 10.0.0.1@tcp:/lustrefs lustre rw\n", stderr=""
        )
        lsblk_payload = json.dumps({
            "blockdevices": [{"name": "sdb", "size": "2G", "type": "disk", "fstype": "lustre", "mountpoint": "/mnt/lustre/mgs"}]
        })
        self.recorder.responses[("lsblk", "-J", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT")] = subprocess.CompletedProcess(
            args=["lsblk", "-J", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT"],
            returncode=0,
            stdout=lsblk_payload,
            stderr="",
        )
        data = status.collect_status()
        self.assertEqual(len(data["iscsi_sessions"]["active"]), 1)
        self.assertTrue(data["lustre_mounts"]["mgs"]["mounted"])
        self.assertFalse(data["lustre_mounts"]["mdt"]["mounted"])
        self.assertTrue(data["lustre_mounts"]["client"]["mounted"])
        self.assertEqual(data["disks"][0]["name"], "sdb")

        prom = status.format_prometheus(data)
        self.assertIn("lustre_cli_iscsi_sessions_active 1", prom)
        self.assertIn('lustre_cli_mount_up{component="mgs",mountpoint="/mnt/lustre/mgs"} 1', prom)
        self.assertIn('lustre_cli_mount_up{component="mdt",mountpoint="/mnt/lustre/mdt"} 0', prom)


if __name__ == "__main__":
    unittest.main()
