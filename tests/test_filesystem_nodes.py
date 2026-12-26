"""Filesystem node kinds and the systemd utility."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid as uuidlib
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.dag import DAG
from zeropoint_agent.handlers import NODE_REGISTRY
from zeropoint_agent.hw_probe import Disk as DetectedDisk
from zeropoint_agent.hw_probe import HWProbe
from zeropoint_agent.hw_probe import Partition as DetectedPartition
from zeropoint_agent.inode import INode, NodeResult, NodeStatus
from zeropoint_agent.nodes._systemd import (
    SystemdTimeout,
    _run as run_command,
    escape_path,
    CommandResult,
    SystemdUnits,
    exec_start_shell,
)
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw import filesystem as filesystem_module
from zeropoint_agent.nodes.hw.btrfs import BtrfsFilesystem
from zeropoint_agent.nodes.hw.discovered import (
    DiscoveredFilesystem,
    DiscoveredMount,
)
from zeropoint_agent.nodes.hw.disk import Disk, DiskResult
from zeropoint_agent.nodes.hw.disks import DiskInventory
from zeropoint_agent.nodes.hw.ext4 import Ext4Filesystem
from zeropoint_agent.nodes.hw.fat import FatFilesystem
from zeropoint_agent.nodes.hw.filesystem import (
    FilesystemResult,
    ManagedFilesystem,
    fingerprint,
    probe,
    wipe_script,
    zeropoint_uuid,
)
from zeropoint_agent.nodes.hw.mount import (
    LiveMount,
    ManagedMount,
    findmnt,
    required_options,
)
from zeropoint_agent.nodes.hw.partition import Partition, PartitionResult
from zeropoint_agent.nodes.hw.xfs import XfsFilesystem
from zeropoint_agent.resolve_engine import ResolveEngine
from zeropoint_agent.sqlite_store import SQLiteGraphStore

KINDS = {
    Ext4Filesystem: "mkfs.ext4",
    XfsFilesystem: "mkfs.xfs",
    BtrfsFilesystem: "mkfs.btrfs",
    FatFilesystem: "mkfs.vfat",
}
AVAILABLE = [kind for kind, tool in KINDS.items() if shutil.which(tool)]
HAVE_BLKID = bool(shutil.which("blkid") and shutil.which("wipefs"))


class FakeSystemctl:
    def __init__(self):
        self.calls = []
        self.timeouts = []
        self.enabled = set()

    def __call__(self, command, timeout=None):
        command = list(command)
        self.calls.append(command)
        self.timeouts.append(timeout)
        verb, name = command[1], command[-1]
        if verb == "is-enabled":
            return CommandResult(0 if name in self.enabled else 1)
        if verb == "enable":
            self.enabled.add(name)
        elif verb == "disable":
            self.enabled.discard(name)
        return CommandResult(0)

    def verbs(self):
        return [call[1] for call in self.calls if call[1] != "is-enabled"]


class SystemdUnitsTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.systemctl = FakeSystemctl()
        self.units = SystemdUnits(self._dir.name, self.systemctl)

    def tearDown(self):
        self._dir.cleanup()

    def test_ensure_is_idempotent(self):
        self.assertTrue(self.units.ensure("zp-a.service", "[Unit]\n"))
        self.assertEqual(self.systemctl.verbs(), ["daemon-reload", "enable"])

        self.assertFalse(self.units.ensure("zp-a.service", "[Unit]\n"))
        self.assertEqual(self.systemctl.verbs(), ["daemon-reload", "enable"])

    def test_install_replaces_content_atomically(self):
        self.units.install("zp-a.service", "old\n")
        self.assertTrue(self.units.install("zp-a.service", "new\n"))
        self.assertEqual(
            sorted(os.listdir(self._dir.name)),
            sorted(["zp-a.service", self.units.reload_marker.rsplit("/", 1)[1]]),
        )
        self.assertEqual(
            Path(self.units.path("zp-a.service")).read_text(), "new\n",
        )

    def test_remove_and_cleanup_are_idempotent(self):
        for name in ("zp-a.service", "zp-b.service", "other.service"):
            self.units.ensure(name, "[Unit]\n")
        self.systemctl.calls.clear()

        self.assertTrue(self.units.remove("zp-a.service"))
        self.assertEqual(self.systemctl.verbs(), ["disable", "daemon-reload"])
        self.assertFalse(self.units.is_installed("zp-a.service"))
        self.systemctl.calls.clear()
        self.assertFalse(self.units.remove("zp-a.service"))
        self.assertEqual(self.systemctl.calls, [])

        self.assertEqual(self.units.cleanup("zp-"), ["zp-b.service"])
        self.assertEqual(self.units.cleanup("zp-"), [])
        self.assertTrue(self.units.is_installed("other.service"))

    def test_timeout_is_passed_to_the_runner_and_minus_one_is_infinite(self):
        self.units.enable("a.service")
        self.assertEqual(set(self.systemctl.timeouts), {60.0})
        self.systemctl.timeouts.clear()
        self.units.with_timeout(-1).enable("b.service")
        self.assertEqual(set(self.systemctl.timeouts), {None})
        for invalid in (0, -2):
            with self.assertRaises(ValueError):
                SystemdUnits(self._dir.name, self.systemctl, timeout=invalid)

    def test_real_subprocess_timeout_becomes_typed_systemd_timeout(self):
        def slow(command, timeout=None):
            return run_command(["sh", "-c", "sleep 0.3"], timeout=timeout)

        with self.assertRaises(SystemdTimeout) as caught:
            SystemdUnits(self._dir.name, slow, timeout=0.05).start("x.service")
        self.assertEqual(caught.exception.operation, "start")
        self.assertEqual(caught.exception.unit, "x.service")
        self.assertEqual(caught.exception.timeout, 0.05)
        self.assertIn("timed out after 0.05s", str(caught.exception))
        # -1: no limit, the slow operation completes.
        SystemdUnits(self._dir.name, slow, timeout=-1).start("x.service")

    def timing_out(self, verb, completes):
        def runner(command, timeout=None):
            if command[1] == verb and not runner.fired:
                runner.fired = True
                if completes:
                    self.systemctl(command, timeout)
                raise subprocess.TimeoutExpired(command, timeout)
            return self.systemctl(command, timeout)

        runner.fired = False
        return SystemdUnits(self._dir.name, runner, timeout=5)

    def test_enable_that_timed_out_but_completed_succeeds(self):
        units = self.timing_out("enable", completes=True)
        with self.assertLogs("zeropoint_agent.nodes._systemd", "WARNING") as log:
            self.assertTrue(units.enable("a.service"))
        self.assertIn("timed out after 5s", log.output[0])
        self.assertIn("a.service", self.systemctl.enabled)

    def test_enable_that_timed_out_and_did_not_complete_raises_then_retries(
        self,
    ):
        units = self.timing_out("enable", completes=False)
        with self.assertRaises(SystemdTimeout) as caught:
            units.enable("a.service")
        self.assertEqual(
            (caught.exception.operation, caught.exception.unit),
            ("enable", "a.service"),
        )
        self.assertNotIn("a.service", self.systemctl.enabled)
        self.assertTrue(units.enable("a.service"))
        self.assertIn("a.service", self.systemctl.enabled)

    def test_disable_that_timed_out_but_completed_succeeds(self):
        self.systemctl.enabled.add("a.service")
        units = self.timing_out("disable", completes=True)
        self.assertTrue(units.disable("a.service"))
        self.assertNotIn("a.service", self.systemctl.enabled)

    def test_rejects_unsafe_unit_names(self):
        with self.assertRaises(ValueError):
            self.units.install("../escape.service", "")

    def test_exec_start_shell_escapes_systemd_specials(self):
        self.assertEqual(
            exec_start_shell('echo "$x" 50% \\'),
            '/bin/sh -c "echo \\"$$x\\" 50%% \\\\"',
        )


class NodeKindTests(unittest.TestCase):
    def test_each_kind_is_its_own_registered_node_type(self):
        self.assertEqual(
            {NODE_REGISTRY[key] for key in ("ext4", "xfs", "btrfs", "fat")},
            set(KINDS),
        )
        self.assertNotIn("format", NODE_REGISTRY)
        self.assertNotIn("mount", NODE_REGISTRY)
        self.assertIs(NODE_REGISTRY["managed_mount"], ManagedMount)
        self.assertIs(NODE_REGISTRY["discovered_mount"], DiscoveredMount)
        # The marker carries no behavior; each kind owns its lifecycle.
        self.assertEqual(
            [name for name in vars(ManagedFilesystem)
             if not name.startswith("__")],
            [],
        )
        for kind in KINDS:
            with self.subTest(kind=kind.__name__):
                # Concrete, independent node kinds: no shared base node owns
                # their lifecycle, and none carries a filesystem switch.
                self.assertEqual(kind.__mro__[1:3], (ManagedFilesystem, INode))
                self.assertFalse(hasattr(kind(), "filesystem"))
                for method in ("resolve", "remove"):
                    self.assertIn(method, vars(kind))
        self.assertEqual(len({kind.UNIT_PREFIX for kind in KINDS}), len(KINDS))

    def test_fingerprint_is_deterministic_32_bit_identity_hash(self):
        fp = fingerprint("hardware/disks/sda/part1/fs")
        self.assertEqual(fp, fingerprint("hardware/disks/sda/part1/fs"))
        self.assertNotEqual(fp, fingerprint("other/fs"))
        self.assertLess(fp, 2 ** 32)

    def test_every_kind_round_trips_the_same_fingerprint(self):
        fp = 0x1234ABCD
        for kind in KINDS:
            with self.subTest(kind=kind.__name__):
                node = kind()
                self.assertEqual(node.owner(node.native_id(fp)), fp)

    def test_foreign_identifiers_have_no_owner(self):
        for kind in (Ext4Filesystem, XfsFilesystem, BtrfsFilesystem):
            self.assertIsNone(kind().owner(str(uuidlib.uuid4())))
            self.assertIsNone(kind().owner(None))
        self.assertIsNone(FatFilesystem().owner(str(uuidlib.uuid4())))

    def test_creation_commands_carry_fingerprint_and_label(self):
        fp = 0x0BADF00D
        for kind in KINDS:
            with self.subTest(kind=kind.__name__):
                node = kind(label="data")
                command = node.create_command("/dev/x", fp)
                self.assertEqual(command[0], KINDS[kind])
                self.assertEqual(command[-1], "/dev/x")
                self.assertIn("data", command)
                self.assertTrue(any(
                    node.native_id(fp) in arg or f"{fp:08x}" in arg
                    for arg in command
                ))


@unittest.skipUnless(HAVE_BLKID, "blkid/wipefs not installed")
class FilesystemLifecycleTests(unittest.TestCase):
    """Real mkfs/blkid/wipefs against sparse image files; nothing mounts."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        self.systemctl = FakeSystemctl()
        self.units = SystemdUnits(str(self.root / "units"), self.systemctl)
        self.commands = []
        real_run = _ops.run

        def recording_run(cmd, **kwargs):
            self.commands.append(list(cmd))
            return real_run(cmd, **kwargs)

        patchers = [patch.object(_ops, "run", recording_run)]
        patchers += [
            patch.object(kind, "systemd", self.units) for kind in KINDS
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self._dir.cleanup()

    def image(self, name="part.img", size="320M"):
        path = self.root / name
        subprocess.run(["truncate", "-s", size, str(path)], check=True)
        os.chmod(path, 0o600)
        return PartitionResult(number=1, size_mb=320, device_path=str(path))

    def node(self, kind=Ext4Filesystem, node_id="disks/a/part1/fs"):
        node = kind()
        node.id = node_id
        return node

    def mkfs_calls(self):
        return [c for c in self.commands if c[0].startswith("mk")]

    def assert_never_mounted(self):
        self.assertFalse([
            c for c in self.commands if c[0] in {"mount", "umount"}
        ])

    def test_creates_and_reverifies_each_kind(self):
        if not AVAILABLE:
            self.skipTest("no mkfs tools installed")
        for kind in AVAILABLE:
            with self.subTest(kind=kind.__name__):
                part = self.image(f"{kind.BLKID_TYPE}.img")
                node = self.node(kind, f"disks/{kind.BLKID_TYPE}/fs")
                fp = fingerprint(node.id)
                self.commands.clear()

                first = node.resolve(part)
                second = node.resolve(part)

                self.assertEqual(first.status, NodeStatus.SUCCESS, first.error)
                self.assertEqual(second.status, NodeStatus.SUCCESS)
                self.assertIsInstance(first.output, FilesystemResult)
                self.assertEqual(first.output.filesystem, kind.BLKID_TYPE)
                self.assertEqual(node.owner(first.output.uuid), fp)
                self.assertEqual(first.output.fingerprint, f"{fp:08x}")
                self.assertEqual(second.output.uuid, first.output.uuid)
                self.assertEqual(len(self.mkfs_calls()), 1)
                self.assert_never_mounted()

    def wipefs_calls(self):
        return [c for c in self.commands if c[0] == "wipefs"]

    def assert_established(self, node, part, result):
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        current = probe(part.device_path)
        self.assertEqual(current.type, node.BLKID_TYPE)
        self.assertEqual(node.owner(current.uuid), fingerprint(node.id))
        self.assertEqual(result.output.uuid, current.uuid)

    def test_first_convergence_replaces_prior_contents(self):
        part = self.image()
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", part.device_path], check=True,
        )
        node = self.node()
        self.commands.clear()

        self.assert_established(node, part, node.resolve(part))
        self.assertEqual(len(self.wipefs_calls()), 1)
        self.assertEqual(len(self.mkfs_calls()), 1)

        # Another node's filesystem of a different kind is replaced too.
        if XfsFilesystem in AVAILABLE:
            xfs = self.node(XfsFilesystem, "disks/b/fs")
            self.assert_established(xfs, part, xfs.resolve(part))

        # Once established, retries never clear or reformat.
        settled = self.node(XfsFilesystem if XfsFilesystem in AVAILABLE
                            else Ext4Filesystem,
                            "disks/b/fs" if XfsFilesystem in AVAILABLE
                            else node.id)
        self.commands.clear()
        for _ in range(2):
            self.assert_established(settled, part, settled.resolve(part))
        self.assertEqual(self.wipefs_calls(), [])
        self.assertEqual(self.mkfs_calls(), [])
        self.assert_never_mounted()

    def test_drift_after_convergence_is_reestablished(self):
        part = self.image()
        store = SQLiteGraphStore(str(self.root / "state.db"))
        self.addCleanup(store.close)
        dag = DAG(store=store)
        dag.add("part", ImagePartition(path=part.device_path), perms="rwd")
        dag.add("part/fs", Ext4Filesystem(), parents=["part"], perms="rwd")
        node = dag.get("part/fs").node
        dag.get("part/fs").output = node.resolve(part).output

        # Out-of-band tampering: someone reformats the partition.
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", part.device_path], check=True,
        )
        self.commands.clear()
        with self.assertLogs("zeropoint_agent.nodes.hw.ext4", "WARNING") as log:
            result = node.resolve(part)

        self.assert_established(node, part, result)
        self.assertIn("drift", log.output[0])
        self.assertEqual(len(self.mkfs_calls()), 1)

    def test_retry_after_interrupted_replacement_converges(self):
        part = self.image()
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", part.device_path], check=True,
        )
        node = self.node()
        real_run = _ops.run

        def crash_at_mkfs(cmd, **kwargs):
            if cmd[0].startswith("mkfs"):
                raise _Interrupted()
            return real_run(cmd, **kwargs)

        # Interrupted after clearing the partition, before creating.
        with patch.object(_ops, "run", crash_at_mkfs), \
                self.assertRaises(_Interrupted):
            node.resolve(part)
        self.assertIsNone(probe(part.device_path).type)

        self.commands.clear()
        self.assert_established(node, part, node.resolve(part))
        self.assertEqual(self.wipefs_calls(), [])
        self.assertEqual(len(self.mkfs_calls()), 1)

        # Interrupted after creating, before the result was recorded: the
        # fingerprint is the witness, so the retry is a no-op.
        self.commands.clear()
        self.assert_established(node, part, node.resolve(part))
        self.assertEqual(self.mkfs_calls(), [])
        self.assertEqual(self.wipefs_calls(), [])

    def foreign_ext4(self, part):
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", "-L", "keep", part.device_path],
            check=True,
        )
        return probe(part.device_path).uuid

    def boot(self, boot_id, held):
        """Patch the running boot's identity and whether the kernel holds
        the device."""
        stack = ExitStack()
        stack.enter_context(patch.object(
            filesystem_module, "current_boot_id", lambda: boot_id,
        ))
        stack.enter_context(patch.object(
            filesystem_module, "device_in_use", lambda _device: held,
        ))
        return stack

    def boot_config(self, uuid, device):
        fstab = self.root / "fstab"
        crypttab = self.root / "crypttab"
        fstab.write_text(
            "# static file system information\n"
            f"UUID={uuid} /data ext4 defaults 0 2\n"
            "/dev/mapper/vault /vault ext4 defaults 0 2\n"
            "UUID=1111-2222 /boot/efi vfat umask=0077 0 1\n"
        )
        crypttab.write_text(f"vault {device} none luks\n")
        patcher = patch.object(
            filesystem_module, "BOOT_CONFIG_FILES", (str(fstab), str(crypttab)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return fstab, crypttab

    def test_root_or_boot_partition_is_never_replaced(self):
        part = self.image()
        uuid = self.foreign_ext4(part)
        node = self.node()
        for role in ("is_root", "is_boot"):
            with self.subTest(role):
                self.commands.clear()
                result = node.resolve(PartitionResult(
                    number=1, size_mb=320, device_path=part.device_path,
                    **{role: True},
                ))
                self.assertEqual(result.status, NodeStatus.ERROR)
                self.assertIn("never replaced", result.error)
                self.assertEqual(self.wipefs_calls(), [])
                self.assertEqual(self.mkfs_calls(), [])
                self.assertEqual(probe(part.device_path).uuid, uuid)
                self.assertFalse(self.units.is_installed(
                    node.replace_unit_name()))

    def test_boot_references_are_disabled_then_media_replaced(self):
        part = self.image()
        uuid = self.foreign_ext4(part)
        fstab, crypttab = self.boot_config(uuid, part.device_path)
        node = self.node()
        tag = f"# zeropoint-replace {fingerprint(node.id):08x} ext4 {uuid}: "

        with self.boot("boot-1", held=False):
            self.assert_established(node, part, node.resolve(part))
            disabled = (fstab.read_text(), crypttab.read_text())
            self.assert_established(node, part, node.resolve(part))

        self.assertEqual(fstab.read_text().splitlines(), [
            "# static file system information",
            f"{tag}UUID={uuid} /data ext4 defaults 0 2",
            f"{tag}/dev/mapper/vault /vault ext4 defaults 0 2",
            "UUID=1111-2222 /boot/efi vfat umask=0077 0 1",
        ])
        self.assertEqual(
            crypttab.read_text(), f"{tag}vault {part.device_path} none luks\n",
        )
        self.assertEqual((fstab.read_text(), crypttab.read_text()), disabled)
        self.assertIn("daemon-reload", self.systemctl.verbs())
        self.assertEqual(len(self.wipefs_calls()), 1)
        self.assertEqual(len(self.mkfs_calls()), 1)

    def test_held_device_is_replaced_at_boot_then_converges(self):
        part = self.image()
        uuid = self.foreign_ext4(part)
        fstab, _ = self.boot_config(uuid, part.device_path)
        node = self.node()
        unit = node.replace_unit_name()
        self.assertTrue(unit.startswith(Ext4Filesystem.REPLACE_PREFIX))

        with self.boot("boot-1", held=True):
            pending = node.resolve(part)
            self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT)
            self.assertEqual(
                pending.output.fingerprint, f"{fingerprint(node.id):08x}",
            )
            verbs = list(self.systemctl.verbs())
            # Repeating while still waiting for the reboot changes nothing.
            again = node.resolve(part)
            self.assertEqual(again.status, NodeStatus.PENDING_REBOOT)
            self.assertEqual(self.systemctl.verbs(), verbs)

        self.assertEqual(self.wipefs_calls(), [])
        self.assertEqual(self.mkfs_calls(), [])
        self.assertEqual(probe(part.device_path).uuid, uuid)
        self.assertIn(unit, self.systemctl.enabled)
        content = Path(self.units.path(unit)).read_text()
        self.assertTrue(content.startswith("# zeropoint-replace boot_id=boot-1\n"))
        script = wipe_script(part.device_path, "ext4", uuid)
        self.assertIn(exec_start_shell(script), content)
        self.assertIn("Before=local-fs-pre.target", content)
        self.assertIn("# zeropoint-replace", fstab.read_text())

        # Boot: the guarded unit clears the media before anything holds it.
        subprocess.run(["/bin/sh", "-c", script], check=True)
        self.assertIsNone(probe(part.device_path).type)

        self.commands.clear()
        with self.boot("boot-2", held=False):
            self.assert_established(node, part, node.resolve(part))
        self.assertEqual(self.wipefs_calls(), [])
        self.assertEqual(len(self.mkfs_calls()), 1)
        self.assertFalse(self.units.is_installed(unit))
        self.assertNotIn(unit, self.systemctl.enabled)
        self.assert_never_mounted()

    def test_released_after_reboot_without_boot_clear_replaces_directly(self):
        part = self.image()
        self.foreign_ext4(part)
        node = self.node()
        with self.boot("boot-1", held=True):
            self.assertEqual(
                node.resolve(part).status, NodeStatus.PENDING_REBOOT,
            )
        with self.boot("boot-2", held=False):
            self.assert_established(node, part, node.resolve(part))
        self.assertFalse(self.units.is_installed(node.replace_unit_name()))

    def test_still_held_after_the_scheduled_reboot_is_reported(self):
        part = self.image()
        uuid = self.foreign_ext4(part)
        node = self.node()
        with self.boot("boot-1", held=True):
            node.resolve(part)
        with self.boot("boot-2", held=True):
            result = node.resolve(part)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("still in use after the reboot", result.error)
        self.assertEqual(probe(part.device_path).uuid, uuid)
        self.assertEqual(self.wipefs_calls(), [])

    def test_withdrawing_before_reboot_cancels_and_restores_boot_config(self):
        part = self.image()
        uuid = self.foreign_ext4(part)
        fstab, crypttab = self.boot_config(uuid, part.device_path)
        original = (fstab.read_text(), crypttab.read_text())
        node = self.node()
        with self.boot("boot-1", held=True):
            node.resolve(part)
            self.assertNotEqual((fstab.read_text(), crypttab.read_text()),
                                original)

            for _ in range(2):
                self.assertEqual(node.remove(part).status, NodeStatus.SUCCESS)

        self.assertEqual((fstab.read_text(), crypttab.read_text()), original)
        self.assertFalse(self.units.is_installed(node.replace_unit_name()))
        self.assertEqual(probe(part.device_path).uuid, uuid)
        self.assertFalse(self.units.is_installed(node.wipe_unit_name()))

    def test_engine_parks_replacement_and_converges_after_reboot(self):
        part = self.image()
        self.foreign_ext4(part)
        store = SQLiteGraphStore(str(self.root / "state.db"))
        self.addCleanup(store.close)
        dag = DAG(store=store)
        dag.add("part", ImagePartition(path=part.device_path), perms="rwd")
        dag.add("part/fs", Ext4Filesystem(), parents=["part"], perms="rwd")
        engine = ResolveEngine(dag, store)

        with self.boot("boot-1", held=True):
            engine.start()
            engine._thread.join(timeout=60)
            waiting = engine.current()
        self.assertEqual(waiting["status"], "waiting")
        self.assertTrue(waiting["needs_reboot"])
        node = dag.get("part/fs").node
        unit = node.replace_unit_name()
        content = Path(self.units.path(unit)).read_text()
        script = content.split("ExecStart=", 1)[1].splitlines()[0]
        self.assertIn("wipefs -a", script)

        subprocess.run([
            "/bin/sh", "-c", wipe_script(
                part.device_path, "ext4", probe(part.device_path).uuid,
            ),
        ], check=True)
        with self.boot("boot-2", held=False):
            engine.recover()
            engine._thread.join(timeout=60)

        self.assertEqual(engine.current()["status"], "succeeded")
        self.assert_established(node, part, NodeResult.success(
            dag.get("part/fs").output))
        self.assertEqual(os.listdir(self.units.unit_dir), [])

    def test_remove_never_schedules_a_wipe_for_unestablished_media(self):
        part = self.image()
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", part.device_path], check=True,
        )

        result = self.node().remove(part)

        self.assertEqual(result.status, NodeStatus.SUCCESS)
        self.assertFalse(os.path.isdir(self.units.unit_dir)
                         and os.listdir(self.units.unit_dir))
        self.assertEqual(probe(part.device_path).type, "ext4")

    def test_deferred_remove_wipes_at_boot_then_cleans_up(self):
        part = self.image()
        node = self.node()
        native_id = node.resolve(part).output.uuid
        unit = node.wipe_unit_name()
        self.assertTrue(unit.startswith(Ext4Filesystem.UNIT_PREFIX))

        pending = node.remove(part)
        again = node.remove(part)

        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(again.status, NodeStatus.PENDING_REBOOT)
        self.assertIn(unit, self.systemctl.enabled)
        self.assertEqual(self.systemctl.verbs(), ["daemon-reload", "enable"])
        content = Path(self.units.path(unit)).read_text()
        script = wipe_script(part.device_path, "ext4", native_id)
        self.assertIn(exec_start_shell(script), content)
        self.assertEqual(probe(part.device_path).type, "ext4")

        # Boot: the unit's guarded wipe runs.
        subprocess.run(["/bin/sh", "-c", script], check=True)
        self.assertIsNone(probe(part.device_path).type)

        done = node.remove(part)
        self.assertEqual(done.status, NodeStatus.SUCCESS)
        self.assertFalse(self.units.is_installed(unit))
        self.assertNotIn(unit, self.systemctl.enabled)
        self.systemctl.calls.clear()
        self.assertEqual(node.remove(part).status, NodeStatus.SUCCESS)
        self.assertEqual(self.systemctl.calls, [])
        self.assert_never_mounted()

    def test_boot_wipe_skips_a_filesystem_replaced_after_scheduling(self):
        part = self.image()
        node = self.node()
        native_id = node.resolve(part).output.uuid
        node.remove(part)
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", part.device_path], check=True,
        )
        foreign = probe(part.device_path).uuid

        subprocess.run(
            ["/bin/sh", "-c", wipe_script(part.device_path, "ext4", native_id)],
            check=True,
        )

        self.assertEqual(probe(part.device_path).uuid, foreign)
        self.assertEqual(node.remove(part).status, NodeStatus.SUCCESS)
        self.assertFalse(self.units.is_installed(node.wipe_unit_name()))

    def test_resolve_cancels_a_pending_wipe(self):
        part = self.image()
        node = self.node()
        node.resolve(part)
        node.remove(part)
        self.assertTrue(self.units.is_installed(node.wipe_unit_name()))

        self.assertEqual(node.resolve(part).status, NodeStatus.SUCCESS)
        self.assertFalse(self.units.is_installed(node.wipe_unit_name()))

    def test_engine_parks_remove_and_finishes_it_on_recovery(self):
        part = self.image()
        store = SQLiteGraphStore(str(self.root / "state.db"))
        self.addCleanup(store.close)
        dag = DAG(store=store)
        dag.add("part", ImagePartition(path=part.device_path), perms="rwd")
        dag.add("part/fs", Ext4Filesystem(), parents=["part"], perms="rwd")
        engine = ResolveEngine(dag, store)

        def run(operation):
            operation()
            engine._thread.join(timeout=60)
            return engine.current()

        self.assertEqual(run(engine.start)["status"], "succeeded")
        native_id = dag.get("part/fs").output.uuid
        dag.remove("part/fs")

        waiting = run(engine.start)
        self.assertEqual(waiting["status"], "waiting")
        self.assertTrue(waiting["needs_reboot"])

        subprocess.run([
            "/bin/sh", "-c", wipe_script(part.device_path, "ext4", native_id),
        ], check=True)
        engine.recover()
        engine._thread.join(timeout=60)

        self.assertEqual(engine.current()["status"], "succeeded")
        self.assertEqual(os.listdir(self.units.unit_dir), [])
        self.assert_never_mounted()

    def test_inventory_observes_existing_filesystem_read_only(self):
        part = self.image()
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", part.device_path], check=True,
        )
        foreign_uuid = probe(part.device_path).uuid
        detected = DetectedDisk(
            id="img", device="/dev/img", size=320 * 1024 * 1024,
            partitions=[DetectedPartition(
                id="img-part1", device=part.device_path,
                size=320 * 1024 * 1024, number=1, filesystem="ext4",
                mountpoints=["/mnt/data"],
            )],
        )
        store = SQLiteGraphStore(str(self.root / "state.db"))
        self.addCleanup(store.close)
        dag = DAG(store=store)
        dag.add("disks", DiskInventory(), perms="r--")
        runner = InventoryRunner(part.device_path)
        engine = ResolveEngine(dag, store, runner)
        self.commands.clear()

        with patch.object(HWProbe, "get_disks", return_value=[detected]):
            engine.start()
            engine._thread.join(timeout=60)
        result = engine.current()

        self.assertEqual(result["status"], "succeeded", result.get("error"))
        fs_id = next(i for i in dag.nodes if i.endswith("/partition_1/format"))
        entry = dag.get(fs_id)
        self.assertIsInstance(entry.node, DiscoveredFilesystem)
        self.assertEqual(entry.perms, "r--")
        self.assertEqual(entry.output.uuid, foreign_uuid)
        self.assertEqual(entry.output.fingerprint, "")
        mount = dag.get(next(i for i in dag.nodes if "/mount_mnt_data" in i))
        self.assertIsInstance(mount.node, DiscoveredMount)
        self.assertEqual(mount.perms, "r--")
        self.assertEqual(runner.mount_inputs[-1].uuid, foreign_uuid)
        self.assertEqual(probe(part.device_path).uuid, foreign_uuid)
        self.assertEqual(self.mkfs_calls(), [])
        self.assertFalse([c for c in self.commands if c[0] == "wipefs"])
        self.assert_never_mounted()

        self.commands.clear()
        self.assertEqual(entry.node.remove(part).status, NodeStatus.SUCCESS)
        self.assertEqual(self.commands, [])

    def inventory_graph(self, part, filesystem="ext4"):
        detected = DetectedDisk(
            id="img", device="/dev/img", size=320 * 1024 * 1024,
            partitions=[DetectedPartition(
                id="img-part1", device=part.device_path,
                size=320 * 1024 * 1024, number=1, filesystem=filesystem,
                mountpoints=["/mnt/data"],
            )],
        )
        store = SQLiteGraphStore(str(self.root / "state.db"))
        self.addCleanup(store.close)
        dag = DAG(store=store)
        dag.add("disks", DiskInventory(), perms="r--")
        runner = InventoryRunner(part.device_path)
        engine = ResolveEngine(dag, store, runner)

        def run():
            with patch.object(HWProbe, "get_disks", return_value=[detected]):
                engine.start()
                engine._thread.join(timeout=60)
            return engine.current()

        return dag, runner, run, detected

    def produced_classes(self, dag):
        return {type(entry.node) for entry in dag.nodes.values()}

    def test_zeropoint_shaped_identifier_alone_is_observed_not_adopted(self):
        part = self.image()
        node = self.node(node_id="elsewhere/fs")
        self.assertEqual(node.resolve(part).status, NodeStatus.SUCCESS)
        native_id = probe(part.device_path).uuid
        self.assertEqual(native_id, zeropoint_uuid(fingerprint(node.id)))
        dag, _, run, _ = self.inventory_graph(part)
        self.commands.clear()

        self.assertEqual(run()["status"], "succeeded")

        classes = self.produced_classes(dag)
        self.assertIn(DiscoveredFilesystem, classes)
        self.assertFalse(any(
            issubclass(cls, (ManagedFilesystem, ManagedMount))
            for cls in classes
        ))
        fs = dag.get(next(i for i in dag.nodes if i.endswith("/format")))
        self.assertEqual(fs.output.uuid, native_id)
        self.assertEqual(fs.output.fingerprint, "")
        self.assertEqual(self.mkfs_calls(), [])
        self.assertFalse([c for c in self.commands if c[0] == "wipefs"])

    def test_declared_managed_filesystem_suppresses_discovery(self):
        part = self.image()
        dag, runner, run, detected = self.inventory_graph(part, filesystem="")
        self.assertEqual(run()["status"], "succeeded")
        partition_id = next(
            i for i in dag.nodes if i.endswith("/partition_1")
        )
        managed_id = f"{partition_id}/data"
        dag.add(managed_id, Ext4Filesystem(), parents=[partition_id],
                perms="rwd")
        self.assertEqual(run()["status"], "succeeded")
        self.assertEqual(
            dag.get(managed_id).output.fingerprint,
            f"{fingerprint(managed_id):08x}",
        )

        # The inventory now observes the owned ext4 and its mount.
        detected.partitions[0].filesystem = "ext4"
        runner.removed.clear()
        self.commands.clear()
        result = run()

        self.assertEqual(result["status"], "succeeded", result.get("error"))
        children = [
            node_id for node_id, entry in dag.nodes.items()
            if partition_id in entry.parents
        ]
        self.assertEqual(children, [managed_id])
        self.assertIsInstance(dag.get(managed_id).node, Ext4Filesystem)
        self.assertFalse(any(
            isinstance(entry.node, (DiscoveredFilesystem, DiscoveredMount))
            for entry in dag.nodes.values()
        ))
        self.assertEqual(runner.removed, [])
        self.assertEqual(self.mkfs_calls(), [])
        self.assertFalse([c for c in self.commands if c[0] == "wipefs"])

    def test_declaring_managed_filesystem_forgets_discovery_without_effects(self):
        part = self.image()
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", part.device_path], check=True,
        )
        dag, runner, run, detected = self.inventory_graph(part)
        self.assertEqual(run()["status"], "succeeded")
        partition_id = next(
            i for i in dag.nodes if i.endswith("/partition_1")
        )
        self.assertTrue(any(
            isinstance(entry.node, DiscoveredMount)
            for entry in dag.nodes.values()
        ))
        # Declaring a managed filesystem is confirmed intent to establish it
        # over whatever the partition holds.
        data_id = f"{partition_id}/data"
        dag.add(data_id, Ext4Filesystem(), parents=[partition_id],
                perms="rwd")
        self.commands.clear()
        with patch.object(_ops, "umount") as umount:
            result = run()

        self.assertEqual(result["status"], "succeeded", result.get("error"))
        self.assertFalse(any(
            isinstance(entry.node, (DiscoveredFilesystem, DiscoveredMount))
            for entry in dag.nodes.values()
        ))
        actions = {node["id"]: node["action"] for node in result["nodes"]}
        removed = [i for i, action in actions.items() if action == "remove"]
        self.assertEqual(len(removed), 2)
        umount.assert_not_called()
        node = dag.get(data_id).node
        self.assertEqual(node.owner(probe(part.device_path).uuid),
                         fingerprint(data_id))
        self.assertEqual(len(self.wipefs_calls()), 1)


class _Interrupted(BaseException):
    """Simulates process death mid-operation."""


class FakeMountHost(FakeSystemctl):
    """Fake ``systemctl`` + ``findmnt``: mount units act on a mount table."""

    def __init__(self, unit_dir):
        super().__init__()
        self.unit_dir = Path(unit_dir)
        self.mounts = {}

    def __call__(self, command, timeout=None):
        result = super().__call__(command, timeout)
        verb, name = command[1], command[-1]
        if verb in ("start", "restart", "reload"):
            unit = self.parse(name)
            self.mounts[unit["Where"]] = LiveMount(
                target=unit["Where"],
                source=os.path.realpath(unit["What"]),
                fstype=unit["Type"],
                options=",".join(required_options(unit["Options"]))
                + ",relatime",
                uuid=unit["What"].rsplit("/", 1)[-1],
            )
        elif verb == "stop":
            self.mounts.pop(self.parse(name)["Where"], None)
        return result

    def parse(self, name):
        text = (self.unit_dir / name).read_text()
        return dict(
            line.split("=", 1) for line in text.splitlines()
            if "=" in line and not line.startswith("#")
        )

    def findmnt(self, target):
        return self.mounts.get(target)


class MountKindTests(unittest.TestCase):
    FS = FilesystemResult(
        filesystem="ext4", device_path="/dev/x1", uuid="u-1",
    )

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        units = Path(self._dir.name) / "units"
        self.host = FakeMountHost(units)
        self.escaped = []

        def escaper(path):
            self.escaped.append(path)
            return escape_path(path)

        self.units = SystemdUnits(str(units), self.host, escaper)
        for patcher in (
            patch.object(ManagedMount, "systemd", self.units),
            patch.object(ManagedMount, "observe",
                         staticmethod(self.host.findmnt)),
            patch.object(_ops, "umount",
                         side_effect=self.manual_umount),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def manual_umount(self, target):
        self.host.mounts.pop(target, None)
        return _ops.RunResult(0, "", "")

    def node(self, node_id="fs/mnt", mountpoint="/mnt/my-data", **config):
        dag = DAG()
        dag.add(node_id, ManagedMount(mountpoint=mountpoint, **config),
                perms="rwd")
        return dag.get(node_id).node

    def verbs(self):
        return self.host.verbs()

    def test_unit_name_and_content_are_deterministic(self):
        node = self.node(options="noatime")
        self.assertEqual(node.unit_name(), "mnt-my\\x2ddata.mount")
        self.assertEqual(self.escaped, ["/mnt/my-data"])
        self.assertEqual(escape_path("/srv/.x/a b"), "srv-.x-a\\x20b")
        content = node.unit_content(self.FS)
        self.assertEqual(content, self.node(options="noatime")
                         .unit_content(self.FS))
        self.assertTrue(content.startswith(
            "# zeropoint-managed-mount: node=fs/mnt fingerprint="))
        for line in ("What=/dev/disk/by-uuid/u-1", "Where=/mnt/my-data",
                     "Type=ext4", "Options=noatime",
                     "WantedBy=local-fs.target"):
            self.assertIn(line + "\n", content)
        self.assertNotEqual(content.splitlines()[0],
                            self.node("other/mnt").marker())

    def test_mounts_discovered_and_managed_filesystems_without_touching_them(
        self,
    ):
        managed = FilesystemResult(
            filesystem="xfs", device_path="/dev/x2", uuid="5a9e0000-1",
            fingerprint="5a9e0000",
        )
        for index, (parent, fs) in enumerate((
            (DiscoveredFilesystem(filesystem="ext4"), self.FS),
            (XfsFilesystem(), managed),
        )):
            with self.subTest(type(parent).__name__):
                dag = DAG()
                dag.add("fs", parent, perms="r--")
                dag.add("fs/mnt", ManagedMount(mountpoint=f"/mnt/{index}"),
                        parents=["fs"], perms="rwd")
                with patch.object(_ops, "run") as run, \
                        patch.object(_ops, "mount") as mount:
                    result = dag.get("fs/mnt").node.resolve(fs)
                self.assertEqual(result.status, NodeStatus.SUCCESS,
                                 result.error)
                self.assertEqual(result.output.uuid, fs.uuid)
                self.assertEqual(result.output.unit, f"mnt-{index}.mount")
                run.assert_not_called()
                mount.assert_not_called()
                self.assertEqual(self.host.mounts[f"/mnt/{index}"].uuid,
                                 fs.uuid)
        self.assertEqual(
            sorted(os.listdir(self.units.unit_dir)),
            ["mnt-0.mount", "mnt-1.mount"],
        )

    def test_repeat_resolve_is_a_no_op(self):
        node = self.node()
        self.assertEqual(node.resolve(self.FS).status, NodeStatus.SUCCESS)
        self.assertEqual(self.verbs(), ["daemon-reload", "enable", "start"])
        self.host.calls.clear()
        for _ in range(2):
            self.assertEqual(node.resolve(self.FS).status, NodeStatus.SUCCESS)
        self.assertEqual(self.verbs(), [])

    def test_option_and_source_drift_reconcile(self):
        node = self.node(options="ro,noatime")
        node.resolve(self.FS)

        self.host.mounts["/mnt/my-data"].options = "rw,relatime"
        self.host.calls.clear()
        result = node.resolve(self.FS)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(self.verbs(), ["reload"])

        self.host.mounts["/mnt/my-data"] = LiveMount(
            target="/mnt/my-data", source="/dev/other", fstype="ext4",
            options="ro,noatime", uuid="other",
        )
        self.host.calls.clear()
        result = node.resolve(self.FS)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(self.verbs(), ["restart"])
        self.assertEqual(self.host.mounts["/mnt/my-data"].uuid, "u-1")

    def test_unconverged_live_state_fails(self):
        node = self.node()
        with patch.object(ManagedMount, "observe",
                          staticmethod(lambda target: None)):
            result = node.resolve(self.FS)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("did not converge", result.error)

    def test_replaces_unmarked_unit_for_its_mountpoint(self):
        name = "mnt-my\\x2ddata.mount"
        self.units.install(name, "[Mount]\nWhat=/dev/sdz1\n"
                                 "Where=/mnt/my-data\nType=ext4\n"
                                 "Options=rw\n")
        self.host.mounts["/mnt/my-data"] = LiveMount(
            target="/mnt/my-data", source="/dev/sdz1", fstype="ext4",
            options="rw", uuid="theirs",
        )
        node = self.node()
        with self.assertLogs("zeropoint_agent.nodes.hw.mount", "WARNING"):
            result = node.resolve(self.FS)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertTrue(node.owns(self.units.read(name)))
        self.assertEqual(self.host.mounts["/mnt/my-data"].uuid, "u-1")

    def test_remove_is_repeatable_and_protects_replacement_units(self):
        node = self.node()
        node.resolve(self.FS)
        self.host.calls.clear()
        self.assertEqual(node.remove(self.FS).status, NodeStatus.SUCCESS)
        self.assertEqual(self.verbs(),
                         ["stop", "disable", "daemon-reload"])
        self.assertNotIn("/mnt/my-data", self.host.mounts)
        self.assertEqual(os.listdir(self.units.unit_dir), [])
        self.host.calls.clear()
        self.assertEqual(node.remove(self.FS).status, NodeStatus.SUCCESS)
        self.assertEqual(self.verbs(), [])
        _ops.umount.assert_not_called()

        # A crash left our filesystem mounted without the unit: unmount it.
        node.resolve(self.FS)
        os.unlink(self.units.path(node.unit_name()))
        self.assertEqual(node.remove(self.FS).status, NodeStatus.SUCCESS)
        _ops.umount.assert_called_once_with("/mnt/my-data")

        # Another owner's unit at the mountpoint is never stopped or removed.
        _ops.umount.reset_mock()
        other = self.node("other/mnt")
        other.resolve(self.FS)
        self.host.calls.clear()
        self.assertEqual(node.remove(self.FS).status, NodeStatus.SUCCESS)
        self.assertEqual(self.verbs(), [])
        self.assertTrue(other.owns(self.units.read(node.unit_name())))
        self.assertIn("/mnt/my-data", self.host.mounts)
        _ops.umount.assert_not_called()

    def time_out(self, verb, completes):
        """Make the next ``verb`` time out, after doing it if ``completes``."""
        host = self.host

        def runner(command, timeout=None):
            if command[1] == verb and not runner.fired:
                runner.fired = True
                runner.timeouts.append(timeout)
                if completes:
                    host(command, timeout)
                raise subprocess.TimeoutExpired(command, timeout)
            return host(command, timeout)

        runner.fired = False
        runner.timeouts = []
        self.units.runner = runner
        return runner

    def test_start_timed_out_but_mounted_succeeds_with_warning(self):
        node = self.node()
        self.time_out("start", completes=True)
        with self.assertLogs("zeropoint_agent.nodes.hw.mount", "WARNING") as log:
            result = node.resolve(self.FS)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertIn("timed out after 90s", log.output[0])
        self.assertIn("converged", log.output[0])

    def test_start_timed_out_and_not_mounted_fails_then_retry_converges(self):
        node = self.node()
        self.time_out("start", completes=False)
        result = node.resolve(self.FS)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertTrue(result.error.startswith("timeout: systemctl start"))
        self.assertIn("not mounted", result.error)
        self.assertIsNone(self.host.findmnt("/mnt/my-data"))

        self.host.calls.clear()
        self.assertEqual(node.resolve(self.FS).status, NodeStatus.SUCCESS)
        # The retry resumes: the unit is already installed and enabled.
        self.assertEqual(self.verbs(), ["start"])

    def test_enable_timeout_on_a_slow_disk_is_resolved_from_state(self):
        node = self.node()
        self.time_out("enable", completes=True)
        self.assertEqual(node.resolve(self.FS).status, NodeStatus.SUCCESS)
        self.assertIn(node.unit_name(), self.host.enabled)

    def test_infinite_timeout_and_invalid_timeout(self):
        runner = self.time_out("never", completes=True)
        node = self.node(timeout=-1)
        self.assertEqual(node.resolve(self.FS).status, NodeStatus.SUCCESS)
        self.assertEqual(set(self.host.timeouts), {None})
        self.assertEqual(runner.timeouts, [])
        bad = self.node("fs/bad", "/mnt/bad", timeout=0)
        result = bad.resolve(self.FS)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("-1 (infinite)", result.error)

    def test_remove_timeout_is_decided_from_state_and_retry_completes(self):
        node = self.node()
        node.resolve(self.FS)
        self.time_out("stop", completes=True)

        # Unmounted, but the owned unit still exists: not complete yet.
        result = node.remove(self.FS)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertTrue(result.error.startswith("timeout: systemctl stop"))
        self.assertIsNone(self.host.findmnt("/mnt/my-data"))
        self.assertTrue(self.units.is_installed(node.unit_name()))

        self.assertEqual(node.remove(self.FS).status, NodeStatus.SUCCESS)
        self.assertFalse(self.units.is_installed(node.unit_name()))

        # A timed-out disable that completed after the unit was stopped.
        node.resolve(self.FS)
        self.time_out("disable", completes=True)
        self.assertEqual(node.remove(self.FS).status, NodeStatus.SUCCESS)
        self.assertFalse(self.units.is_installed(node.unit_name()))

    def test_read_only_mount_and_never_writes_the_filesystem(self):
        target = Path(self._dir.name) / "target"
        target.mkdir()
        node = self.node(mountpoint=str(target), options="ro")
        result = node.resolve(self.FS)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertIn("ro", self.host.mounts[str(target)].option_set)
        self.assertEqual(os.listdir(target), [])

        self.host.mounts[str(target)].options = "rw"
        self.host.calls.clear()
        self.assertEqual(node.resolve(self.FS).status, NodeStatus.SUCCESS)
        self.assertEqual(self.verbs(), ["reload"])
        self.assertEqual(os.listdir(target), [])

    def test_rejects_unidentifiable_filesystems_and_bad_paths(self):
        self.assertIn("stable native identifier", self.node().resolve(
            FilesystemResult(filesystem="ext4", device_path="/dev/x"),
        ).error)
        for path in ("relative", "/mnt/../etc", "/"):
            with self.subTest(path):
                result = self.node(mountpoint=path).resolve(self.FS)
                self.assertIn("normalized absolute", result.error)
        self.assertEqual(self.host.calls, [])

    def test_findmnt_reads_the_visible_mount(self):
        stacked = json.dumps({"filesystems": [
            {"target": "/m", "source": "/dev/a", "fstype": "ext4",
             "options": "rw", "uuid": "a"},
            {"target": "/m", "source": "/dev/b", "fstype": "xfs",
             "options": "ro", "uuid": "b"},
        ]})
        with patch.object(_ops, "run",
                          return_value=_ops.RunResult(0, stacked, "")) as run:
            live = findmnt("/m")
        self.assertEqual((live.uuid, live.fstype), ("b", "xfs"))
        self.assertIn("--mountpoint", run.call_args.args[0])
        with patch.object(_ops, "run",
                          return_value=_ops.RunResult(1, "", "")):
            self.assertIsNone(findmnt("/m"))

    def test_discovered_mount_observes_and_never_unmounts(self):
        node = DiscoveredMount(mountpoint="/mnt/a")
        with patch.object(_ops, "is_mounted", return_value=True), \
                patch.object(_ops, "mount") as mount:
            observed = node.resolve(self.FS)
            removed = node.remove(self.FS)
        self.assertEqual(observed.status, NodeStatus.SUCCESS)
        self.assertEqual(observed.output.device_path, "/dev/x1")
        self.assertEqual(removed.status, NodeStatus.SUCCESS)
        for call in (mount, _ops.umount):
            call.assert_not_called()
        self.assertEqual(self.host.calls, [])
        with patch.object(_ops, "is_mounted", return_value=False):
            self.assertEqual(node.resolve(self.FS).status, NodeStatus.ERROR)


class InventoryRunner:
    """Real inventory and filesystem nodes; disk, partition and mount faked."""

    def __init__(self, device_path):
        self.device_path = device_path
        self.mount_inputs = []
        self.removed = []

    def resolve(self, node, input):
        if isinstance(node, Disk):
            return NodeResult.success(DiskResult(stable_id=node.stable_id))
        if isinstance(node, Partition):
            return NodeResult.success(PartitionResult(
                number=node.number, size_mb=node.size_mb,
                stable_id=node.stable_id, device_path=self.device_path,
            ))
        if isinstance(node, DiscoveredMount):
            self.mount_inputs.append(input)
            with patch.object(_ops, "is_mounted", return_value=True):
                return node.resolve(input)
        return node.resolve(input)

    def remove(self, node, input):
        self.removed.append(type(node))
        if isinstance(node, (DiscoveredFilesystem, DiscoveredMount)):
            return node.remove(input)
        return NodeResult.success()


@dataclass
class ImagePartition(INode[None, PartitionResult]):
    path: str = ""

    def resolve(self, input):
        return NodeResult.success(
            PartitionResult(number=1, size_mb=320, device_path=self.path)
        )

    def remove(self, input):
        return NodeResult.success()


if __name__ == "__main__":
    unittest.main()
