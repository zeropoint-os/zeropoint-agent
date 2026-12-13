#!/usr/bin/env python3
"""Copy the built WebUI bundle into the package so release builds ship it."""

from __future__ import annotations

import shutil
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = REPO_ROOT / "webui" / "dist"
TARGET = REPO_ROOT / "src" / "zeropoint_agent" / "webui"


def main() -> None:
    if not (SOURCE / "index.html").is_file():
        raise SystemExit(
            f"{SOURCE.relative_to(REPO_ROOT)}/index.html is missing; "
            "run `npm ci && npm run build` in webui/ first"
        )
    if TARGET.exists():
        shutil.rmtree(TARGET)
    shutil.copytree(SOURCE, TARGET)
    staged = sorted(p.name for p in TARGET.iterdir())
    print(f"Staged WebUI into {TARGET.relative_to(REPO_ROOT)}: {', '.join(staged)}")


if __name__ == "__main__":
    main()
