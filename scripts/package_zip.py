"""Build the portable zip artifact from CI outputs (T33).

The zip ships the UI entrypoint, the Sidecar, and the native assets the
Sidecar loads next to its executable (onnxruntime.dll plus the MSVC
runtime DLLs it depends on). Everything except the release Sidecar and
the staged ONNX Runtime comes straight from the repo, so CI builds the
artifact from CI-produced inputs rather than a laptop build.
"""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# (source path relative to the repo root, path inside the zip).
FIXED_FILES: list[tuple[str, str]] = [
    ("target/release/nexq-core.exe", "nexq-core.exe"),  # Sidecar: `cargo build --release --bin nexq`
    ("core/ort/onnxruntime.dll", "onnxruntime.dll"),  # ONNX Runtime, loaded next to the exe
    ("core/ort/msvcp140.dll", "msvcp140.dll"),  # MSVC runtime DLLs onnxruntime.dll depends on
    ("core/ort/msvcp140_1.dll", "msvcp140_1.dll"),
    ("core/ort/vcruntime140.dll", "vcruntime140.dll"),
    ("core/ort/vcruntime140_1.dll", "vcruntime140_1.dll"),
    ("ui/pyproject.toml", "pyproject.toml"),
    ("ui/README.md", "README.md"),
    ("ui/NexQ-Native.bat", "NexQ-Native.bat"),  # launcher: sets NEXQ_SIDECAR beside itself
]

DEFAULT_OUTPUT = REPO_ROOT / "target" / "release" / "nexq-native-portable-win64.zip"


def _package_files() -> list[tuple[str, str]]:
    """Files declared for the zip, as (repo-relative source, arcname)."""
    files = list(FIXED_FILES)
    package_dir = REPO_ROOT / "ui" / "nexq_ui"
    for source in sorted(package_dir.rglob("*")):
        if (
            source.is_file()
            and "__pycache__" not in source.parts
            and source.suffix.lower() != ".pyc"
        ):
            arcname = "nexq_ui/" + source.relative_to(package_dir).as_posix()
            files.append((source.relative_to(REPO_ROOT).as_posix(), arcname))
    return files


PACKAGE_FILES: list[tuple[str, str]] = _package_files()


def build_zip(output: str | Path, root: Path = REPO_ROOT) -> Path:
    """Package the declared files into `output` and return the zip path.

    Every declared source must exist under `root`; a missing file is a
    packaging error, never a silently incomplete zip.
    """
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for source, arcname in PACKAGE_FILES:
            source_path = root / source
            if not source_path.is_file():
                raise FileNotFoundError(f"package source missing: {source_path}")
            archive.write(source_path, arcname)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the NexQ Native portable zip artifact."
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help="zip file to write (default: target/release/nexq-native-portable-win64.zip)",
    )
    args = parser.parse_args(argv)
    path = build_zip(args.output)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
