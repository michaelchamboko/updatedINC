#!/usr/bin/env python3
"""Check that a release tag matches the version string(s) the app ships.

The app's version is declared in three places that must agree with each other
and with the release tag:

* core/Cargo.toml        ([package] version) — drives the NSIS installer's
  version, so it is the version string shown by the installed app
* ui/pyproject.toml      ([project] version)  — the Python UI package
* core/tauri.conf.json   ("version")          — the Tauri bundle config

A tag ``v<version>`` is valid only when every declared version equals
``<version>``. This enforces "the version string in the app matches the tag"
(T35). Run from the repo root:

    python scripts/check_version.py --tag v0.1.0-alpha.1
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_VERSION_RE = re.compile(r'^version = "([^"]+)"$', re.MULTILINE)

CARGO = "core/Cargo.toml"
PYPROJECT = "ui/pyproject.toml"
TAURI = "core/tauri.conf.json"


def read_toml_version(text: str) -> str | None:
    """Return the standalone ``version = "..."`` value, or None when absent."""
    match = _VERSION_RE.search(text)
    return match.group(1) if match else None


def read_tauri_version(text: str) -> str | None:
    """Return the ``"version"`` field of a tauri.conf.json document."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def tag_version(tag: str) -> str:
    """Strip a single leading ``v`` from a tag (``v0.1.0-alpha.1`` → ``0.1.0-alpha.1``)."""
    return tag[1:] if tag.startswith("v") else tag


def check(tag: str, root: Path) -> list[str]:
    """Return a problem for every declared version that does not match the tag."""
    wanted = tag_version(tag)
    problems: list[str] = []

    sources = [
        (CARGO, root / CARGO, lambda text: read_toml_version(text)),
        (PYPROJECT, root / PYPROJECT, lambda text: read_toml_version(text)),
        (TAURI, root / TAURI, lambda text: read_tauri_version(text)),
    ]

    for label, path, reader in sources:
        if not path.is_file():
            problems.append(f"{label}: missing")
            continue
        actual = reader(path.read_text(encoding="utf-8"))
        if actual is None:
            problems.append(f"{label}: no version declared")
        elif actual != wanted:
            problems.append(
                f"{label}: declares {actual!r}, tag {tag!r} wants {wanted!r}"
            )

    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a release tag matches the app's declared versions."
    )
    parser.add_argument(
        "--tag",
        default=None,
        help="release tag (defaults to the GITHUB_REF_NAME environment variable)",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="repository root (defaults to the directory above scripts/)",
    )
    args = parser.parse_args(argv)

    tag = args.tag or __import__("os").environ.get("GITHUB_REF_NAME", "")
    if not tag:
        print("check_version: no tag supplied (--tag or GITHUB_REF_NAME)", file=sys.stderr)
        return 2

    root = Path(args.root) if args.root else Path(__file__).resolve().parents[1]
    problems = check(tag, root)
    for problem in problems:
        print(f"check_version: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
