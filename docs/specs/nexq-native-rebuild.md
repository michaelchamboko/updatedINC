## Problem Statement

NexQ already works as a Windows meeting assistant: it captures both sides of a call live, transcribes them with dual-stream STT, and answers questions from the user's own notes and files. That product is worth keeping.

What is not worth keeping is the shell. NexQ is built on Tauri 2, React 18, and WebView2. That stack pulls in a second Chromium process (`msedgewebview2.exe`), a Node frontend toolchain, and a large install/RAM footprint for what is mostly a small always-on-top meeting HUD. Users who want a lightweight desktop assistant end up running a browser inside their meeting tool.

The user wants the same meeting behavior without WebView2. Native Windows UI. Keep the Rust meeting pipeline. Ship something that feels like a real desktop app, not a web page in a frame.

## Solution

**NexQ Native** is that rebuild. The Rust meeting pipeline stays as a **Sidecar** process (`nexq-core.exe`) and still owns audio capture, **Dual-stream** transcription (**You** and **Them**), local SQLite RAG, and LLM routing. A Python PySide6 UI replaces the Tauri/React shell entirely: a **Floating overlay** for the meeting HUD, a **Launcher** for meetings and workspaces, and a settings window. Python owns the system tray.

The UI is a pure client. It never captures audio and never calls model providers. It talks to the Sidecar over localhost TCP with JSON lines, through a narrow **Facade** of roughly 30 to 50 verbs plus typed events (see ADR 0001). The UI never sees NexQ's ~351 Tauri command list.

Scope target is full NexQ parity, including workspaces, library, memory, talking points, and the full provider matrix. Delivery is phased as vertical **Slices**, each tagged as a GitHub Release. The first release is `alpha.1`: a real meeting with dual-stream STT, answers, the floating overlay, the tray, and stub settings.

Platform for v1 is Windows x64 only. Data uses a fresh schema; there is no `nexq.db` migration in v1.

## User Stories

1. As a meeting user, I want the app to capture both sides of a call live, so that I can search and ask about what was said after or during the call.
2. As a meeting user, I want a **Dual-stream** transcript with **You** (microphone) and **Them** (system audio) kept separate, so that I can tell who said what without guessing from one mixed track.
3. As a meeting user, I want each stream to use its own STT engine, language, and mute state, so that a noisy mic does not corrupt the remote party's transcript.
4. As a meeting user, I want a **Floating overlay** that stays on top during the meeting, so that I can see the live transcript without leaving the call window.
5. As a meeting user, I want answers to my questions in the overlay during the meeting, so that I can respond without digging through notes mid-call.
6. As a meeting user, I want answers drawn from my **Workspace** **Library** and **Memory**, so that the assistant uses what I already know about this client or class.
7. As a meeting user, I want **Talking points** in the overlay that I can read while I speak, so that I do not lose my place on a prepared list.
8. As a meeting user, I want talking points to scroll and tick off as **I** speak, so that I can follow the list without manual bookkeeping.
9. As a meeting user, I want to capture **Live notes** during the meeting, so that I can record decisions that are not in the transcript.
10. As a meeting user, I want live notes to feed answers when enabled, so that a fact I just typed is available to the next question.
11. As a meeting user, I want a **Brief** of what the workspace already knows about the current topic, so that I can start a cold call with context instead of a blank slate.
12. As a meeting user, I want to pause and resume the brief mid-meeting, so that I can stop the auto-scroll when the conversation diverges.
13. As a meeting user, I want **Memory** suggestions for people, decisions, facts, and preferences, so that important details stick after the call.
14. As a meeting user, I want memory items saved only when I confirm them, so that unverified guesses never pollute the workspace.
15. As a meeting user, I want each memory item linked to a transcript moment, so that I can check the source later.
16. As a meeting user, I want meetings listed with date, title, and workspace, so that I can find last week's call without searching transcripts first.
17. As a meeting user, I want to open a past meeting and see its full transcript and answers, so that I can prepare for the next call with the same person.
18. As a meeting user, I want to edit transcript lines after the meeting, so that STT mistakes do not become permanent record.
19. As a meeting user, I want to start a meeting from the tray without opening the launcher, so that the overlay is up before the call starts.
20. As a meeting user, I want the tray to show idle vs meeting state at a glance, so that I know whether capture is running.
21. As a meeting user, I want a tray click to show or hide the overlay, so that I can clear my screen without stopping the meeting.
22. As a meeting user, I want a tray action to mute **You** quickly, so that a side conversation stays out of the transcript.
23. As a meeting user, I want the overlay to stay usable if the launcher is closed, so that a long meeting does not depend on a dashboard window.
24. As a workspace owner, I want a **Workspace** per client, class, or project, so that nothing leaks between contexts.
25. As a workspace owner, I want meetings, library files, instructions, memory, and talking points scoped to one workspace, so that a Q&A about Client A never cites Client B.
26. As a workspace owner, I want to create, rename, archive, and delete workspaces, so that my list matches real projects over time.
27. As a workspace owner, I want a **Library** of files and folders indexed for RAG, so that answers can cite my own docs.
28. As a workspace owner, I want to add text snippets to the library without a file, so that quick notes can still be retrieved.
29. As a workspace owner, I want workspace instructions that steer answers, so that tone and constraints follow this client.
30. As a workspace owner, I want to move unfiled meetings into a workspace after the fact, so that a quick capture still lands in the right place.
31. As a workspace owner, I want a workspace chat that answers from library and memory, so that I can prep outside a live meeting.
32. As a workspace owner, I want the chat to show which sources it used, so that I can trust or reject the answer.
33. As a power user, I want a **Launcher** with meetings, workspaces, and setup entry points, so that I have one place to manage the product.
34. As a power user, I want keyboard shortcuts for overlay show/hide, mute, and capture, so that I can drive the app without the mouse during a call.
35. As a power user, I want settings for STT engines, languages, and providers, so that I can pick local models or cloud APIs.
36. As a power user, I want to use CLI subscription adapters (Claude CLI and similar), so that I can spend a seat I already pay for instead of a second API bill.
37. As a power user, I want automatic model selection when I do not care which engine runs, so that setup stays short.
38. As a power user, I want import of existing recordings, so that past calls become searchable without retyping.
39. As a power user, I want export of meeting transcripts and notes, so that the product is not a black hole for my data.
40. As a Windows user, I want no WebView2 and no `msedgewebview2.exe` in Task Manager, so that the app is actually lightweight.
41. As a Windows user, I want a modest installer and idle RAM, measured and reported, so that I can decide if this is light enough to leave running.
42. As a Windows user, I want the app to start with Windows if I opt in, so that capture is ready when the first call starts.
43. As a Windows user, I want a portable zip and an installer per release tag, so that I can choose how to install.
44. As a Windows user, I want the overlay to respect DPI and multi-monitor layouts, so that it does not sit off-screen after a dock change.
45. As a Windows user, I want process death of either Sidecar or UI to be survivable and visible, so that a crash does not silently drop a meeting.
46. As a developer, I want the Rust meeting pipeline kept as a Sidecar, so that audio, STT, RAG, and provider code is not rewritten in Python.
47. As a developer, I want a narrow **Facade** instead of 351 Tauri commands, so that the UI is written against a stable contract.
48. As a developer, I want typed events pushed over the same JSON-lines channel, so that live transcript and progress updates need no second bus.
49. As a developer, I want golden contract fixtures reused as Facade tests, so that message shapes do not drift without a failing test.
50. As a developer, I want the UI testable against a fake Sidecar, so that pytest does not need a full STT stack.
51. As a developer, I want the Sidecar testable without Python, so that core behavior is proven in `cargo test`.
52. As a developer, I want MIT license and naxhq copyright kept on copied files, so that provenance stays clear.
53. As a developer, I want conventional commits and PR-based merges to main, so that history stays reviewable.
54. As a developer, I want Windows CI that runs cargo tests, clippy, pytest, and a smoke pack of the Sidecar, so that a red main is visible before a release.
55. As a contributor, I want a glossary of domain terms, so that "workspace" and "brief" mean the same thing in code review as in product talk.
56. As a contributor, I want ADRs for process and IPC choices, so that later changes argue with a recorded decision, not a vague preference.
57. As an i18n-minded user, I want English first with Qt `tr()`-ready strings, so that other languages can land without a rewrite.
58. As a privacy-minded user, I want local STT and local models to work without cloud providers, so that sensitive meetings can stay on-device.
59. As a privacy-minded user, I want a fresh schema in v1, so that I am not silently importing an old `nexq.db` I did not mean to keep.
60. As a release-minded maintainer, I want each **Slice** tagged as a GitHub Release with portable zip and installer artifacts, so that users can try alpha builds without building from source.

## Implementation Decisions

Product name is NexQ Native, with binaries `NexQ-Native.exe` and `nexq-core.exe`. It is NexQ with a native UI, not a separate product. The repo is the public fork `michaelchamboko/updatedINC`; work clones there. Upstream `naxhq/NexQ` stays a read-only reference for occasional manual cherry-picks. After the frontend strip this is a hard fork.

Process model is two processes. The Sidecar is the native Rust binary that owns the meeting pipeline. The PySide6 UI is a pure client. Tray, overlay, launcher, and settings all live in Python. The Sidecar stays headless: no Tauri tray, no Tauri windows.

IPC is localhost TCP with JSON lines (ADR 0001). Each message is one JSON object per line. Requests carry an id and a verb; responses echo the id; events are typed push messages on the same connection. The Facade is the only compatibility contract and should stay around 30 to 50 verbs plus events. Tauri command names do not leak into the UI.

NexQ's `AppHandle` emit sites become a small event-emit trait feeding TCP push. The existing `TokenSink` path for streaming LLM tokens already fits a non-Tauri consumer and is kept. `STTRouter` and similar holders of an optional `AppHandle` take the emit trait instead.

The Rust package is re-homed as `core/` with package name `nexq_core`. The React frontend, Tauri UI glue, marketing site, and web build configs are stripped. LICENSE, THIRD_PARTY_NOTICES, useful docs, and applicable scripts stay. Repo layout is `core/` plus `ui/` plus `docs/`.

Python is 3.12 with PySide6 6.7 or newer, pinned in `pyproject.toml`. English strings first; wrap user-facing text in `tr()` from the start.

Data is a fresh schema in v1. There is no migration from an existing `nexq.db`. Providers keep the full matrix, including CLI subscription adapters such as Claude CLI.

Windows x64 only for v1. Build notes from upstream still apply to the Sidecar: CMake, Ninja, LLVM, and a portable CPU build with native GGML off so binaries do not depend on the build machine's CPU. Changing GGML flags requires a clean rebuild of the whisper system crate.

Phasing is vertical **Slices**, each a GitHub Release. `alpha.1` is real meeting capture plus dual-stream STT, answers, floating overlay, tray, and stub settings. A full launcher is not required for `alpha.1`. Later slices add the rest of parity (library, memory UX, brief UX, provider settings, workspace chat, import/export) until the product matches NexQ feature-for-feature on Windows.

Git workflow is feature branch, pull request, squash merge to `main`, conventional commits. No direct commits to `main`. GitHub bar is source plus CI plus Release artifacts. CI on Windows runs Sidecar tests and clippy, Python tests and typecheck, and a smoke pack of the Sidecar binary. Release artifacts are a portable zip and an installer per tag.

Provenance is MIT. Keep LICENSE, THIRD_PARTY_NOTICES, and naxhq copyright on copied files. The README is rewritten for NexQ Native and still credits the NexQ derivative.

## Testing Decisions

A good test checks external behavior of a **Slice**, not how a module is structured inside. The product seam is the **Facade** wire protocol: JSON lines over localhost TCP. That is the one boundary the UI is written against and the one place contracts can break.

Contract tests sit on the Facade. Golden fixtures from the existing contracts fixture set become Facade request, response, and event goldens. If a verb or event shape changes without a matching golden update, the test fails. This is the primary suite.

The Sidecar also keeps its existing domain tests (audio, dual-stream STT, SQLite/RAG, workspace, providers) as unit and integration tests behind the Facade. Those prove pipeline behavior; they are not a second product seam.

The UI is tested as a pure client against a fake Sidecar that speaks the same JSON-lines protocol. Pytest covers overlay state, tray actions, and the stub settings window without a real STT stack. Avoid testing Qt internals or private widget attributes.

Smoke pack: start `nexq-core`, complete a handshake, exchange one known verb, observe one typed event, then shut down cleanly. That is the release gate for a packaged Sidecar.

Prior art in the repo: the contracts fixture goldens, `cargo test --lib` for the Rust core, and the existing workspace chat contract tests. New Facade tests follow the same golden-fixture style.

## Out of Scope

- Auto-updater.
- Hide-from-screen-share stealth and related Windows exclusion tricks.
- Non-Windows platforms in v1 (macOS and Linux stay upstream concerns for now).
- Migration or import of an existing `nexq.db`.
- Rewriting the Rust meeting pipeline in Python.
- Shipping WebView2, Tauri, or any webview shell in the product.
- Full launcher polish before `alpha.1` (stub settings is enough for the first Slice).
- Hard SLAs on installer size or RAM. Measure and report; do not invent a number the product has not met.
- Big-bang release. Parity arrives as tagged Slices, not one drop.

## Further Notes

Design freeze date is 2026-12-07. Authoritative decision tables live in the design freeze doc and ADR 0001; this spec is the buildable summary of those decisions plus the grilling that produced them. Glossary terms above are binding for code and review language.

Implementation does not start until the maintainer says **go**. Clone, strip, Facade, PySide6 skeleton, CI, and releases are sequenced after that go, not before.

This spec is ready for ticket breakdown (`/to-tickets`) into Slice-sized work, starting with repo foundation and the Facade contract for `alpha.1`.
