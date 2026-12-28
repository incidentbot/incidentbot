#!/usr/bin/env python3
"""Set the newest supported Python, used by the image and by CI.

The oldest supported version is set by hand in pyproject.toml, ruff.toml and the
CI test matrix, because raising it drops support for people who still use it.
"""

import re
import sys
from pathlib import Path

TARGETS = {
    "Dockerfile": r"(?m)^(ARG PYTHON_VERSION=)\d+\.\d+\.\d+$",
    ".github/workflows/ci.yml": r'("?)\b3\.\d+\.\d+(?="[\]\s])',
}


def main() -> int:
    if len(sys.argv) != 2 or not re.fullmatch(r"\d+\.\d+\.\d+", sys.argv[1]):
        print("usage: sync_python_version.py <major.minor.patch>")
        return 2

    root = Path(__file__).resolve().parents[1]
    for name, pattern in TARGETS.items():
        path = root / name
        updated, count = re.subn(pattern, rf"\g<1>{sys.argv[1]}", path.read_text())
        if not count:
            raise RuntimeError(f"no Python version found in {name}")
        path.write_text(updated)
        print(f"updated {name} ({count})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
