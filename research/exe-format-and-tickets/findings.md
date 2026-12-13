# Research findings: EXE format (one-file vs side-by-side) and tickets #61–#65

**Branch**: `research/exe-format-and-tickets` (from `main` @ `1cd68059`)
**Status**: research only — no implementation, no PR.
**Tickets in scope**: michaelchamboko/updatedINC #61–#65. Preceding research: #58 (PyInstaller one-file), #59 (single-exe-launcher, branch exists but **no findings written** — see § Q4/gaps), #60 (ONNX model download).

---

## Primary sources consulted

| Source | What it establishes | Verified in this session |
|---|---|---|
| PyInstaller manual, "What PyInstaller Does and How It Does It" — one-file vs one-folder, `_MEIxxxxxx`, crash residue, slower startup | https://pyinstaller.org/en/stable/operating-mode.html | Yes (fetched) |
| PyInstaller manual, "Run-time Information" — `sys._MEIPASS`, `sys.executable`, `__file__` in one-file vs one-folder | https://pyinstaller.org/en/stable/runtime-information.html | Yes (fetched) |
| PyInstaller source hooks (PySide6 collection, `pyi_rth_pyside6.py` runtime hook) | github.com/pyinstaller/pyinstaller | Cited from #58 findings |
| PySide6/Qt for Python 6 Windows deployment | https://doc.qt.io/qtforpython-6/deployment/windows.html | **No — returned 403 (access denied)**. PySide6 bundling behavior below is grounded in the PyInstaller source hooks + #58 findings instead. |
| `core/src/facade.rs` — Facade = localhost TCP JSON lines, `handshake`/`ping` verbs, `push_event`, ephemeral port via `FacadeTcp::bind_localhost()` | local repo | Yes |
| `core/src/stt/local_engines/downloader.rs` — `download_file`: single HTTP GET, SHA-256 verify, temp+rename, **no retry**; `DownloadProgress`/`DownloadFailure` events | local repo | Yes |
| `scripts/fetch-retry.mjs` — `fetchWithRetry`: 5 attempts, exponential backoff, retry 5xx/429/transport, fail-fast on 4xx | local repo | Yes |
| `ui/nexq_ui/sidecar_supervisor.py` (feat/t29–t34) — `default_sidecar_command()`: `NEXQ_SIDECAR` env override, else `Path(sys.executable).parent` then repo `core/target/{release,debug}` | local repo (remote branch) | Yes |
| `ui/NexQ-Native.bat` (feat/t33/t34) — `set NEXQ_SIDECAR=%~dp0nexq-core.exe` then `python -m nexq_ui` | local repo (remote branch) | Yes |
| `ui/nexq_ui/app.py` — entry `nexq_ui.app:main`, builds `QApplication`, shows `OverlayShell` | local repo | Yes |
| `ui/pyproject.toml` — `[project.scripts] NexQ-Native = "nexq_ui.app:main"`, `PySide6-Essentials>=6.7,<7`, Python 3.12 | local repo | Yes |
| `docs/NEXQ-NATIVE-DESIGN-FREEZE.md` — product name NexQ Native, binaries `NexQ-Native.exe` + `nexq-core.exe`, Artifacts: portable zip + installer per tag | local repo | Yes |
| `docs/specs/nexq-native-rebuild.md` — #43 portable zip + installer per tag; #60 release per tag with zip + installer artifacts; two-process Sidecar + PySide6 UI | local repo | Yes |
| `core/src/installer_packaging.rs` + `core/nsis/installer.nsi` (feat/t34) — NSIS installer template, `MAINBINARYSRCPATH`, start menu + uninstaller | local repo (remote branch) | Yes |

---

## Q1 — Single literal `.exe` vs side-by-side folder

### Bottom line

**Deliver side-by-side: a folder containing `NexQ-Native.exe` + `nexq-core.exe` + DLLs, shipped as a portable zip and/or an NSIS installer.** Do **not** deliver one literal `.exe` that embeds the sidecar+DLLs and extracts to temp at launch.

The user's goal — "a single executable file that can be run to make this simple for people who are not technical to install" — is best satisfied at **distribution time** (one download: a portable zip to unzip and double-click, or one NSIS installer `.exe` to run), not by cramming everything into one PyInstaller one-file bootloader.

### Why a single literal `.exe` is not achievable for this architecture

1. **Two-process product.** The design freeze and rebuild spec name two binaries, `NexQ-Native.exe` (PySide6 UI) and `nexq-core.exe` (Rust Sidecar), running as separate processes over localhost TCP (Facade). The Sidecar owns audio, STT, SQLite/RAG, LLM routing, and loads its own native dependencies (ONNX Runtime `onnxruntime.dll`, MSVC runtimes). It must be spawned as a child process (`sidecar_supervisor.py` spawns it via `subprocess.Popen`). There is no way to run a separate Rust process "inside" a PyInstaller one-file archive without extracting it to disk first — and once extracted you already have ≥2 exes + DLLs on disk, so the "single .exe on disk" premise collapses.

2. **PyInstaller one-file extracts to temp at launch.** Per the PyInstaller manual, the one-file bootloader "creates a temporary folder … named `_MEIxxxxxx` … uncompresses the support files and writes copies into the temporary folder" and "deletes the temporary folder" only on clean exit. Costs:
   - **Slower startup** than one-folder ("the single executable is a little slower to start up than the one-folder bundle").
   - **Crash residue:** "`_MEIxxxxxx` … is not removed if the program crashes or is killed (… Task Manager on Windows) … users will lose disk space to multiple `_MEIxxxxxx` temporary folders." A meeting assistant that crashes mid-meeting leaves garbage behind.
   - **DLL locking:** while running, the extracted DLLs are loaded and locked, so the bundle cannot be updated/repaired in place.
   - **Admin escalation risk:** PyInstaller warns not to run one-file exes as administrator because a malicious process with write access to the temp folder could corrupt shared libraries during preparation.

3. **Antivirus false positives on the bootloader.** One-file bootloaders are frequently heuristic-flagged by AV. With a side-by-side folder the UI exe can still be one-file if desired, but the sidecar + Qt/MSVC/onnxruntime DLLs sit unpacked on disk, which is easier to sign/allow-list and far easier to debug when something fails.

4. **`sys.executable` locates the install folder in both modes.** Per PyInstaller's run-time info, in a frozen app "`sys.executable` … is the bootloader … This gives you a reliable way to locate the frozen executable the user actually launched," and "`os.path.dirname(sys.executable)`" is the documented way to find files stored "in the same folder as the executable." Crucially this is true in **both** one-file and one-folder mode, so one-file buys nothing for sidecar location. `__file__` and `sys._MEIPASS` point inside the `_MEIxxxxxx` temp folder (deleted on exit) and must **not** be used to find the sidecar — the #58 findings already establish this.

### What the repo's existing pattern already does

- `sidecar_supervisor.py::default_sidecar_command()` resolves the Sidecar as: `NEXQ_SIDECAR` env override, else `Path(sys.executable).resolve().parent / <nexq-core.exe|nexq-core|nexq.exe|nexq>`, falling back to `core/target/{release,debug}`. This works identically whether the UI is frozen one-file or one-folder, because `sys.executable` is the installed bootloader.
- `ui/NexQ-Native.bat` (feat/t33/t34) sets `NEXQ_SIDECAR=%~dp0nexq-core.exe` and runs `python -m nexq_ui` — a pure side-by-side folder convention: the `.bat`, `nexq-core.exe`, and DLLs all live in one folder.
- The PySide6 entry is `ui/nexq_ui/app.py` → `NexQ-Native = "nexq_ui.app:main"`; PyInstaller hooks collect Qt DLLs/plugins automatically (no custom hook needed for the current Widgets-only UI).

### Recommendation for Q1

Build the UI with PyInstaller as **one-folder (`--onedir`) first** (easier debug, faster startup, "you can see exactly what files PyInstaller collected"), optionally `--onefile` for `NexQ-Native.exe` only if the team wants a single UI file inside the folder. Ship `nexq-core.exe` **beside** it (outside any archive), plus Qt DLLs, `onnxruntime.dll`, and MSVC runtimes. Locate the sidecar at runtime via `Path(sys.executable).parent / "nexq-core.exe"` with `NEXQ_SIDECAR` override — exactly as `sidecar_supervisor.py` already does.

Satisfy the "single file to run" user need with the **portable zip** (unzip → double-click `NexQ-Native.exe`) and/or the **NSIS installer** (one `.exe` installer → installed folder, start menu, uninstaller), per spec #43 and #60.

---

## Q2 — Granularity of #61–#65

| Ticket | Right-sized? | Assessment |
|---|---|---|
| #61 PyInstaller spec | Yes | One well-scoped ticket: write the spec/build recipe, validate a build (one-folder then optional one-file), document the build. Testable (does `NexQ-Native.exe` launch and handshake with `nexq-core`). |
| #62 ONNX retry | Yes | One well-scoped ticket: add bounded retry + exponential backoff to `downloader.rs` mirroring `fetch-retry.mjs` (5 attempts, retry 5xx/429/transport, fail-fast 4xx). Unit-testable against a fake server. |
| #63 single `.exe` launcher | **Name needs retitling** | As literally "single .exe" it conflicts with the Q1 answer (side-by-side, two binaries). Retitle to "Build `NexQ-Native.exe` launcher + ship `nexq-core.exe` side-by-side." Then right-sized: one folder layout, sidecar location logic, smoke pack. |
| #64 NSIS installer | Yes | One distinct artifact (installer.exe, Program Files, start menu, uninstaller). Depends on #63 (needs an exe to install), not #62. |
| #65 portable zip | Yes | One distinct artifact (xcopy-portable folder zip). Depends on #63, not #62; parallel with #64. |

**Not too coarse:** #61–#65 are each a single, completable deliverable. **Not too fine:** none is trivial enough to merge into a neighbor except the optional #61+#63 note in Q4.

---

## Q3 — Blocking edges

The claimed dependency map is **not** correct:

Claimed: #61→nothing; #62→#59; #63→#60; #64→#62; #65→#62.

Problems:
- **#62 → #59:** #62 (ONNX retry in the Rust downloader) is unrelated to #59 (single-exe-launcher UI research). #62 is gated at most by #60 research (already done), not #59.
- **#63 → #60:** #63 (launcher + sidecar layout) is gated by #61 (PyInstaller spec / build recipe) and the Q1 format decision, not by ONNX research #60.
- **#64 → #62 and #65 → #62:** Packaging does not depend on the downloader retry. Both depend on #63 (a built exe to package).

Correct dependency map:

| Ticket | Blocked by | Reason |
|---|---|---|
| #61 PyInstaller spec | nothing | Build recipe; prior research #58/#59 already done. |
| #62 ONNX retry | nothing (research #60 done) | Independent Rust downloader change; unrelated to UI packaging. |
| #63 Launcher + sidecar side-by-side | #61 | Needs the PyInstaller spec/build recipe to produce `NexQ-Native.exe`; gated on Q1 format decision. |
| #64 NSIS installer | #63 | Needs a built exe folder to install. |
| #65 portable zip | #63 | Needs a built exe folder to zip; parallel with #64. |

---

## Q4 — Merge / split

- **#64 (NSIS installer) and #65 (portable zip):** both package the same exe from #63. They are **parallel**, not sequential — neither blocks the other. **Do not merge** them into one ticket unless the team wants a single "packaging" ticket: spec #43/#60 explicitly requires *both* "portable zip **and** installer per release tag," they use different tooling (zip vs `makensis`), and they serve different user needs (xcopy portability vs install-time simplicity with start menu + uninstaller). **Do** fix the blocker: both should depend on #63 only (drop the incorrect #62 edge).
- **#61 (PyInstaller spec) and #63 (launcher):** #63's built `NexQ-Native.exe` is the output of #61's spec executed. They are adjacent and *could* be merged into one ticket ("Build the `NexQ-Native.exe` launcher with PyInstaller"), but keeping "spec/recipe" separate from "built artifact + sidecar integration + smoke pack" is acceptable and not over-engineered. Optional merge, not required.
- **#62 (ONNX retry):** keep separate and independent — it touches the Rust sidecar, not UI packaging.
- **Retitle #63:** from "single .exe launcher" to "Build `NexQ-Native.exe` launcher + ship `nexq-core.exe` side-by-side" to match the Q1 decision.

---

## Recommended final ticket breakdown

| # | Title | Blocked by | Delivers |
|---|---|---|---|
| #61 | PyInstaller spec & build recipe for `NexQ-Native.exe` | nothing | `ui/nexq-native.spec` (+ build docs); one-folder `NexQ-Native.exe` validated (`--onedir` first, `--onefile` optional); build integrated into CI/smoke. |
| #62 | ONNX download retry + backoff | nothing (research #60 done) | `core/src/stt/local_engines/downloader.rs`: bounded retry + exponential backoff mirroring `scripts/fetch-retry.mjs`; unit tests. |
| #63 | Build `NexQ-Native.exe` launcher + ship `nexq-core.exe` side-by-side | #61 | Release folder: `NexQ-Native.exe`, `nexq-core.exe`, Qt DLLs + `onnxruntime.dll` + MSVC runtimes; sidecar located via `Path(sys.executable).parent` with `NEXQ_SIDECAR` override; smoke pack (start → handshake → one verb → clean exit). |
| #64 | Portable zip release artifact | #63 | Zip of the #63 folder; one artifact per release tag. |
| #65 | NSIS installer release artifact | #63 | Rendered `installer.nsi` → installer `.exe` (Program Files, start menu, uninstaller); one artifact per release tag. |

**Execution order:** #61 → #63 → {#64, #65 in parallel}; #62 can run in parallel with #61/#63 (it's on the Rust side and unblocked).

---

## Verification limitations (honest)

- PySide6 Windows deployment page (`doc.qt.io/qtforpython-6/deployment/windows.html` and the deployment index) returned **403** in this session and could not be re-fetched directly. PySide6 bundling behavior is instead grounded in the PyInstaller source hooks (`hook-PySide6.py`, qt module hooks, `pyi_rth_pyside6.py`) cited in #58, which are authoritative for what gets collected.
- No Windows machine with Python 3.12 + PySide6-Essentials was available, so no trial PyInstaller build was run (carried over from #58 open questions). Validate one-folder then one-file on Windows before shipping.
- Research #59 (single-exe-launcher) was never written up — `research/single-exe-launcher/findings.md` does not exist on its branch. This task's findings serve in its place for the format decision.
- Code signing (Authenticode/SignPath) for `NexQ-Native.exe` is out of scope for these tickets but required before release (carried over from #58).

---

## Sources

- PyInstaller manual (v6.22.3): https://pyinstaller.org/en/stable/ — operating-mode.html (one-file/one-folder, `_MEIxxxxxx`, crash residue, startup), runtime-information.html (`sys._MEIPASS`, `sys.executable`, `__file__`, `os.path.dirname(sys.executable)`)
- PyInstaller source: github.com/pyinstaller/pyinstaller — `PyInstaller/hooks/hook-PySide6.py`, `PyInstaller/utils/hooks/qt/`, `PyInstaller/hooks/rthooks/pyi_rth_pyside6.py`
- `scripts/fetch-retry.mjs` — retry/backoff policy (5 attempts, exponential backoff)
- `core/src/stt/local_engines/downloader.rs` — current downloader (no retry), `DownloadProgress`/`DownloadFailure`
- `ui/nexq_ui/sidecar_supervisor.py` — `default_sidecar_command()` (feat/t29–t34)
- `ui/NexQ-Native.bat` — `NEXQ_SIDECAR=%~dp0nexq-core.exe` (feat/t33/t34)
- `ui/nexq_ui/app.py`, `ui/pyproject.toml` — entry point, PySide6-Essentials, Python 3.12
- `docs/NEXQ-NATIVE-DESIGN-FREEZE.md` — two binaries, portable zip + installer per tag
- `docs/specs/nexq-native-rebuild.md` — #43, #60, two-process model
- `core/nsis/installer.nsi`, `core/src/installer_packaging.rs` (feat/t34) — NSIS installer template
