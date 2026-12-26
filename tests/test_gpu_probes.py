"""AMD/NVIDIA probes run bounded and treat missing or hung tools as absent."""

from __future__ import annotations

import inspect
import unittest
from unittest.mock import patch

from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes._process import BoundedResult
from zeropoint_agent.nodes.system import amd, nvidia

TIMED_OUT = BoundedResult(124, "NVIDIA AMD VGA Driver: 1", "", timed_out=True)
MISSING = BoundedResult(127, "", "No such file", not_found=True)


class GpuProbeTests(unittest.TestCase):
    def test_probes_do_not_use_unbounded_subprocess_run(self):
        for module in (amd, nvidia):
            self.assertNotIn("subprocess.run", inspect.getsource(module))

    def test_timed_out_or_missing_probes_are_absent(self):
        for outcome in (TIMED_OUT, MISSING):
            for module in (amd, nvidia):
                with self.subTest(module=module.__name__, outcome=outcome), \
                        patch.object(module, "run_bounded",
                                     return_value=outcome) as run:
                    self.assertFalse(module._detect())
                    self.assertFalse(module._driver_ok())
                    self.assertEqual(run.call_args.args[1], 5)
            with patch.object(amd, "run_bounded", return_value=outcome):
                self.assertIsNone(amd._version())
                self.assertEqual(amd.AmdGpu().resolve(None).status,
                                 NodeStatus.SKIPPED)
            with patch.object(nvidia, "run_bounded", return_value=outcome):
                self.assertEqual(nvidia._query(), (None, []))
                self.assertEqual(nvidia.NvidiaGpu().resolve(None).status,
                                 NodeStatus.SKIPPED)

    def test_successful_probes_still_detect(self):
        smi = BoundedResult(0, "535.1, RTX, 8192, GPU-1")
        with patch.object(nvidia, "run_bounded", return_value=smi):
            self.assertTrue(nvidia._detect())
            self.assertEqual(nvidia._query()[0], "535.1")
        lspci = BoundedResult(0, "03:00.0 VGA compatible controller: AMD")
        with patch.object(amd, "run_bounded", return_value=lspci):
            self.assertTrue(amd._detect())


if __name__ == "__main__":
    unittest.main()
