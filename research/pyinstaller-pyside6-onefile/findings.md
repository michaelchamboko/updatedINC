# Research findings: PyInstaller one-file bundling for the PySide6 UI

Ticket: michaelchamboko/updatedINC#58 — "PyInstaller one-file bundling for PySide6 UI" (label: wayfinder:research)

## Bottom line

- Use **PyInstaller 6.x** (current 6.22.3; supports Python 3.8–3.15, including 3.12) with **`--onefile --windowed`** against `ui/nexq_ui/app.py` (entry `nexq_ui.app:main`), built on **Windows** (PyInstaller is not a cross-compiler).
- No custom PySide6 hook files are required: PyInstaller ships `hook-PySide6.py` plus per-module hooks (`hook-PySide6.QtCore/QtGui/QtWidgets/QtNetwork.py`) and the `pyi_rth_pyside6.py` runtime hook, which together collect hidden imports, Qt DLLs, and plugins automatically. Hooks live in the PyInstaller core and are applied automatically when the matching module is imported.
- **Ship `nexq-core.exe` next to `NexQ-Native.exe`** (outside the archive) and locate it at runtime via `os.path.dirname(sys.executable)`. Do **not** use `__file__` or `sys._MEIPASS` to find the sidecar — in one-file mode both point inside the bootloader's temp extraction folder (`_MEIxxxxxx`), which is deleted on exit.

## Repo context

- UI package: `ui/nexq_ui/` (`app.py`, `overlay/shell.py`), Python 3.12 (`requires-python = ">=3.12,<3.13"`), dependency `PySide6-Essentials>=6.7,<7` (no QtWebEngine — no Chromium/WebView2 deployment needed).
- Entry point: `[project.scripts] NexQ-Native = "nexq_ui.app:main"`; `app.py` builds `QApplication` and shows `OverlayShell`.
- IPC: Facade = localhost TCP JSON lines to the Rust Sidecar (`nexq-core.exe`). Product layout (README.md): `NexQ-Native.exe` (UI) and `nexq-core.exe` (Sidecar), portable zip + installer per release tag. The Facade TCP client itself is not yet implemented in the UI (skeleton stage; t10/t11 on upstream), so the sidecar-location question is forward-looking.

## Hook files

| Hook | What it does | Source |
|---|---|---|
| `hook-PySide6.py` | Base hook. `ensure_single_qt_bindings_package("PySide6")`; hiddenimports `shiboken6`, `inspect`; adds `PySide6.support.deprecated` for PySide6 >= 6.4; binaries = `collect_extra_binaries()` | PyInstaller core, `PyInstaller/hooks/hook-PySide6.py` |
| `hook-PySide6.QtCore.py`, `.QtGui.py`, `.QtWidgets.py`, `.QtNetwork.py` | Per-module hooks via `add_qt6_dependencies(__file__)` → recursive link-time dependency analysis; collects linked Qt DLLs, plugins, translations, and binds dependent Qt python modules as hidden imports | PyInstaller core, `PyInstaller/hooks/hook-PySide6.Qt*.py` |
| `pyi_rth_pyside6.py` | Runtime hook (auto-activated): sets `QT_PLUGIN_PATH = sys._MEIPASS/PySide6/plugins`, `QML2_IMPORT_PATH`, prepends `sys._MEIPASS` to `PATH` (OpenSSL DLL discovery for QtNetwork), creates embedded `qt.conf` if missing | PyInstaller core, `PyInstaller/hooks/rthooks/pyi_rth_pyside6.py` |

No `--additional-hooks-dir` or custom hook is needed for the current UI (pure PySide6 Widgets, no data files). If `.ui`/`.qml`/asset files are added later, use `--add-data` / `datas=` in the spec instead of writing a hook.

## Hidden imports

Provided automatically by the hooks:

- `shiboken6`, `inspect`
- `PySide6.support.deprecated` (PySide6 >= 6.4; our range is >=6.7 so this applies)
- Recursive: `PySide6.QtGui`, `PySide6.QtCore` (pulled in by `QtWidgets`), `PySide6.QtNetwork` once the Facade client imports it.

Explicit `--hidden-import` entries are not required; listing them in the spec is harmless but redundant. Verify after the first build (check the import log / `--debug=imports` output for missing-module warnings).

## Binary includes (Windows x64)

Collected automatically by `add_qt6_dependencies` / `collect_extra_binaries`:

- Qt DLLs: `Qt6Core.dll`, `Qt6Gui.dll`, `Qt6Widgets.dll`, `Qt6Network.dll`, `shiboken6.dll`, plus ANGLE/OpenGL/ICU groups where present.
- **Plugins** (deployed under `PySide6/plugins/<type>/` inside the bundle; the runtime hook points `QT_PLUGIN_PATH` at them):
  - `platforms/` — **mandatory on Windows**; `qwindows.dll` is the QPA plugin. Without it the app fails to launch ("This application failed to start because no Qt platform plugin could be initialized").
  - `styles/` — `qwindowsvistastyle.dll` etc. (needed only if a non-default style is set; collected anyway via the QtGui/QtWidgets "styles" plugin type).
  - `iconengines/`, `imageformats/`, `platformthemes/`, `accessiblebridge/`, `generic/`, `egldeviceintegrations/`, `platforminputcontexts/` (QtGui plugins).
  - `networkaccess/`, `networkinformation/`, `tls/` (Qt6 `QtNetwork` plugins; Qt5's `bearer` plugin does not apply to PySide6/Qt6).
- Extra binaries (all-or-none groups, collected only when present): `libEGL.dll`, `libGLESv2.dll`, optional `d3dcompiler_??.dll`, `opengl32sw.dll`; ICU `icudt??.dll`, `icuin??.dll`, `icuuc??.dll`.
- OpenSSL DLLs for QtNetwork (`libssl-3-x64.dll`, `libcrypto-3-x64.dll` with Qt 6.5+/OpenSSL 3) are collected when the openssl TLS backend is available; the runtime hook prepends `sys._MEIPASS` to `PATH` so QtNetwork finds them. Facade is plain TCP, so TLS is not strictly required.

Not needed: QtWebEngine deployment (resources `.pak` files, webengine process) — `PySide6-Essentials` excludes it.

## sys.executable / __file__ in one-file mode (Facade TCP to the sidecar)

From PyInstaller's run-time information docs:

- `sys.frozen = True`; `sys._MEIPASS` = absolute path of the `_MEIxxxxxx` temp folder where the one-file archive is extracted. Ephemeral: created per launch, deleted on clean exit, left behind on crash/Task Manager kill. Multiple copies can run simultaneously (unique folder names).
- `__file__` of the bundled entry script = absolute path **inside** that temp folder (e.g. `_MEIxxxx/nexq_ui/app.py`). In Python 3.9+ it is always absolute.
- `sys.executable` = path to the **bootloader executable itself** (`NexQ-Native.exe`), i.e. the file the user actually launched. `os.path.dirname(sys.executable)` is the install folder — stable in both one-file and one-folder mode, dev and frozen.
- `sys.argv[0]` = the name/path used to launch (may be relative; follows symlinks).

**Recommendation:** locate the sidecar as `Path(sys.executable).parent / "nexq-core.exe"` (ship it side-by-side in the portable zip), with an optional env override (e.g. `NEXQ_SIDECAR`) and a small fallback search. Never resolve the sidecar relative to `__file__` or `sys._MEIPASS` — those point at the temp extraction directory, not the install directory. The TCP connection itself (127.0.0.1, JSON lines) is unaffected by freezing.

## Recommended build

Spec file (`ui/nexq-ui.spec`), run from `ui/` with the project venv activated:

```python
block_cipher = None

a = Analysis(
    ["nexq_ui/app.py"],
    pathex=["."],
    binaries=[],
    datas=[],          # add ("src", "dest") tuples if .ui/qml/assets are added later
    hiddenimports=[],  # hooks provide shiboken6, inspect, PySide6.support.deprecated automatically
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
...
exe = EXE(
    ...
    name="NexQ-Native",
    console=False,     # --windowed: no console for overlay/tray app
    icon="...",        # optional
    upx=True,
    ...
)
```

Equivalent one-off command:

```
pyinstaller --onefile --windowed --name NexQ-Native nexq_ui/app.py
```

(on Windows, `--add-data` uses `;` as the source/dest separator, not `:`).

Build on Windows with Python 3.12; the UI's `requires-python` is `>=3.12,<3.13` so keep the build interpreter pinned to 3.12. Validate in one-folder mode (`--onedir`) first, then switch to `--onefile`.

## Open questions

1. **Sidecar launch & port discovery.** Who starts `nexq-core.exe` — the UI or an external supervisor (t29 sidecar-supervise is Rust/core scope)? How does the UI learn the Facade port (fixed port, env var, args)? The TCP half works once the address is known; the discovery mechanism is undefined.
2. **Empirical verification.** No Windows machine / Python 3.12 / PySide6-Essentials was available in this session, so no trial build was run. Next step: `pip install pyinstaller` (6.x) in a Python 3.12 venv with `PySide6-Essentials`, run the spec on Windows, confirm the exe launches (no "no Qt platform plugin" error), and the Facade handshake works.
3. **Code signing.** Release binaries are Authenticode-signed via SignPath today (the Tauri installer). A PyInstaller-produced `NexQ-Native.exe` needs its own signing/submission flow before release.
4. **Single instance.** The overlay/tray should run once per user; PyInstaller does not provide this — a named mutex/lock file is needed in the UI.
5. **Antivirus.** One-file bootloaders are frequently heuristic-flagged; test on target machines before shipping.
6. **UPX + Qt DLLs.** UPX compression can trouble some Qt DLLs; if the build fails or crashes, `upx_exclude` the Qt DLLs or disable UPX.
7. **Console vs windowed.** `--windowed` hides stdout/stderr — decide how startup diagnostics reach the user (log file + traceback dialog).

## Sources

- PyInstaller docs: run-time information (sys._MEIPASS, sys.executable, __file__), hooks, operating mode (one-file extraction to `_MEIxxxxxx`) — https://pyinstaller.org/en/stable/
- PyInstaller source (develop branch): `PyInstaller/hooks/hook-PySide6.py`, `PyInstaller/utils/hooks/qt/__init__.py`, `PyInstaller/utils/hooks/qt/_modules_info.py`, `PyInstaller/hooks/rthooks/pyi_rth_pyside6.py` — https://github.com/pyinstaller/pyinstaller
- PyPI: PyInstaller 6.22.3 (requires Python >=3.8, <3.16; depends on pyinstaller-hooks-contrib, pefile/pywin32-ctypes on Windows) — https://pypi.org/pypi/pyinstaller/6.22.3/
- Repo files: `ui/pyproject.toml`, `ui/nexq_ui/app.py`, `README.md`, `docs/specs/nexq-native-rebuild.md`, `docs/adr/0001-rust-sidecar-tcp-json-ipc.md`
