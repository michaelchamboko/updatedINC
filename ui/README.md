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

The UI never captures audio or calls model providers. It talks to the Rust Sidecar over the Facade (localhost TCP JSON lines).
