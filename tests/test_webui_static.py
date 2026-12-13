"""Embedded WebUI static-serving regression test."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from zeropoint_agent.server import create_app


class WebUIStaticTests(unittest.TestCase):
    def test_built_webui_is_served_at_root(self):
        with tempfile.TemporaryDirectory() as root:
            webui_dist = Path(root) / "webui-dist"
            webui_dist.mkdir()
            (webui_dist / "index.html").write_text(
                '<!doctype html><title>zeropoint</title><div id="root"></div>',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {
                "ZEROPOINT_ROOT_PATH": root,
                "ZEROPOINT_MODE": "mock",
                "ZEROPOINT_MDNS_ADVERTISE": "0",
                "ZEROPOINT_WEBUI_DIST": str(webui_dist),
                "ZEROPOINT_XDS_PORT": "0",
            }, clear=False):
                with TestClient(create_app()) as client:
                    response = client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn("<title>zeropoint</title>", response.text)
        self.assertIn('<div id="root"></div>', response.text)

    def test_packaged_webui_is_served_outside_checkout(self):
        with tempfile.TemporaryDirectory() as root:
            packaged = Path(root) / "package-webui"
            packaged.mkdir()
            (packaged / "index.html").write_text(
                '<!doctype html><title>packaged</title>', encoding="utf-8",
            )
            (packaged / "index.js").write_text("// bundle", encoding="utf-8")
            env = {
                "ZEROPOINT_ROOT_PATH": root,
                "ZEROPOINT_MODE": "mock",
                "ZEROPOINT_MDNS_ADVERTISE": "0",
                "ZEROPOINT_XDS_PORT": "0",
            }
            cwd = os.getcwd()
            os.chdir(root)
            try:
                with patch.dict(os.environ, env, clear=False), \
                        patch("zeropoint_agent.server.PACKAGED_WEBUI_DIST", packaged):
                    os.environ.pop("ZEROPOINT_WEBUI_DIST", None)
                    with TestClient(create_app()) as client:
                        index = client.get("/")
                        script = client.get("/index.js")
            finally:
                os.chdir(cwd)

        self.assertEqual(index.status_code, 200)
        self.assertIn("<title>packaged</title>", index.text)
        self.assertEqual(script.status_code, 200)


if __name__ == "__main__":
    unittest.main()
