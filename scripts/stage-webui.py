#!/usr/bin/env python3
"""Copy the built WebUI bundle into the package so release builds ship it."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from webui_build_info import check_bundle, directory_files, source_fingerprint  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = REPO_ROOT / "webui" / "dist"
TARGET = REPO_ROOT / "src" / "zeropoint_agent" / "webui"


def main() -> None:
    if not (SOURCE / "index.html").is_file():
        raise SystemExit(
            f"{SOURCE.relative_to(REPO_ROOT)}/index.html is missing; "
            "run `npm ci && npm run build` in webui/ first"
        )
    # Refuse a bundle built from other sources than this checkout.
    check_bundle(str(SOURCE.relative_to(REPO_ROOT)), directory_files(SOURCE),
                 source_fingerprint())
    if TARGET.exists():
        shutil.rmtree(TARGET)
    shutil.copytree(SOURCE, TARGET)
    staged = sorted(p.name for p in TARGET.iterdir())
    print(f"Staged WebUI into {TARGET.relative_to(REPO_ROOT)}: {', '.join(staged)}")


if __name__ == "__main__":
    main()
