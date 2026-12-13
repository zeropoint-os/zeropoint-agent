import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.module_installer import build_module_child_plan


class ModulePermissionTests(unittest.TestCase):
    def test_generated_module_children_veto_direct_deletion(self):
        with tempfile.TemporaryDirectory() as root:
            checkout = Path(root) / "checkout"
            checkout.mkdir()
            with (
                patch(
                    "zeropoint_agent.module_installer."
                    "_shallow_clone_for_inspection",
                    return_value=checkout,
                ),
                patch(
                    "zeropoint_agent.module_installer.parse_variables_tf",
                    return_value=[],
                ),
                patch(
                    "zeropoint_agent.module_installer.parse_outputs_tf",
                    return_value=[],
                ),
            ):
                plan = build_module_child_plan(
                    "example",
                    "https://example.invalid/module.git@"
                    "0123456789abcdef0123456789abcdef01234567",
                )

        self.assertTrue(plan.specs)
        self.assertTrue(all(spec.perms[2] == "-" for spec in plan.specs))


if __name__ == "__main__":
    unittest.main()
