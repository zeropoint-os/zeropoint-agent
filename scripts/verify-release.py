#!/usr/bin/env python3
"""Verify release artifacts ship the WebUI, and smoke-test an installed Agent.

    verify-release.py artifacts DIST_DIR VERSION
        Check that the wheel and sdist for VERSION contain the production
        WebUI index and every local asset it references, and that their
        bundle was built from this checkout's sources (build manifest
        fingerprint and per-file hashes).

    verify-release.py smoke VERSION
        Check the installed ``zeropoint-agent`` console script, then start the
        installed Agent (from this interpreter's environment) through
        ``test-agent.py`` — which injects a fake node runner so no Resolve
        touches the host — against a fresh temporary state directory, outside
        any checkout, and check the graph API and that it serves exactly the
        packaged, current WebUI bundle with ``index.html`` uncached.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from webui_build_info import (  # noqa: E402
    check_bundle, directory_files, source_fingerprint,
)

ASSET_RE = re.compile(r"""(?:src|href)=["']?([^"'\s>]+)""")


def local_assets(index_html: str) -> list[str]:
    assets = []
    for ref in ASSET_RE.findall(index_html):
        if "://" in ref or ref.startswith(("//", "#", "data:")):
            continue
        assets.append(ref.lstrip("/"))
    if not assets:
        raise SystemExit("index.html references no local assets")
    return assets


def check_members(label: str, names: set[str], prefix: str) -> None:
    index = f"{prefix}index.html"
    if index not in names:
        raise SystemExit(f"{label}: missing {index}")


def verify_artifacts(dist: Path, version: str) -> None:
    wheel = dist / f"zeropoint_agent-{version}-py3-none-any.whl"
    sdist = dist / f"zeropoint_agent-{version}.tar.gz"
    for path in (wheel, sdist):
        if not path.is_file():
            raise SystemExit(f"missing release artifact: {path}")

    fingerprint = source_fingerprint()
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        prefix = "zeropoint_agent/webui/"
        check_members(wheel.name, names, prefix)
        assets = local_assets(zf.read(f"{prefix}index.html").decode())
        missing = [a for a in assets if f"{prefix}{a}" not in names]
        if missing:
            raise SystemExit(f"{wheel.name}: missing WebUI assets {missing}")
        bundle = {name[len(prefix):]: zf.read(name) for name in names
                  if name.startswith(prefix) and not name.endswith("/")}
    check_bundle(wheel.name, bundle, fingerprint)
    print(f"{wheel.name}: index.html + {assets}, current sources "
          f"{fingerprint[:12]}")

    with tarfile.open(sdist) as tf:
        names = set(tf.getnames())
        prefix = f"zeropoint_agent-{version}/src/zeropoint_agent/webui/"
        check_members(sdist.name, names, prefix)
        missing = [a for a in assets if f"{prefix}{a}" not in names]
        if missing:
            raise SystemExit(f"{sdist.name}: missing WebUI assets {missing}")
        bundle = {member.name[len(prefix):]: tf.extractfile(member).read()
                  for member in tf.getmembers()
                  if member.name.startswith(prefix) and member.isfile()}
    check_bundle(sdist.name, bundle, fingerprint)
    print(f"{sdist.name}: index.html + {assets}, current sources "
          f"{fingerprint[:12]}")


def _get(url: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.headers.get("content-type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("content-type", ""), exc.read()


def _headers(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as resp:
        return {k.lower(): v for k, v in resp.headers.items()}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def smoke(version: str) -> None:
    import zeropoint_agent

    package_dir = Path(zeropoint_agent.__file__).resolve().parent
    print(f"zeropoint_agent imported from {package_dir}")
    packaged = directory_files(package_dir / "webui")
    check_bundle("installed WebUI", packaged, source_fingerprint())
    agent = Path(sys.executable).parent / "zeropoint-agent"
    if not agent.is_file():
        raise SystemExit(f"installed console script not found: {agent}")
    check = subprocess.run(
        [str(agent), "serve", "--help"], capture_output=True, text=True,
    )
    if check.returncode != 0:
        raise SystemExit(f"{agent} serve --help failed:\n{check.stderr}")
    test_agent = Path(__file__).resolve().with_name("test-agent.py")

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="zp-smoke-") as root:
        env = {
            **os.environ,
            "ZEROPOINT_ROOT_PATH": root,
            "ZEROPOINT_SEED_ROOTS": "1",
            "ZEROPOINT_MDNS_ADVERTISE": "0",
            "ZEROPOINT_XDS_PORT": "0",
            "ZEROPOINT_HARDWARE_REFRESH_SECONDS": "3600",
        }
        env.pop("ZEROPOINT_WEBUI_DIST", None)
        proc = subprocess.Popen(
            [sys.executable, str(test_agent),
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 60
            while True:
                if proc.poll() is not None:
                    raise SystemExit(f"agent exited early:\n{proc.stdout.read()}")
                try:
                    if _get(f"{base}/api/health")[0] == 200:
                        break
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise SystemExit("agent did not become healthy within 60s")
                time.sleep(0.5)

            status, ctype, body = _get(f"{base}/")
            html = body.decode()
            if status != 200 or "text/html" not in ctype or 'id=root' not in html.replace('"', ""):
                raise SystemExit(f"GET / -> {status} {ctype}: {html[:200]!r}")
            if body != packaged["index.html"]:
                raise SystemExit("GET / does not serve the packaged index.html")
            cache = _headers(f"{base}/").get("cache-control", "")
            if "no-cache" not in cache:
                raise SystemExit(f"GET / Cache-Control is {cache!r}, not no-cache")
            print(f"GET / -> {status} {ctype}, Cache-Control {cache}")
            for asset in local_assets(html):
                status, ctype, body = _get(f"{base}/{asset}")
                if status != 200 or body != packaged.get(asset):
                    raise SystemExit(
                        f"GET /{asset} -> {status}: not the packaged bundle")
                print(f"GET /{asset} -> {status} {ctype} ({len(body)} bytes)")

            status, _, body = _get(f"{base}/api/meta")
            meta = json.loads(body)
            if status != 200 or meta.get("agent_version") != version:
                raise SystemExit(f"GET /api/meta -> {status}: {meta}")
            print(f"GET /api/meta -> agent_version {meta['agent_version']}")

            status, _, body = _get(f"{base}/openapi.json")
            info = json.loads(body).get("info", {})
            if status != 200 or info.get("version") != version:
                raise SystemExit(f"GET /openapi.json -> {status}: {info}")
            print(f"GET /openapi.json -> info.version {info['version']}")

            status, _, body = _get(f"{base}/api/graph")
            graph = json.loads(body)
            if status != 200 or not isinstance(graph, dict):
                raise SystemExit(f"GET /api/graph -> {status}: {body[:200]!r}")
            print(f"GET /api/graph -> {status} keys={sorted(graph)[:8]}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
    print("smoke test passed")


def main() -> None:
    if len(sys.argv) == 4 and sys.argv[1] == "artifacts":
        verify_artifacts(Path(sys.argv[2]), sys.argv[3])
    elif len(sys.argv) == 3 and sys.argv[1] == "smoke":
        smoke(sys.argv[2])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
