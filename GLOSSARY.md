# NexQ Native

Windows meeting assistant rebuilt from **NexQ**: a Rust **Sidecar** owns audio, transcription, retrieval, and models; a PySide6 UI is a pure client. MIT; copyright of naxhq/NexQ retained.

## Language

**NexQ Native**:
The product name of this fork (binaries `NexQ-Native.exe`, `nexq-core.exe`). Not a separate product from **NexQ** — it is NexQ with a native UI.
_Avoid_: updatedINC, INC, "the rewrite"

**Sidecar**:
The native Rust process that owns the meeting pipeline. The UI never captures audio or calls model providers itself.
_Avoid_: backend, core service, daemon (unless literally running as one)

**Rust core**:
The retained NexQ Rust modules inside the **Sidecar** (audio, dual-stream STT, SQLite/RAG, LLM routing, workspaces, providers). Not rewritten in Python.
_Avoid_: "the native core" (ambiguous with the UI), engine

**Floating overlay**:
The always-on-top meeting HUD window (transcript, answers, talking points). One of three UI surfaces.
_Avoid_: HUD, popup, mini window

**Launcher**:
The main dashboard window: meetings list, workspaces, setup entry points.
_Avoid_: main window, dashboard, home

**Facade**:
The narrow Sidecar IPC API (stable verbs + typed events) the UI is written against. Not a 1:1 port of NexQ's Tauri command list.
_Avoid_: API layer, bridge (too vague)

**Dual-stream**:
Two independent audio paths in one meeting: **You** (microphone) and **Them** (system/call audio), each with its own STT engine, language, and mute.
_Avoid_: two-sided, stereo (wrong)

**You**:
The local person's stream (mic) in a **Meeting**.
_Avoid_: user side, left channel

**Them**:
The remote party's stream (system audio) in a **Meeting**.
_Avoid_: caller, other side, right channel

**Meeting**:
One capture session with its transcript, answers, and linked **Workspace** material.
_Avoid_: call, session, recording (recording is an artifact)

**Workspace**:
An isolated container for a client/class/project: meetings, **Library**, instructions, **Memory**, **Talking points**. Nothing leaks across workspaces.
_Avoid_: project, folder, context

**Library**:
Files and folders indexed inside a **Workspace** for RAG/answers.
_Avoid_: sources, knowledge base, corpus

**Talking points**:
Notes meant to be read during a **Meeting**, optionally scrolling and ticking off as **You** speak.
_Avoid_: script, crib sheet

**Live notes**:
Notes captured while the **Meeting** runs; may feed answers.
_Avoid_: minutes (post-meeting), transcript

**Brief**:
A short sheet of what the **Workspace** already knows about the current topic, injected into live answers when enabled.
_Avoid_: context card, summary

**Memory**:
Suggested people, decisions, facts, and preferences saved into a **Workspace** only when confirmed, each linked to a transcript moment.
_Avoid_: knowledge, entities

**Lightweight**:
No WebView2/`msedgewebview2.exe`, plus a modest installer and idle footprint (measured and reported; no hard SLA).
_Avoid_: slim, fast (not the same idea)

**Slice**:
A phased vertical delivery that still aims at full parity, tagged as a GitHub Release (starting `alpha.1`).
_Avoid_: milestone, sprint, phase (overloaded)
