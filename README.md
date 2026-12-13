# NexQ Native

Windows meeting assistant rebuilt from **[NexQ](https://github.com/naxhq/NexQ)** (MIT, naxhq). Same meeting pipeline: live dual-stream transcription, answers from your notes, local or cloud models. New shell: a PySide6 floating overlay instead of Tauri 2 / React / WebView2.

This repository is a hard fork of `naxhq/NexQ`. MIT license and naxhq copyright on copied files are kept. Product name is **NexQ Native**; it is NexQ with a native UI, not a separate product.

## Target

Windows x64. Binaries: `NexQ-Native.exe` (UI) and `nexq-core.exe` (Rust Sidecar). Portable zip and installer per release tag.

## How it works

| Piece | Role |
|---|---|
| Rust Sidecar (`core/`) | Audio capture, dual-stream STT (You / Them), SQLite RAG, LLM routing |
| PySide6 UI (`ui/`) | Floating overlay, launcher, settings, system tray |
| Facade | Localhost TCP JSON-lines. The only product test seam |

The UI never captures audio or calls model providers.

## Docs

- [Design freeze](docs/NEXQ-NATIVE-DESIGN-FREEZE.md) — product and architecture decisions
- [Glossary](GLOSSARY.md) — binding vocabulary
- [Spec](docs/specs/nexq-native-rebuild.md) — rebuild plan and slices
- [ADR 0001](docs/adr/0001-rust-sidecar-tcp-json-ipc.md) — Sidecar + TCP JSON lines

## Development

Repository layout: `core/` (Rust Sidecar, package `nexq_core`) + `ui/` (PySide6) + `docs/`. The root `Cargo.toml` is the workspace.

```text
core:   cargo test && cargo clippy -- -D warnings   # from repo root or core/
ui:     pytest && pyright
```

See [AGENTS.md](AGENTS.md) for agent and contributor rules. Never commit to `main`; use a feature branch and PR.

Upstream `naxhq/NexQ` is a read-only reference. After the frontend strip this fork does not track upstream automatically.

## License

[MIT](LICENSE). Copyright (c) 2026 Vahid Alizadeh (naxhq/NexQ). Derivative work: NexQ Native.

Third-party components keep their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
