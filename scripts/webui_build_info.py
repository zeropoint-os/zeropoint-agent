"""Check that a WebUI bundle was built from the current sources.

``webui/build-info.js`` writes ``build-info.json`` next to the bundle: a
fingerprint of the inputs listed in ``webui/build-inputs.json`` and the
SHA-256 of every emitted file. This module recomputes the fingerprint from
the checkout (the OpenAPI schema from the current backend code, serialized
exactly as ``generate-api-artifacts.py`` writes it) and checks a bundle's
files against its manifest.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
INPUTS = REPO_ROOT / "webui" / "build-inputs.json"
MANIFEST = "build-info.json"


class StaleBundle(SystemExit):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def openapi_bytes() -> bytes:
    from zeropoint_agent.server import create_app

    schema = create_app().openapi()
    return (json.dumps(schema, indent=2, sort_keys=True) + "\n").encode()


def source_fingerprint(openapi: Callable[[], bytes] = openapi_bytes) -> str:
    inputs = json.loads(INPUTS.read_text(encoding="utf-8"))
    files: dict[str, bytes] = {}
    for name in inputs["files"]:
        path = REPO_ROOT / name
        if not path.is_file():
            raise StaleBundle(f"WebUI build input is missing: {name}")
        files[name] = path.read_bytes()
    for directory in inputs["directories"]:
        for path in (REPO_ROOT / directory).rglob("*"):
            if path.is_file():
                files[path.relative_to(REPO_ROOT).as_posix()] = path.read_bytes()
    files[inputs["openapi"]] = openapi()
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(f"{name}\0{_sha256(files[name])}\n".encode())
    return digest.hexdigest()


def check_bundle(label: str, files: Mapping[str, bytes],
                 fingerprint: str) -> dict:
    """Check bundle ``files`` (name -> bytes) against their manifest and the
    current sources' ``fingerprint``; return the manifest."""
    if MANIFEST not in files:
        raise StaleBundle(
            f"{label}: no {MANIFEST}; the WebUI was not built by the current "
            "build (run `npm ci && npm run build` in webui/)")
    manifest = json.loads(files[MANIFEST])
    assets = manifest.get("assets") or {}
    if manifest.get("source_fingerprint") != fingerprint:
        raise StaleBundle(
            f"{label}: WebUI bundle is stale: built from sources "
            f"{str(manifest.get('source_fingerprint'))[:12]}, current sources "
            f"are {fingerprint[:12]}; rebuild it (`npm run build` in webui/, "
            "then scripts/stage-webui.py)")
    present = set(files) - {MANIFEST}
    if present != set(assets):
        raise StaleBundle(
            f"{label}: WebUI files do not match the build manifest "
            f"(missing {sorted(set(assets) - present)}, "
            f"unexpected {sorted(present - set(assets))})")
    altered = [name for name, digest in assets.items()
               if _sha256(files[name]) != digest]
    if altered:
        raise StaleBundle(f"{label}: WebUI files differ from their build: "
                          f"{altered}")
    return manifest


def directory_files(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in directory.rglob("*") if path.is_file()
    }
