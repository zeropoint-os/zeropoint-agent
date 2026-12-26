"""Reboot node: inhibitor-proof scheduling, truthful pending, boot-ID proof."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from fake_runner import GraphOnlyRunner
from zeropoint_agent.handlers import resolve as resolve_handlers
from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes._systemd import CommandResult
from zeropoint_agent.nodes.system.reboot import REBOOT_COMMAND, Reboot
from zeropoint_agent.server import create_app


class FakeSystemd:
    """Boot ID, transient units, logind inhibitors and the manager job queue.

    ``systemctl reboot`` goes through logind and is held by a delay
    inhibitor (the physical finding); starting ``reboot.target`` directly is
    a manager job that inhibitors cannot hold.
    """

    def __init__(self):
        self.boot = "boot-1"
        self.delay_inhibitor = True
        self.reboot_job = False
        self.units = {}
        self.commands = []
        self.systemd_run = "ok"

    def boot_id(self):
        return self.boot

    def run(self, command):
        command = list(command)
        self.commands.append(command)
        if command[:2] == ["systemctl", "show"]:
            unit = command[2]
            if unit == "reboot.target":
                return CommandResult(0, f"Job={'7' if self.reboot_job else ''}")
            state = self.units.get(unit, {
                "LoadState": "not-found", "ActiveState": "inactive",
                "Result": "success", "ExecMainStatus": "0",
            })
            return CommandResult(0, "\n".join(
                f"{key}={value}" for key, value in state.items()
            ))
        if command[0] == "systemd-run":
            if self.systemd_run == "fail":
                return CommandResult(1, "", "Failed to start transient timer")
            name = next(
                arg.split("=", 1)[1] for arg in command
                if arg.startswith("--unit=")
            )
            if f"{name}.timer" in self.units:
                return CommandResult(1, "", f"Unit {name}.timer already exists")
            if self.systemd_run == "lost":
                return CommandResult(0)
            self.units[f"{name}.timer"] = {
                "LoadState": "loaded", "ActiveState": "active",
            }
            self.units[f"{name}.service"] = {
                "LoadState": "loaded", "ActiveState": "inactive",
                "Result": "success", "ExecMainStatus": "0",
            }
            start = command.index("--property=RemainAfterExit=yes") + 1
            self.scheduled = command[start:]
            if self.systemd_run == "timeout":
                return CommandResult(124, "", "systemd-run timed out after 30s")
            return CommandResult(0, f"Running timer as unit: {name}.timer")
        return CommandResult(127, "", f"unexpected {command}")

    def fire(self, name, *, fail=False):
        """The timer elapses and the service runs the scheduled command."""
        self.units[f"{name}.timer"]["ActiveState"] = "inactive"
        service = self.units[f"{name}.service"]
        if fail:
            service.update(ActiveState="failed", Result="exit-code",
                           ExecMainStatus="1")
            return
        service["ActiveState"] = "active"
        if self.scheduled[1:] == ["reboot"] and self.delay_inhibitor:
            return  # logind holds it: no job, no reboot (physical finding)
        self.reboot_job = True

    def booted(self, boot_id):
        self.boot = boot_id
        self.units.clear()
        self.reboot_job = False

    def ran(self, verb):
        return [c for c in self.commands if c[0] == verb]


class RebootNodeTests(unittest.TestCase):
    def setUp(self):
        self.systemd = FakeSystemd()
        patcher = patch.object(Reboot, "host", self.systemd)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.node = Reboot(request_id="a" * 32, requested_boot_id="boot-1")
        self.unit = self.node.unit_name()

    def test_reboot_survives_a_delay_inhibitor_and_is_proven_by_boot_id(self):
        pending = self.node.resolve(None)

        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT)
        self.assertTrue(pending.output.scheduled)
        self.assertEqual(self.systemd.scheduled, list(REBOOT_COMMAND))
        self.assertNotIn(["systemctl", "reboot"], [
            c[-2:] for c in self.systemd.commands
        ])

        # Repeated same-boot resolves reuse the one unit.
        for _ in range(3):
            self.assertEqual(self.node.resolve(None).status,
                             NodeStatus.PENDING_REBOOT)
        self.assertEqual(len(self.systemd.ran("systemd-run")), 1)

        self.systemd.fire(self.unit)
        self.assertTrue(self.systemd.reboot_job)
        self.assertEqual(self.node.resolve(None).status,
                         NodeStatus.PENDING_REBOOT)

        self.systemd.booted("boot-2")
        self.systemd.commands.clear()
        done = self.node.resolve(None)
        self.assertEqual(done.status, NodeStatus.SUCCESS)
        self.assertEqual(done.output.current_boot_id, "boot-2")
        self.assertEqual(self.systemd.commands, [])

    def test_logind_reboot_would_have_stayed_pending_forever(self):
        """The old ``systemctl reboot`` path under the same inhibitor."""
        self.systemd.units[f"{self.unit}.timer"] = {"ActiveState": "inactive"}
        self.systemd.units[f"{self.unit}.service"] = {"ActiveState": "inactive"}
        self.systemd.scheduled = ["/usr/bin/systemctl", "reboot"]
        self.systemd.fire(self.unit)
        self.assertFalse(self.systemd.reboot_job)

        result = self.node.resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("no reboot job is active", result.error)

    def test_scheduling_failures_are_reported_not_pending(self):
        cases = {
            "fail": "Failed to start transient timer",
            "lost": "failed to schedule reboot",
        }
        for mode, message in cases.items():
            with self.subTest(mode):
                self.systemd.units.clear()
                self.systemd.systemd_run = mode
                result = self.node.resolve(None)
                self.assertEqual(result.status, NodeStatus.ERROR)
                self.assertIn(message, result.error)
                self.assertFalse(result.output.scheduled)

    def test_ambiguous_scheduling_timeout_rechecks_state(self):
        self.systemd.systemd_run = "timeout"
        result = self.node.resolve(None)
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT)
        self.assertTrue(result.output.scheduled)

    def test_failed_reboot_unit_is_reported(self):
        self.node.resolve(None)
        self.systemd.fire(self.unit, fail=True)
        result = self.node.resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("exit-code", result.error)
        self.assertEqual(len(self.systemd.ran("systemd-run")), 1)

    def test_requires_both_boot_ids_and_ignores_empty_request(self):
        self.assertEqual(Reboot().resolve(None).status, NodeStatus.SUCCESS)
        result = Reboot(request_id="b" * 32).resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("boot ID is unknown", result.error)
        self.assertEqual(self.systemd.ran("systemd-run"), [])


class RealRebootRunner(GraphOnlyRunner):
    def resolve(self, node, input):
        if isinstance(node, Reboot):
            return node.resolve(input)
        return super().resolve(node, input)


class RebootApiTests(unittest.TestCase):
    def test_api_preserves_boot_id_and_resolves_after_the_reboot(self):
        systemd = FakeSystemd()
        with tempfile.TemporaryDirectory() as root, \
                patch.dict(os.environ, {
                    "ZEROPOINT_ROOT_PATH": root,
                    "ZEROPOINT_MDNS_ADVERTISE": "0",
                    "ZEROPOINT_SEED_ROOTS": "1",
                }), \
                patch.object(Reboot, "host", systemd), \
                patch.object(resolve_handlers, "current_boot_id",
                             systemd.boot_id):
            app = create_app(node_runner=RealRebootRunner())
            with TestClient(app) as client:
                def settled():
                    for _ in range(300):
                        value = client.get("/api/graph/resolve").json()
                        status = value.get("status", "succeeded")
                        if status in {"waiting", "succeeded", "failed"}:
                            return value
                        time.sleep(0.01)
                    self.fail("Resolve did not settle")

                settled()
                response = client.post("/api/reboot")
                self.assertEqual(response.status_code, 200, response.text)
                waiting = settled()
                self.assertEqual(waiting["status"], "waiting")
                reboot = next(n for n in waiting["nodes"]
                              if n["id"] == "system/reboot")
                output = reboot["result"]["output"]
                self.assertEqual(output["requested_boot_id"], "boot-1")
                self.assertTrue(output["scheduled"])
                self.assertEqual(len(systemd.ran("systemd-run")), 1)

                systemd.fire(output["unit"])
                systemd.booted("boot-2")
                # Re-check after the reboot (as recovery does on restart).
                client.post("/api/graph/resolve/resume")
                done = settled()
                self.assertEqual(done["status"], "succeeded", done)


if __name__ == "__main__":
    unittest.main()
