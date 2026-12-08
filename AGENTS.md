# NexQ Native — agent instructions

NexQ with a native Windows UI. Rust **Sidecar** owns audio, dual-stream STT, SQLite/RAG, and LLM routing. PySide6 owns the floating overlay, launcher, settings, and tray. Binding vocabulary: [GLOSSARY.md](GLOSSARY.md). Frozen decisions: [docs/NEXQ-NATIVE-DESIGN-FREEZE.md](docs/NEXQ-NATIVE-DESIGN-FREEZE.md). Spec: [docs/specs/nexq-native-rebuild.md](docs/specs/nexq-native-rebuild.md).

## Rules

- Never commit to `main`. Feature branch → PR → squash merge. Conventional commits.
- Keep MIT attribution. Do not strip naxhq copyright from copied files (`LICENSE`, `THIRD_PARTY_NOTICES.md`, source headers).
- One product test seam: **Facade** TCP JSON-lines. Goldens and the fake Sidecar drive UI tests; Rust domain tests stay behind the seam.
- UI never captures audio or calls model providers. Everything goes through the Sidecar.
- Layout: `core/` (`nexq_core`) + `ui/` (Python 3.12 + PySide6) + `docs/`.
- English first; keep strings `tr()`-ready.
- Windows x64 is the v1 target.

## Commands

```text
core:   cargo test, cargo clippy -- -D warnings   # workspace root or core/
ui:     pytest, pyright
smoke:  handshake + one verb + one event + clean exit
```

## Do not

- Reintroduce Tauri, WebView2, React, or the marketing site.
- Push to `naxhq/NexQ` or change the upstream remote on the read-only reference clone.
- Invent scope beyond the freeze, spec, and tickets.
