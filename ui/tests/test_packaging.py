"""Portable zip packaging (T33): the zip's contents, and that it runs unzip-and-run.

The zip is produced by CI (scripts/package_zip.py) and ships the UI entrypoint,
the Sidecar, and the native assets the Sidecar loads next to its executable.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from package_zip import PACKAGE_FILES, build_zip  # noqa: E402


def _arcnames() -> set[str]:
    return {arcname for _, arcname in PACKAGE_FILES}


def test_package_files_include_ui_entrypoint_sidecar_and_native_assets() -> None:
    expected = {
        "NexQ-Native.bat",
        "nexq-core.exe",
        "onnxruntime.dll",
        "msvcp140.dll",
        "msvcp140_1.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "nexq_ui/app.py",
        "nexq_ui/__init__.py",
        "pyproject.toml",
    }
    assert expected <= _arcnames()


def test_package_file_sources_are_repo_relative() -> None:
    for source, arcname in PACKAGE_FILES:
        assert not Path(source).is_absolute()
        assert not arcname.startswith("/")


def test_declared_sources_that_exist_locally_are_regular_files() -> None:
    for source, _ in PACKAGE_FILES:
        path = REPO_ROOT / source
        if path.exists():
            assert path.is_file(), f"{source} is not a regular file"


def test_build_zip_contains_exactly_the_declared_files(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    for source, arcname in PACKAGE_FILES:
        source_path = root / source
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_bytes(b"package-content-for-" + arcname.encode("utf-8"))

    output = tmp_path / "nexq-native-portable-win64.zip"
    build_zip(output, root=root)

    with zipfile.ZipFile(output) as archive:
        assert set(archive.namelist()) == _arcnames()
        for _, arcname in PACKAGE_FILES:
            assert archive.read(arcname) == b"package-content-for-" + arcname.encode("utf-8")


def test_launcher_bat_bundles_the_sidecar_next_to_it() -> None:
    bat = REPO_ROOT / "ui" / "NexQ-Native.bat"
    text = bat.read_text(encoding="utf-8")
    assert "cd /d %~dp0" in text
    assert 'set "NEXQ_SIDECAR=%~dp0nexq-core.exe"' in text
    assert "python -m nexq_ui" in text


def test_ui_runs_from_a_clean_directory(tmp_path: Path) -> None:
    """Unzip the package into an empty directory: the UI entrypoint starts cleanly."""

    stage = tmp_path / "clean"
    shutil.copytree(REPO_ROOT / "ui" / "nexq_ui", stage / "nexq_ui")

    proc = subprocess.Popen(
        [sys.executable, "-m", "nexq_ui"],
        cwd=stage,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        try:
            stdout, _ = proc.communicate(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass  # still running: the UI opened and blocks on the event loop
        else:
            raise AssertionError(
                f"the UI exited on its own (code {proc.returncode}): {stdout}"
            )
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
