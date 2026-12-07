# Rust Sidecar over localhost TCP with JSON lines

NexQ's UI is Tauri/WebView2 and the Rust crate embeds that shell. We are replacing the UI with PySide6 while keeping the Rust meeting pipeline. We decided the **Sidecar** stays a separate native process and talks to the UI over **127.0.0.1 TCP with JSON-lines** messages, not PyO3 or stdio FFI.

## Considered Options

- **PyO3 extension module** — one process and tight calls, but couples async audio/STT loops to the Python GIL, complicates Windows builds/distribution, and makes the core hard to test without Python.
- **Named pipes / stdio + binary framing** — fine on Windows and faster to encode, but worse to debug and noisier for tests than TCP + JSON.
- **Keep Tauri IPC** — rejected outright: WebView2 is the thing we are removing.

## Consequences

- The UI is a pure client; process death of one side is survivable and testable alone.
- NexQ's existing `AppHandle` `emit` sites become a small event-emit trait feeding TCP push (same shape as current `sherpa_*` JSON-lines sidecars).
- The **Facade** (~30–50 verbs) is the compatibility surface; Tauri's ~351 command names do not leak into the UI.
- Contract fixtures under `src/contracts/fixtures/` stay useful as golden IPC tests against the Facade.
