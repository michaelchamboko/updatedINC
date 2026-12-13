# Research: ONNX model download on first launch

**Ticket**: michaelchamboko/updatedINC#60 — "ONNX model download on first launch"
**Label**: `wayfinder:research` (AFK research)
**Branch**: `research/onnx-model-download` (from `main`)

This is a research ticket only — no implementation was requested. The findings below are grounded in the local repo (`core/src/`, `scripts/`, tauri configs) plus the GitHub issue text (fetched directly, no commit/PR exists against it yet).

---

## 1. What needs downloading

Two distinct things:

| Artifact | What it is | How it's obtained today |
|---|---|---|
| ONNX Runtime shared library (`onnxruntime.dll` / `.dylib` / `.so`) | The `ort` crate backend the sidecar loads to run ONNX models | `scripts/fetch-onnxruntime.mjs` stages it into `core/ort/` at **build time**; tauri config bundles it as an app resource |
| STT models | Transducer/encoder-decoder/offline ONNX models the Rust sidecar STT providers actually run | Downloaded at **runtime** into the app data dir by `ModelManager` (`core/src/stt/local_engines/mod.rs`) |

The ticket is about the second item (STT models), but the first item (fetch-onnxruntime.mjs) is explicitly in scope: "The sidecar currently fetches ONNX via scripts/fetch-onnxruntime.mjs — adapt or replace for the packaged app."

---

## 2. Download URLs and checksums for each model

All STT model metadata lives in `core/src/stt/local_engines/model_registry.rs`. Each `ModelDefinition` carries `download_url`, `sha256`, `size_bytes`, `filename`, `is_archive`. SHA-256 is pinned on every entry and enforced in `downloader.rs` (verified before the temp file is renamed into place).

### 2.1 ONNX Runtime library (build-time, fetch-onnxruntime.mjs)

`scripts/fetch-onnxruntime.mjs:32` pins `ORT_VERSION = "1.24.2"`. Two sources per platform, primary = Microsoft's GitHub release archive, fallback = the official `microsoft.ml.onnxruntime` NuGet package. Both pinned by SHA-256; a checksum mismatch fails closed (never falls back on integrity failure).

| Platform | Primary URL | SHA-256 | Fallback (NuGet) SHA-256 |
|---|---|---|---|
| win32 | `https://github.com/microsoft/onnxruntime/releases/download/v1.24.2/onnxruntime-win-x64-1.24.2.zip` | `8e3e9c826375352e29cb2614fe44f3d7a4b0ff7b8028ad7a456af9d949a7e8b0` | `782564d3d68e87269ea1812cc94710ad06fe014faf093f01a6f89d0bd58719d3` (the .nupkg itself) |
| darwin | `https://github.com/microsoft/onnxruntime/releases/download/v1.24.2/onnxruntime-osx-arm64-1.24.2.tgz` | `0af4fa503e8ea285245b47ee42d0a7461b8156a81270857da0c1d4ecf858abde` | same NuGet package |
| linux | `https://github.com/microsoft/onnxruntime/releases/download/v1.24.2/onnxruntime-linux-x64-1.24.2.tgz` | `43725474ba5663642e17684717946693850e2005efbd724ac72da278fead25e6` | same NuGet package |

Note: macOS 1.24.2 is arm64-only (Apple Silicon) per `scripts/fetch-onnxruntime.mjs:212-216`; x86_64 macOS is unsupported.

### 2.2 STT models (runtime, ModelManager)

Sources are `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/...` (sherpa-onnx builds) and HuggingFace (GigaAM, Orukeet — both pinned to a full 40-char commit, per registry tests). Every entry has a lowercase SHA-256 (enforced by tests `model_registry.rs:803-818`).

**Sherpa-ONNX streaming transducer models** (engine `sherpa_onnx` / `ort_streaming`, archives `.tar.bz2`, extracted to a dir named by `filename`). Each archive contains `encoder.onnx`, `decoder.onnx`, `joiner.onnx`, `tokens.txt` (discovered by `model_discovery.rs:24-88`).

| model_id | download_url | sha256 | size_bytes |
|---|---|---|---|
| `streaming-zipformer-en-20M` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-en-2023-06-26.tar.bz2` | `639e25b578e9e997131402199419c13a941f8e4e198e2da1ce57dbf5cf401282` | 310,414,022 |
| `streaming-zipformer-en-compact` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-en-20M-2023-02-17.tar.bz2` | `9c559283e8498d3fe95913c79ca1cb454bb26281ac2b102b41306c7d752765d9` | 127,887,156 |
| `streaming-zipformer-multi` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-multi-zh-hans-2023-12-12.tar.bz2` | `865308b30fba262182225f7e55ebb02a092566fe25dd6a78ec9dfeb7425dc7ba` | 310,380,628 |
| `sense-voice-small` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2` | `f6b2a72ebcb1ac7a764d4cfccd886e6bcb2a95c4657c2199d0ba95ed4b9ea71a` | 1,047,870,769 |

**ORT Streaming** (engine `ort_streaming`, same sherpa-onnx archives, loaded in-process via the `ort` crate):

| model_id | download_url | sha256 | size_bytes |
|---|---|---|---|
| `zipformer-en-20M` | same as `streaming-zipformer-en-20M` above | `639e25b5...1282` | 310,414,022 |
| `zipformer-en-compact` | same as `streaming-zipformer-en-compact` above | `9c559283...75d9` | 127,887,156 |
| `nemotron-speech-streaming-en-0.6b-560ms` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemotron-speech-streaming-en-0.6b-560ms-int8-2026-04-25.tar.bz2` | `78e2b79fcf7271553a74402a76b771b09ea40117a39566a79f52235b23db6358` | 463,945,051 |
| `nemotron-3.5-asr-streaming-0.6b-560ms` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemotron-3.5-asr-streaming-0.6b-560ms-int8-2026-06-11.tar.bz2` | `c6bf5e0df765f9d5b43bc9e0536d4b4b3e7d40bdf5ecf13e45f134c51c05ae3a` | 475,271,763 |

**Parakeet TDT** (engine `parakeet_tdt`, offline archives, `model.int8.onnx` + `tokens.txt`):

| model_id | download_url | sha256 | size_bytes |
|---|---|---|---|
| `parakeet-tdt-0.6b-v3-int8` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8.tar.bz2` | `1495e91b59d7fc53ddca91f3431758ec99f8fa253fdb0e1e851be0f72b14b0f9` | 487,587,840 |
| `orukeet-v0.1.0-int8` | `https://huggingface.co/oruk/orukeet/resolve/55a984d46f68323301837194ce647c702f55facc/onnx/sherpa-onnx-orukeet-v0.1.0-int8.tar.bz2` | `f9191f30178cc9122ce2f023bf9fefafc822028307b0efa4caff645ba3fe8d0a` | 486,807,585 |
| `parakeet-tdt-ctc-110m-int8` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemo-parakeet_tdt_ctc_110m-en-36000-int8.tar.bz2` | `17f945007b52ccd8b7200ffc7c5652e9e8e961dfdf479cefcabd06cf5703630b` | 104,857,600 |

**Other local engines** (for completeness, same registry pattern):

| engine | model_id | download_url | sha256 |
|---|---|---|---|
| `whisper_cpp` | tiny/base/small/medium/distil-large-v3/large-v3-turbo | `https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-*.bin` | pinned per entry (e.g. tiny `be07e048...1b21`) |
| `gigaam` | `gigaam-v4-stream-int8` | `https://huggingface.co/Tdhdcd/gigaam-v4-rnnt-stream-int8-onnx/resolve/8bfa195d.../gigaam-v4-rnnt-stream-int8.tar` | `819f8f3bf414c6316543119b3658c8d30d5eac038205f961d08c19518ade13a5` |
| `diarization` (speaker) | `campplus-en-voxceleb` | `https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx` | `98daf9bcf1c8abf3db374fec4c27a5eda7c58705bb3f180d057b085a72a88bb5` |

What the sidecar actually needs per provider (`sherpa_sidecar.rs:106-125`): `--encoder/--decoder/--joiner/--tokens` from a transducer model dir. Offline (`sherpa_offline.rs:448-478`): `--sense-voice-model` or `--nemo-ctc-model` + `--tokens`. ORT streaming loads the same transducer archives in-process (`ort_streaming.rs:1649-1652` references `encoder.onnx` / `encoder.int8.onnx`).

---

## 3. Where models are stored (app data dir)

`core/src/lib.rs:322-325`:

```rust
let models_dir = app_data_dir.join("models");
let model_mgr = stt::local_engines::ModelManager::new(models_dir);
```

`app_data_dir` = Tauri's `app.path().app_data_dir()` (lib.rs:305-308). On Windows that's `%LOCALAPPDATA%\<package>\` (product-name-based); macOS `~/Library/Application Support/<product>`; Linux `~/.local/share/<product>`.

Storage layout, documented at `core/src/stt/local_engines/mod.rs:26`:
- `{app_data_dir}/models/{engine}/{filename}` — one entry per model
- For archive models (`is_archive = true`), `filename` is a directory after extraction (e.g. `models/sherpa_onnx/sherpa-onnx-streaming-zipformer-en-2023-06-26/`)
- Non-archive models are a single file (e.g. `models/diarization/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx`)
- Downloads land in a temp file `{dest}.download` first, renamed on success (`downloader.rs:87`, `mod.rs:128`)
- Archive downloads are saved as `{filename}.tar.bz2`, then extracted in place; the `.tar.bz2` is deleted after successful extraction (`mod.rs:235`)
- Staging convention: `.staging-{model_id}` used by OPUS-MT translation manager (`core/src/translation/opus_mt_manager.rs:155`); STT uses the temp-file + extract-in-place approach instead

OPUS-MT translation models use a parallel layout: `{app_data_dir}/models/opus_mt/{model_id}/` (`lib.rs:432`, `opus_mt_manager.rs:19`).

**No models ship pre-bundled.** The tauri configs bundle only the ONNX Runtime library + MSVC runtimes (`tauri.windows.conf.json:5-12`), never STT model files. `model_discovery.rs:25-27` returns `model.dirMissing` if the directory doesn't exist — so on first launch every local STT model is absent until explicitly downloaded.

---

## 4. Retry logic for failed downloads

### 4.1 ONNX Runtime library (JS build-time script)

`scripts/fetch-retry.mjs` — `fetchWithRetry`:
- 5 attempts by default, exponential backoff `delayMs * 2 ** (attempt - 2)` (starts 5s), `fetchWithRetry.mjs:16`
- Retries only on transport errors and HTTP 5xx / 429 (`fetch-retry.mjs:26`); 4xx (except 429) fail at once
- Used by `fetch-onnxruntime.mjs:126,143` for both primary and NuGet fallback sources

### 4.2 STT models (Rust runtime downloader)

`core/src/stt/local_engines/downloader.rs:33-148` — **no retry at all**. A single `client.get(url).send()`; on failure it emits a `model_download_progress` event with status `"error"` and returns a `UserError`. The caller (`ModelManager::download_model`, mod.rs:160-194) logs the error and emits `DownloadFailure`. This is a genuine gap vs. the ticket's "retry logic for failed downloads" requirement — the JS side retries; the Rust side doesn't.

OPUS-MT manager (`opus_mt_manager.rs:308-356`) likewise does a single request with no retry.

---

## 5. Progress reporting to the user

`core/src/stt/local_engines/downloader.rs:13-20` defines `DownloadProgress`:

```rust
pub struct DownloadProgress {
    pub engine: String,
    pub model_id: String,
    pub downloaded_bytes: u64,
    pub total_bytes: u64,
    pub percent: f32,
    pub status: String, // "downloading" | "verifying" | "complete" | "error" | "cancelled"
}
```

Emitted as a typed IPC event `model_download_progress` (`downloader.rs:54-64`):
- `"downloading"` — emitted at start (0/total) and every ~100 KB (`downloader.rs:92,110`)
- `"verifying"` — during SHA-256 check (`downloader.rs:122`)
- `"complete"` — 100%, emitted by `ModelManager` after extract for archives or immediately for single files (`mod.rs:197-248, 294-307`)
- `"error"` — on HTTP/hash/write/extract failure (`downloader.rs:78,127`)
- `"cancelled"` — when the cancel flag is set (`downloader.rs:98`)

`DownloadFailure` flattens the progress plus a coded `UserError` (`downloader.rs:25-30`), so the UI can show a localized reason.

Commands that drive it (`core/src/commands/model_commands.rs`):
- `download_local_stt_model(engine, model_id)` — starts the download, returns immediately (progress via events)
- `cancel_model_download(engine, model_id)` — sets the cancel flag
- `delete_local_stt_model(engine, model_id)` — removes from disk
- `list_local_stt_engines()` — serializes `EngineWithStatus` including `is_downloaded` per model (`mod.rs:350-376`)

There is no persisted "download this on first launch" policy: nothing in `lib.rs` startup auto-downloads a model, and there's no onboarding/wizard that triggers STT model downloads (searched `core/src` for `first_launch|onboard|wizard|first_run` — only unrelated test fixtures). The UI decides what to offer; the sidecar exposes status via events.

---

## 6. Does the Facade expose a verb for model download status?

**No.** `core/src/facade.rs:113-131` dispatches exactly two verbs: `handshake` and `ping`. Anything else — including `start_meeting` — returns `{"ok":false,"error":{"code":"unknown_verb",...}}` (tested at facade.rs:488-495). `FacadeConn::push_event` (facade.rs:390-394) can push typed `Event` lines on the TCP connection, but nothing pushes model-download progress through the Facade today.

Model download is a **Tauri command** surface, not a Facade verb:
- `download_local_stt_model`, `cancel_model_download`, `delete_local_stt_model`, `list_local_stt_engines` (`model_commands.rs:21-95`)
- Progress arrives as the `model_download_progress` event on the Tauri event bus, consumed by the PySide6 UI through the existing Tauri binding

So the answer to the ticket's question is: **the Facade does not expose a verb for model download status**, and adding one would be a design decision (the status is event-driven, not request/response, which fits the Facade's `Event` push type better than a verb).

---

## 7. fetch-onnxruntime.mjs in the packaged app

`fetch-onnxruntime.mjs` is a **build-time staging script**, not a first-launch runtime downloader:
- It writes into `core/ort/` next to the crate (`fetch-onnxruntime.mjs:106-108`) and is gated by a `.version` stamp (`isCurrent`, lines 111-114) so it's idempotent
- `tauri.windows.conf.json:5-12` bundles the staged `ort/onnxruntime.dll` + MSVC runtimes as app resources
- It runs on the developer/CI machine (or during packaging), using system `tar`/`unzip` and (on Windows) the locally installed Visual Studio redist to copy the MSVC DLLs (`stageVcRuntime`, lines 267-279) — that last step cannot run inside a packaged app on a user's machine

For the packaged app, the ONNX Runtime library should **remain a build-time bundled resource** (it already is). No adaptation of fetch-onnxruntime.mjs to runtime is needed for the library itself; adapting it to run on first launch would break the MSVC-runtime step (requires VS install) and the system-tool extraction. STT models, by contrast, belong in the app data dir and are downloaded at runtime by the existing Rust `ModelManager` — that path is the right place to add first-launch download behaviour if desired, not fetch-onnxruntime.mjs.

---

## 8. Recommended approach

Keep the existing, tested architecture and add only what's missing for first launch:

1. **Store models where they already go**: `{app_data_dir}/models/{engine}/{filename}` (`core/src/stt/local_engines/mod.rs:26`). Do not invent a second location.
2. **Reuse the registry**: all URLs + SHA-256 checksums are already pinned in `core/src/stt/local_engines/model_registry.rs`. The downloader verifies SHA-256 before finalizing (`downloader.rs:121-131`).
3. **Add retry to the Rust downloader** (`downloader.rs`): wrap the `client.get(url).send()` in the same bounded retry + backoff as `scripts/fetch-retry.mjs` (5 attempts, exponential backoff, retry 5xx/429/transport, fail fast on 4xx). This closes the one real gap vs. the ticket.
4. **Progress stays event-driven**: `model_download_progress` with `DownloadProgress` (percent, status) is already implemented and consumed by the UI. No Facade verb is needed; if the PySide6 UI wants to poll status over the TCP Facade, expose a `model_download_status` event push rather than a request/response verb (matches `FacadeConn::push_event`).
5. **First-launch trigger is a product decision**: no code auto-downloads a STT model today. Pick one default streaming model (e.g. `zipformer-en-compact` for English, smallest at ~122 MB) and, on first launch, offer/download it through `download_local_stt_model`. Do not silently download multi-hundred-MB models without user consent — surface it in the onboarding/settings flow.
6. **Leave fetch-onnxruntime.mjs as-is** (build-time). Do not port it to run inside the packaged app; the MSVC-runtime step can't run there and the library is already bundled via tauri resources.

Files to touch if this is implemented later: `core/src/stt/local_engines/downloader.rs` (retry), possibly `core/src/stt/local_engines/mod.rs` (first-launch default), `core/src/facade.rs` (only if a verb/push is explicitly wanted).

---

## 9. Open questions

- **Default first-launch model**: which STT model (if any) should download automatically on first launch, and is user consent required before a ~122 MB–1 GB download? No product decision exists in the repo yet.
- **Facade verb vs event**: the ticket asks "whether the Facade exposes a verb for model download status" — it doesn't. Should one be added, or is the existing `model_download_progress` Tauri event sufficient for the PySide6 UI?
- **Checksum freshness**: the registry SHA-256 values were not independently re-verified against the live k2-fsa/HuggingFace URLs (GitHub API was rate-limited during this research, 403 on `api.github.com`). Recompute before shipping any change that pins a new version.
- **ORT version bump**: `fetch-onnxruntime.mjs` pins ORT 1.24.2; the `ort` crate target is noted as `>= 1.24` (line 30-31). Any bump requires new checksums for all archives.
- **macOS/x86_64**: ORT 1.24.2 is arm64-only for macOS — Intel Macs cannot run the bundled library (error raised at fetch-onnxruntime.mjs:212-216).

---

## Sources consulted (all local)

- `scripts/fetch-onnxruntime.mjs` — ORT library staging, versions, URLs, checksums, retry, primary/fallback
- `scripts/fetch-retry.mjs` — retry/backoff policy
- `core/src/stt/local_engines/model_registry.rs` — all STT model URLs, SHA-256, sizes, metadata + tests enforcing them
- `core/src/stt/local_engines/mod.rs` — `ModelManager`, storage layout, download/extract/cancel/delete, `is_model_downloaded`
- `core/src/stt/local_engines/downloader.rs` — `DownloadProgress`, SHA-256 verification, temp+rename, extraction, **no retry**
- `core/src/stt/local_engines/model_discovery.rs` — files each model needs (encoder/decoder/joiner/tokens; model.onnx+tokens.txt)
- `core/src/stt/sherpa_sidecar.rs` — sidecar provider args (encoder/decoder/joiner/tokens)
- `core/src/stt/sherpa_offline.rs` — offline provider args (model.onnx/int8 + tokens), binary not downloaded by NexQ
- `core/src/stt/ort_streaming.rs` — in-process ort usage, model file references
- `core/src/commands/model_commands.rs` — Tauri commands for download/cancel/delete/list
- `core/src/facade.rs` — only `handshake`/`ping` verbs; `push_event` for events
- `core/src/lib.rs:305-325, 432-449` — app_data_dir, ModelManager and OpusMtManager construction
- `core/tauri.windows.conf.json` — bundled resources (ort DLLs + MSVC runtimes, not STT models)
- GitHub issue #60 (fetched via github.com/michaelchamboko/updatedINC/issues/60) — ticket text matches this assignment
