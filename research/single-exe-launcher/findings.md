# Research: Single .exe launcher for sidecar + UI

Ticket #59 (michaelchamboko/updatedINC#59), label `wayfinder:research`.
Question: how do we produce one .exe that launches both the Rust sidecar
(`nexq-core.exe`, built from `core/Cargo.toml` [[bin]] `name = "nexq"`) and the
PySide6 UI (`NexQ-Native.exe`)?

Two options were posed:
1. Embed the sidecar as a resource in a PyInstaller bundle and extract it to a temp
   folder at launch.
2. Ship side-by-side with a thin launcher .exe that starts both.

This repo's UI packaging is notional today (`ui/pyproject.toml` has a
`NexQ-Native = "nexq_ui.app:main"` script entry but no PyInstaller config). The
feature branches `feat/t29-sidecar-supervise`, `feat/t33-portable-zip-packaging`,
and `feat/t34-installer-packaging` (all on `origin`, not yet on `main`) already
implement a side-by-side shipping model: a `NexQ-Native.bat` launcher, a
`SidecarSupervisor` in Python, a portable zip built by `scripts/package_zip.py`,
and an NSIS installer. Those branches are the reference design this research
assesses against.

## What the product already decides (frozen)

- `docs/NEXQ-NATIVE-DESIGN-FREEZE.md`: name **NexQ Native**, binaries
  `NexQ-Native.exe` + `nexq-core.exe`, Windows x64 v1, process model is Sidecar
  (Rust) + PySide6 UI client, IPC is localhost TCP JSON lines, artifacts per tag
  are a **portable zip + installer**.
- `docs/adr/0001-rust-sidecar-tcp-json-ipc.md`: sidecar is a separate native
  process; UI is a pure client; process death of either side is survivable.
- `docs/specs/nexq-native-rebuild.md` AC 45: "process death of either Sidecar or
  UI to be survivable and visible"; AC 63: "a portable zip and an installer per
  release tag".
- `core/src/facade.rs`: `FacadeTcp::bind_localhost()` binds `127.0.0.1:0`
  (ephemeral, loopback only). `report_port()` prints one stdout line:
  `{"event":"listening","host":"127.0.0.1","port":<N>}`. The parent reads that
  line and connects to the reported port. No fixed port is ever used.
- `core/src/app_paths.rs`: all user data lives under `%APPDATA%` /
  `%LOCALAPPDATA%` keyed by app identifier (`com.nexq.app`) — never the cwd.
- `ui/nexq_ui/sidecar_supervisor.py` (on `feat/t29-sidecar-supervise`): spawns
  the sidecar as a child process, parses the `listening` line for the port,
  surfaces death as `STATUS_EXITED`, and `stop()` terminates then kills the
  child. `default_sidecar_command()` honors `NEXQ_SIDECAR` env, otherwise looks
  for `nexq-core.exe` / `nexq.exe` beside `sys.executable`, then under
  `core/target/{release,debug}` relative to the repo.
- `ui/nexq_ui/app.py` (same branch): without `--port`, the UI starts the
  supervised sidecar, connects to its port, and on exit (`finally`) calls
  `supervisor.stop()`; the tray quit handler calls it too.
- `scripts/package_zip.py`: zip ships `nexq-core.exe`, `onnxruntime.dll` +
  `msvcp140.dll`, `msvcp140_1.dll`, `vcruntime140.dll`, `vcruntime140_1.dll`
  (the sidecar loads ONNX Runtime next to its exe), the `nexq_ui/` package,
  `pyproject.toml`, `README.md`, and `NexQ-Native.bat`.
- `ui/NexQ-Native.bat`: `cd /d %~dp0`, `set NEXQ_SIDECAR=%~dp0nexq-core.exe`,
  `python -m nexq_ui %*`.

## Option 1 — PyInstaller one-file, sidecar embedded as a resource

### Mechanics

- `pyinstaller --onefile` bundles the UI (Python 3.12 + PySide6) into a single
  bootloader `.exe` with an appended archive. `--add-binary nexq-core.exe;.`
  (or a spec `binaries` entry) can also embed the sidecar exe, its DLLs, and any
  other native assets as resources.
- At launch the bootloader extracts everything to a temp folder named
  `_MEIxxxxxx` under `%TEMP%` (overridable with `--runtime-tmpdir`) and sets
  `sys._MEIPASS` to it. The UI code locates the extracted sidecar via
  `sys._MEIPASS\nexq-core.exe`, sets `NEXQ_SIDECAR` to that path, and spawns it
  through the existing `SidecarSupervisor`.
- PyInstaller deletes `_MEIxxxxxx` when the bootloader process exits cleanly.
- PyInstaller supports running bundled binaries: `--add-binary` places the file
  in the bundle and it is extractable at runtime via `sys._MEIPASS`.

### Problems

1. **Temp cleanup is not reliable.** Per PyInstaller's own docs
   ("How the One-File Program Works") and pyinstaller/pyinstaller#2379:
   `_MEIxxxxxx` is removed on clean exit but **left behind on crash or
   Task-Manager kill**. StackOverflow #72697395 reports the same: proper close
   cleans up, a crash leaves extracted files in `%TEMP%`. Since the sidecar is a
   long-lived child that holds its DLLs loaded, its files can also be locked,
   blocking deletion of the temp folder even on a clean UI exit. Residue
   accumulates with every crash — unacceptable for an always-on-tray meeting app.
2. **The sidecar needs its DLLs next to itself.** `nexq-core.exe` loads
   `onnxruntime.dll` (load-dynamic) from its own directory. Embedding the sidecar
   as a binary resource means extracting `nexq-core.exe` *and* `onnxruntime.dll`
   + the 4 MSVC DLLs into the same temp folder so the Windows loader finds them.
   More extracted files = more lock/crash residue.
3. **Startup cost.** One-file decompresses the whole archive on every launch;
   PyInstaller's docs say one-file is "a little slower to start" than one-folder.
   For an app that lives in the tray all day, that tax is paid once per launch,
   but cold start is visibly slower than side-by-side.
4. **Antivirus false positives.** Unsigned PyInstaller one-file exes are
   frequently flagged (the self-extract-and-run-from-temp pattern is malware-like).
   pyinstaller/pyinstaller#6754; general guidance is to build `--onedir` instead,
   or recompile/sign the bootloader. The sidecar itself is a plain Rust exe
   that we already sign via the installer path; wrapping it inside a PyInstaller
   bootloader adds another unsigned blob to scan.
5. **No true benefit over one-folder.** PyInstaller's docs explicitly recommend
   proving the app in one-folder mode first and treating one-file as a
   convenience for small tools, not larger apps. NexQ Native is a large app
   (ONNX Runtime, whisper models, Qt).

## Option 2 — Side-by-side with a thin launcher

### Mechanics

- Ship one folder containing `NexQ-Native.exe` (PyInstaller one-folder UI, or
  a future native UI exe), `nexq-core.exe`, `onnxruntime.dll` + MSVC DLLs, and
  the `nexq_ui/` package (if the UI stays Python).
- A thin launcher starts both. The repo already has one: `NexQ-Native.bat`
  (`cd /d %~dp0`, `set NEXQ_SIDECAR=%~dp0nexq-core.exe`, `python -m nexq_ui`).
  A "thin launcher .exe" variant would be a tiny native stub (Rust/C/C#) that
  resolves its own folder, sets `NEXQ_SIDECAR`, and spawns the UI + sidecar;
  behaviorally identical to the bat, just a real .exe icon target.
- Distribution unit is still one artifact: the portable zip or NSIS installer
  unpacks/installs the whole folder, and the user launches the launcher. To the
  user it is "one app" even though it is multiple files on disk.

### Pros

- No temp extraction, no `_MEIxxxxxx` residue, no DLL-lock cleanup problem.
- Sidecar loads its DLLs naturally from the install folder (already validated
  by the zip/installer packaging tests).
- Fastest startup; easiest debugging (files are visible, not hidden in temp).
- No PyInstaller one-file AV false-positive surface for the sidecar.
- Matches the frozen artifact decision: "portable zip + installer per tag".

### Cons

- Not literally one `.exe` on disk; it is one installable unit. The ticket's
  "one .exe" is only satisfied loosely (one launcher entry point).
- Two exes running means two task-manager entries (already the frozen process
  model; ADR 0001 intentionally keeps them separate).

## Answers to the four questions

### 1. Working directory for the sidecar

**Recommendation: set cwd explicitly to the folder that contains `nexq-core.exe`.**

Rationale:
- The sidecar's user data never comes from cwd: `core/src/app_paths.rs` resolves
  everything from `%APPDATA%`/`%LOCALAPPDATA%` (and temp for tests). cwd only
  matters for loading native DLLs next to the exe and for any relative-path
  inputs.
- `nexq-core.exe` loads `onnxruntime.dll` from its own directory
  (`scripts/package_zip.py` stages the DLLs beside it; `core/src/ort_runtime.rs`
  loads it load-dynamic). Inheriting a random cwd works for DLL loading
  (Windows searches the exe's directory first), but being explicit removes
  ambiguity and makes behavior identical whether launched from the zip, the
  installer, or a temp folder.
- Implementation: the launcher/launcher-bat already does `cd /d %~dp0` before
  spawning the UI, so the UI inherits the install folder as cwd; the supervisor
  should pass `cwd=str(Path(sidecar_exe).parent)` when calling
  `subprocess.Popen` (it currently passes none, so the child inherits the UI's
  cwd — make it explicit).

### 2. Facade TCP port selection

**Keep the current design: ephemeral loopback port, reported over stdout.**

- `FacadeTcp::bind_localhost()` binds `127.0.0.1:0`; the OS picks a free port.
  The sidecar is loopback-only (never a public interface), so it cannot collide
  with other machines and colliding locally is unlikely with an ephemeral port.
- The sidecar prints `{"event":"listening","host":"127.0.0.1","port":N}` to
  stdout (`FacadeTcp::report_port()`), and the supervisor parses that line to
  learn the port before the UI connects (`SidecarLink(port)`). There is no
  fixed port to configure, and no port file/registry needed.
- Race safety: the listener is already bound and accepting when the line is
  printed, so the UI can connect immediately on receipt. Retries/backoff already
  exist in `SidecarLink` for reconnect after restart.
- Do **not** let the UI pick a port and tell the sidecar: the sidecar owns the
  listener, so the sidecar must advertise the port. Do **not** use a fixed
  port (conflicts with other instances or other apps).

### 3. Process lifetime management (does the sidecar shut down if the UI exits?)

**Yes — but only on clean UI exit today; a hard UI crash orphans the sidecar.**

Current behavior (from `feat/t29-sidecar-supervise`):
- The UI owns the sidecar as a child process via `SidecarSupervisor`.
- `app.py`'s `main()` wraps the run in `try/finally` calling `supervisor.stop()`;
  the tray quit handler also calls `make_quit_handler(...)`, which stops the
  supervisor. `stop()` terminates, then kills after a timeout; it is idempotent
  and never reports a deliberate stop as a crash (`STATUS_STOPPED`, not
  `STATUS_EXITED`).
- Sidecar death while the UI lives is surfaced as `STATUS_EXITED` with the
  return code, and the overlay/tray show an "exited" banner; a tray "Restart
  Sidecar" action re-spawns it on a new port and the link re-handshakes
  (`SidecarLink.retarget`).

Gap: if the UI process is killed (Task Manager, crash, power loss), the
`finally` block does not run and the sidecar keeps running as an orphan,
holding the microphone and its port. ADR 0001's "death of one side is survivable"
means the sidecar surviving the UI is acceptable, but a long-running orphan
capturing audio is not.

**Recommendation:**
- Keep the supervisor's clean-exit stop (it covers quit, close, `Alt+F4`).
- Add crash coverage with a Windows **job object** using
  `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`: create the job in the launcher/UI,
  assign the sidecar child to it at spawn; when the UI handle closes for any
  reason (including crash), the OS kills the sidecar automatically. This is the
  standard Windows answer ("Kill child process when parent process is killed",
  StackOverflow #3342941; .NET 11 added `Kill(entireProcessTree: true)` on the
  same mechanism). Job objects are inherited by grandchildren, so any processes
  the sidecar spawns die too.
- Alternative without new native code: a watchdog, but that adds complexity and
  its own lifetime problem; not recommended.

### 4. Cleanup of temp files on exit

**Only applies to Option 1 (embedded sidecar); Option 2 has no temp files.**

- PyInstaller removes `_MEIxxxxxx` on clean bootloader exit, not on crash/kill
  (pyinstaller docs + pyinstaller/pyinstaller#2379). An always-on-tray app that
  crashes would leave one temp folder per crash in `%TEMP%`.
- If Option 1 is used anyway: extract the sidecar + its DLLs to a **dedicated**
  temp folder (not shared with other bundles), record its path, and on UI exit
  stop the sidecar first, then best-effort `shutil.rmtree` the folder. Accept
  that crash residue remains possible and document it; consider a startup-time
  sweep of stale `NexQ`-prefixed temp folders.
- `--runtime-tmpdir` can pin the extraction root, but does not fix the
  crash-residue problem.

## Recommended approach

**Adopt Option 2 (side-by-side + thin launcher) as the shipping model.** It is
what `feat/t29`/`t33`/`t34` already implement, it satisfies the frozen artifact
decision (portable zip + installer per tag), and it cleanly answers all four
questions with no temp extraction. To the user the launcher (bat or thin .exe)
is the single entry point: double-click `NexQ-Native.exe`/launcher, everything
else starts underneath.

Concretely:
1. Keep `NexQ-Native.bat` as the launcher (or replace with a thin native stub
   .exe that does the same: resolve own folder, set `NEXQ_SIDECAR`, spawn
   `python -m nexq_ui` or `NexQ-Native.exe`, spawn `nexq-core.exe` if not
   already running).
2. Make the supervisor's cwd explicit: `cwd=parent of nexq-core.exe`.
3. Keep ephemeral loopback port + stdout `listening` line (no change).
4. Keep clean-exit `supervisor.stop()` via quit handler + `finally` (no change).
5. Add Windows job-object `KILL_ON_JOB_CLOSE` around the sidecar child so a UI
   crash also kills the sidecar (new native work; the `windows` crate already has
   `Win32_System_JobObjects` in `core/Cargo.toml`, and the Rust sidecar already
   references job objects in a comment).

**Option 1 (one-file PyInstaller with embedded sidecar) is not recommended** for
this product: temp cleanup is unreliable on crash, the sidecar's DLLs complicate
extraction, startup is slower, and one-file exes attract AV false positives —
with no compensating benefit since the zip/installer already delivers one
installable unit. It remains the fallback only if a stakeholder insists on a
single `.exe` file on disk; in that case extract the sidecar + DLLs to a
dedicated temp dir and best-effort cleanup on exit, documenting crash residue.

## Open questions

- Does the product require a literal single `.exe` file on disk (e.g. for
  download-page simplicity), or is "one installable unit launched by one
  launcher" sufficient? This decides Option 1 vs Option 2.
- Who owns the job-object implementation: UI (Python, via `pywin32`/`ctypes`)
  or a thin native launcher stub? Adding `pywin32` is a new UI dependency;
  a stub .exe is new build surface.
- Is the `nexq_ui/` Python package shipped loose inside the zip/installer, or
  also PyInstaller-bundled into `NexQ-Native.exe`? This changes the launcher
  (`python -m nexq_ui` vs `NexQ-Native.exe`) but not the sidecar story.
- Should a second instance of the launcher be blocked (single-instance app)?
  The sidecar's ephemeral port allows multiple sidecars, but two UIs capturing
  audio simultaneously is undesirable. `tauri-plugin-single-instance` existed in
  the old GUI feature; no replacement decision yet.

## Sources

- Local repo: `docs/NEXQ-NATIVE-DESIGN-FREEZE.md`, `docs/adr/0001-...`,
  `docs/specs/nexq-native-rebuild.md`, `core/src/facade.rs`,
  `core/src/app_paths.rs`, `core/Cargo.toml`,
  `origin/feat/t29-sidecar-supervise:ui/nexq_ui/sidecar_supervisor.py`,
  `origin/feat/t29-sidecar-supervise:ui/nexq_ui/app.py`,
  `origin/feat/t29-sidecar-supervise:ui/tests/test_sidecar_supervisor.py`,
  `origin/feat/t33-portable-zip-packaging:scripts/package_zip.py`,
  `origin/feat/t33-portable-zip-packaging:ui/NexQ-Native.bat`,
  `origin/feat/t34-installer-packaging:core/src/installer_packaging.rs`,
  `origin/feat/t34-installer-packaging:core/nsis/installer.nsi`,
  `origin/feat/t34-installer-packaging:.github/workflows/release.yml`.
- Ticket: https://github.com/michaelchamboko/updatedINC/issues/59
- PyInstaller run-time info: https://pyinstaller.org/en/stable/runtime-information.html
- PyInstaller one-file operation: https://pyinstaller.org/en/stable/operating-mode.html#how-the-one-file-program-works
- PyInstaller temp residue: pyinstaller/pyinstaller#2379
- PyInstaller AV false positives: pyinstaller/pyinstaller#6754
- Windows job object child lifetime: StackOverflow #3342941, #53208;
  .NET `Process.Kill(entireProcessTree: true)` (JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
