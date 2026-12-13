import json
import unittest
from unittest.mock import patch

from zeropoint_agent.hw_probe import HWProbe


class DiskProbeTests(unittest.TestCase):
    @patch.object(HWProbe, "_holders", return_value=[])
    @patch.object(HWProbe, "_mount_device", return_value=None)
    @patch.object(HWProbe, "_mount_options", return_value={})
    @patch.object(HWProbe, "_get_by_id_map")
    @patch("zeropoint_agent.hw_probe.subprocess.run")
    def test_disk_name_uses_vendor_and_model(
        self,
        run,
        get_by_id_map,
        _mount_options,
        _mount_device,
        _holders,
    ):
        get_by_id_map.side_effect = [
            {"/dev/sda": "/dev/disk/by-id/usb-Verbatim_STORE_N_GO"},
            {},
        ]
        run.return_value.stdout = json.dumps({
            "blockdevices": [{
                "name": "sda",
                "type": "disk",
                "size": 16_000_000_000,
                "log-sec": 512,
                "ro": False,
                "rm": True,
                "vendor": "Verbatim",
                "model": "STORE N GO",
                "serial": "",
                "children": [],
            }],
        })

        disks = HWProbe.get_disks()

        self.assertEqual(len(disks), 1)
        self.assertEqual(disks[0].name, "Verbatim STORE N GO")
        self.assertEqual(disks[0].id, "usb-Verbatim_STORE_N_GO")


if __name__ == "__main__":
    unittest.main()
