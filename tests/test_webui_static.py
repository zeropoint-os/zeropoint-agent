"""Embedded WebUI static-serving regression test."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from fake_runner import GraphOnlyRunner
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
                "ZEROPOINT_MDNS_ADVERTISE": "0",
                "ZEROPOINT_WEBUI_DIST": str(webui_dist),
                "ZEROPOINT_XDS_PORT": "0",
            }, clear=False):
                app = create_app(node_runner=GraphOnlyRunner())
                with TestClient(app) as client:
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
            # A stale build in the working directory must never be served.
            stale = Path(root) / "webui" / "dist"
            stale.mkdir(parents=True)
            (stale / "index.html").write_text("<title>stale</title>",
                                              encoding="utf-8")
            env = {
                "ZEROPOINT_ROOT_PATH": root,
                "ZEROPOINT_MDNS_ADVERTISE": "0",
                "ZEROPOINT_XDS_PORT": "0",
            }
            cwd = os.getcwd()
            os.chdir(root)
            try:
                with patch.dict(os.environ, env, clear=False), \
                        patch("zeropoint_agent.server.PACKAGED_WEBUI_DIST", packaged), \
                        patch("zeropoint_agent.server.CHECKOUT_WEBUI_DIST",
                              Path(root) / "no-checkout"):
                    os.environ.pop("ZEROPOINT_WEBUI_DIST", None)
                    app = create_app(node_runner=GraphOnlyRunner())
                    with TestClient(app) as client:
                        index = client.get("/")
                        script = client.get("/index.js")
            finally:
                os.chdir(cwd)

        self.assertEqual(index.status_code, 200)
        self.assertIn("<title>packaged</title>", index.text)
        self.assertEqual(index.headers["cache-control"], "no-cache")
        self.assertEqual(script.status_code, 200)
        self.assertNotIn("cache-control", script.headers)

    def test_stale_or_altered_bundles_are_rejected(self):
        import hashlib
        import json
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        from webui_build_info import StaleBundle, check_bundle

        files = {"index.html": b"<script src=index.abc.js>",
                 "index.abc.js": b"bundle"}

        def built(fingerprint, assets=files):
            manifest = {"version": 1, "source_fingerprint": fingerprint,
                        "assets": {name: hashlib.sha256(data).hexdigest()
                                   for name, data in assets.items()}}
            return {**assets, "build-info.json": json.dumps(manifest).encode()}

        check_bundle("current", built("current"), "current")
        cases = {
            "built from older sources": (built("older"), "is stale"),
            "file changed after build": (
                {**built("current"), "index.abc.js": b"other"}, "differ"),
            "file not from this build": (
                {**built("current"), "index.old.js": b"old"}, "unexpected"),
            "built file missing": (
                {k: v for k, v in built("current").items()
                 if k != "index.abc.js"}, "missing"),
            "no manifest": (files, "no build-info.json"),
        }
        for case, (bundle, message) in cases.items():
            with self.subTest(case), self.assertRaises(StaleBundle) as raised:
                check_bundle(case, bundle, "current")
            self.assertIn(message, str(raised.exception))

    def test_source_fingerprint_tracks_webui_and_api_inputs(self):
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import webui_build_info

        base = webui_build_info.source_fingerprint(lambda: b"{}\n")
        self.assertEqual(base,
                         webui_build_info.source_fingerprint(lambda: b"{}\n"))
        self.assertNotEqual(
            base, webui_build_info.source_fingerprint(lambda: b"{ }\n"))
        with tempfile.TemporaryDirectory(
                dir=webui_build_info.REPO_ROOT / "webui" / "src") as extra:
            (Path(extra) / "new.ts").write_text("export {};\n")
            self.assertNotEqual(
                base, webui_build_info.source_fingerprint(lambda: b"{}\n"))

    def test_webui_has_no_node_kind_specific_confirmation_logic(self):
        """Confirmation is schema-driven: the UI never names it or the
        destructive node kinds that require it."""
        import re

        from zeropoint_agent.handlers import NODE_REGISTRY

        source = Path(__file__).resolve().parents[1] / "webui" / "src"
        confirmed = [
            short for short, cls in NODE_REGISTRY.items()
            if getattr(cls, "creation_confirmation", None)
        ]
        names = confirmed + [NODE_REGISTRY[short].__name__ for short in confirmed]
        literal = re.compile(
            r"""['"`](?:confirm|%s)['"`]|\.confirm\b(?!\()""" % "|".join(
                map(re.escape, names)),
        )
        offenders = [
            f"{path.relative_to(source)}:{number}: {line.strip()}"
            for path in source.rglob("*.ts*")
            for number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1)
            if literal.search(line)
        ]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
