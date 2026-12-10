//! Installer packaging contract (T34): what the Windows NSIS installer
//! ships and declares. Hermetic checks on the files CI builds the
//! installer from; the installer itself is compiled by makensis in CI /
//! release, not here.

use std::path::{Path, PathBuf};

fn nsis_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("nsis")
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("..")
}

fn ort_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("ort")
}

#[test]
fn installer_declares_a_start_menu_entry() {
    let text = std::fs::read_to_string(nsis_dir().join("installer.nsi"))
        .unwrap_or_else(|_| panic!("missing installer.nsi"));
    assert!(text.contains("MUI_STARTMENU_WRITE_BEGIN"));
    assert!(text.contains("CreateOrUpdateStartMenuShortcut"));
}

#[test]
fn installer_creates_an_uninstaller() {
    let text = std::fs::read_to_string(nsis_dir().join("installer.nsi"))
        .unwrap_or_else(|_| panic!("missing installer.nsi"));
    assert!(text.contains("WriteUninstaller"));
}

#[test]
fn installer_native_assets_are_staged_next_to_the_sidecar() {
    for dll in [
        "onnxruntime.dll",
        "msvcp140.dll",
        "msvcp140_1.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
    ] {
        assert!(
            ort_dir().join(dll).is_file(),
            "missing staged asset {dll}"
        );
    }
}

#[test]
fn installer_ships_third_party_notices() {
    assert!(
        repo_root().join("THIRD_PARTY_NOTICES.md").is_file(),
        "missing THIRD_PARTY_NOTICES.md"
    );
}

#[test]
fn tauri_config_references_installer_template_and_release_info() {
    let text = std::fs::read_to_string(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tauri.conf.json"),
    )
    .unwrap_or_else(|_| panic!("missing tauri.conf.json"));
    assert!(text.contains("./nsis/installer.nsi"));
    assert!(text.contains("scripts/nsis-release-info.mjs"));
}
