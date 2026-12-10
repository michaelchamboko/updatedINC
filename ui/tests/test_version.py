"""Version matching (T35): the release tag must match the version string(s)
the app ships, so alpha.1 downloads carry the right version.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from check_version import check  # noqa: E402


def _write(name: str, text: str, root: Path) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_tag_matching_all_declared_versions_passes(tmp_path: Path) -> None:
    _write("core/Cargo.toml", '[package]\nversion = "0.1.0-alpha.1"\n', tmp_path)
    _write("ui/pyproject.toml", '[project]\nversion = "0.1.0-alpha.1"\n', tmp_path)
    _write("core/tauri.conf.json", '{"version": "0.1.0-alpha.1"}\n', tmp_path)

    assert check("v0.1.0-alpha.1", tmp_path) == []
    # The bare version (no leading "v") is accepted too.
    assert check("0.1.0-alpha.1", tmp_path) == []


def test_tag_mismatch_reports_every_stale_file(tmp_path: Path) -> None:
    _write("core/Cargo.toml", '[package]\nversion = "0.1.0-alpha.1"\n', tmp_path)
    _write("ui/pyproject.toml", '[project]\nversion = "0.1.0"\n', tmp_path)
    _write("core/tauri.conf.json", '{"version": "0.1.0-alpha.1"}\n', tmp_path)

    problems = check("v0.1.0-alpha.1", tmp_path)
    assert len(problems) == 1
    assert "pyproject.toml" in problems[0]
    assert "0.1.0" in problems[0]


def test_missing_version_files_are_reported(tmp_path: Path) -> None:
    problems = check("v0.1.0-alpha.1", tmp_path)
    assert len(problems) == 3
    assert {p.split(":")[0] for p in problems} == {
        "core/Cargo.toml",
        "ui/pyproject.toml",
        "core/tauri.conf.json",
    }


def test_all_declared_versions_agree() -> None:
    """The three declared app versions must match each other (and the tag)."""
    problems = check(
        "v0.1.0-alpha.1",
        REPO_ROOT,
    )
    assert problems == [], ", ".join(problems)
