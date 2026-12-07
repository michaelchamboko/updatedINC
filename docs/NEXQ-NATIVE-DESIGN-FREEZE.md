# NexQ Native — design freeze (2026-12-07)

Rebuild of **naxhq/NexQ** (MIT) into a lightweight Windows desktop assistant: keep the Rust meeting pipeline, replace Tauri 2 / React 18 / WebView2 with PySide6. Work lives on GitHub at `michaelchamboko/updatedINC` (public fork of `naxhq/NexQ`, admin = user, currently identical to upstream). Hard fork after the frontend strip.

## Product

| Decision | Choice |
|---|---|
| Name | **NexQ Native** (`NexQ-Native.exe`, `nexq-core.exe`) |
| Scope target | Full NexQ parity (launcher, overlay, settings, workspaces, library, memory, talking points, providers) |
| First release | `alpha.1`: real meeting + dual-stream STT + answers + overlay + tray + stub settings |
| Phasing | Vertical slices published as GitHub Releases; not big-bang |
| Platform | Windows x64 only (v1) |
| Data | Fresh schema (no `nexq.db` migrate in v1) |
| Providers | Full matrix including CLI subscription adapters (Claude CLI etc.) |
| Deferred | Auto-updater, hide-from-screen-share stealth |
| Visual | NexQ design language (`.impeccable.md`: dark-first, warm neutrals, motion earns attention) |
| i18n | English first, Qt `tr()`-ready |

## Architecture

| Decision | Choice |
|---|---|
| Process | **Sidecar** Rust exe + PySide6 UI client |
| IPC | Localhost TCP, JSON lines (see `docs/adr/0001-rust-sidecar-tcp-json-ipc.md`) |
| API | Narrow **Facade** (~30–50 verbs + typed events), not 351 Tauri commands |
| Tray | Python `QSystemTrayIcon`; Rust stays headless (no Tauri tray/window) |
| UI windows | Floating overlay + launcher + settings (all PySide6) |
| Python | 3.12 + PySide6 6.7+, pinned in `pyproject.toml` |
| Footprint | No WebView2; modest installer/RAM (measure, no hard SLA) |

## Repository

| Decision | Choice |
|---|---|
| Remote | `https://github.com/michaelchamboko/updatedINC.git` (public) |
| Local tree | Clone to `C:\Users\micha\updatedINC` (NexQ-native stays read-only upstream reference) |
| Layout | `core/` (Rust sidecar, package `nexq_core`) + `ui/` (PySide6) + `docs/` + LICENSE/NOTICES |
| Strip | Delete React `src/`, Tauri UI glue, `website/`, Vite/TS web configs; keep Rust core (re-homed), useful `docs/`, `scripts/` |
| Git | Feature branch → PR → squash merge to `main`; conventional commits; no direct `main` commits |
| GitHub bar | Source + CI (cargo test/clippy, pytest, typecheck, smoke pack) + Release artifacts |
| Artifacts | Portable zip + installer per tag |
| Upstream | Hard fork; occasional manual cherry-picks only |

## Provenance

MIT. Keep `LICENSE`, `THIRD_PARTY_NOTICES.md`, and naxhq copyright on copied files. README rewritten for NexQ Native (fork is still a NexQ derivative).

## Out of this freeze

No frontend strip, no IPC implementation, no clone/push until the user says **go**.
