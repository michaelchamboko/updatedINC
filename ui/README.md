# NexQ Native UI

PySide6 client for the NexQ Native Sidecar. Windows x64, Python 3.12.

## Setup

```text
python3.12 -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
```

## Checks

```text
pytest
pyright
```

## Portable zip

CI builds `target/release/nexq-native-portable-win64.zip` from the Windows CI job. It contains the UI entrypoint (`nexq_ui`, launched with `NexQ-Native.bat`), the Sidecar (`nexq-core.exe`), and the native assets (`onnxruntime.dll` plus the MSVC runtime DLLs). Unzip to an empty directory and run `NexQ-Native.bat`; Python 3.12 with PySide6 must be installed on the machine.

The UI never captures audio or calls model providers. It talks to the Rust Sidecar over the Facade (localhost TCP JSON lines).
