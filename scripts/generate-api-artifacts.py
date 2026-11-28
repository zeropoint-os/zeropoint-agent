#!/usr/bin/env python3
"""Generate OpenAPI documents and language clients from the Agent API."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

import yaml

from zeropoint_agent.server import create_app


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SPEC_DIR = REPO_ROOT / "build" / "api"
DEFAULT_TYPESCRIPT_DIR = DEFAULT_SPEC_DIR / "clients" / "typescript"
LEGACY_TYPESCRIPT_DIR = REPO_ROOT / "webui" / "src" / "api" / "generated"
WEBUI_CLIENT_LINK = (
    REPO_ROOT / "webui" / "node_modules" / "@zeropoint" / "api-client"
)


def _resolve_output(path: str | None, default: Path) -> Path:
    if path is None:
        return default
    candidate = Path(path)
    return candidate if candidate.is_absolute() else REPO_ROOT / candidate


def _write_typescript_package(typescript_dir: Path, version: str) -> None:
    package = {
        "name": "@zeropoint/api-client",
        "version": version,
        "type": "module",
        "types": "./index.ts",
        "exports": {".": "./index.ts"},
    }
    (typescript_dir / "package.json").write_text(
        json.dumps(package, indent=2) + "\n",
        encoding="utf-8",
    )


def _link_webui_client(typescript_dir: Path) -> None:
    WEBUI_CLIENT_LINK.parent.mkdir(parents=True, exist_ok=True)
    if WEBUI_CLIENT_LINK.is_symlink():
        WEBUI_CLIENT_LINK.unlink()
    elif WEBUI_CLIENT_LINK.exists():
        raise SystemExit(
            f"refusing to replace non-symlink path: {WEBUI_CLIENT_LINK}"
        )
    target = os.path.relpath(typescript_dir, WEBUI_CLIENT_LINK.parent)
    WEBUI_CLIENT_LINK.symlink_to(target, target_is_directory=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--spec-dir",
        help="OpenAPI JSON/YAML output directory (default: build/api)",
    )
    parser.add_argument(
        "--typescript-dir",
        help=(
            "Generated TypeScript client directory "
            "(default: build/api/clients/typescript)"
        ),
    )
    args = parser.parse_args()

    spec_dir = _resolve_output(args.spec_dir, DEFAULT_SPEC_DIR)
    typescript_dir = _resolve_output(
        args.typescript_dir,
        DEFAULT_TYPESCRIPT_DIR,
    )
    spec_dir.mkdir(parents=True, exist_ok=True)

    schema = create_app().openapi()
    json_path = spec_dir / "openapi.json"
    yaml_path = spec_dir / "openapi.yaml"
    json_path.write_text(
        json.dumps(schema, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    yaml_path.write_text(
        yaml.safe_dump(schema, sort_keys=False),
        encoding="utf-8",
    )

    generator = REPO_ROOT / "webui" / "node_modules" / ".bin" / "openapi-ts"
    if not generator.exists():
        raise SystemExit(
            "TypeScript generator is not installed; run `npm ci` in webui/"
        )

    if typescript_dir.exists():
        shutil.rmtree(typescript_dir)
    subprocess.run(
        [
            str(generator),
            "-i",
            str(json_path),
            "-o",
            str(typescript_dir),
        ],
        cwd=REPO_ROOT,
        check=True,
    )
    _write_typescript_package(
        typescript_dir,
        str(schema.get("info", {}).get("version", "0.0.0")),
    )
    _link_webui_client(typescript_dir)

    if LEGACY_TYPESCRIPT_DIR.exists():
        shutil.rmtree(LEGACY_TYPESCRIPT_DIR)

    print(f"OpenAPI JSON: {json_path.relative_to(REPO_ROOT)}")
    print(f"OpenAPI YAML: {yaml_path.relative_to(REPO_ROOT)}")
    print(f"TypeScript client: {typescript_dir.relative_to(REPO_ROOT)}")
    print(f"WebUI package link: {WEBUI_CLIENT_LINK.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    main()
