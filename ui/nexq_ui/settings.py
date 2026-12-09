"""Settings window with local persistence (T31).

T30 left a stub shell; T31 stores the six fields in a local JSON file so
edited values survive restart. Storage is purely local (no cloud account).
OK validates, saves, and closes. Close and the window X discard unsaved
edits. Invalid values show a clear inline message and neither save nor close.

The window is top-level and parentless like OverlayShell so closing it
cannot tear down the Meeting or the overlay.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Callable, Mapping, NamedTuple

from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

# Line-edit objectName → store key. All six fields persist locally.
FIELD_KEYS: dict[str, str] = {
    "settingsSttModel": "stt_model",
    "settingsSttLanguage": "stt_language",
    "settingsProvidersName": "providers_name",
    "settingsProvidersApiKey": "providers_api_key",
    "settingsPathsSidecar": "paths_sidecar",
    "settingsPathsModels": "paths_models",
}

KNOWN_KEYS = frozenset(FIELD_KEYS.values())

# en, en-US, yue, … plus the core's "auto" sentinel.
_LANGUAGE_RE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z]{2,4})?")


def default_settings_path() -> Path:
    """Local app-data path for the settings file (never a network location)."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "NexQ Native" / "settings.json"


class SettingsStore:
    """Load and save the settings fields as a small local JSON file.

    The path is injectable so tests never touch the real user config.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else default_settings_path()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> dict[str, str]:
        """Return saved values; empty when the file is missing or unreadable."""
        try:
            raw = self._path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, str] = {}
        for key, value in data.items():
            if key in KNOWN_KEYS and isinstance(value, str):
                out[key] = value
        return out

    def save(self, values: Mapping[str, str]) -> None:
        """Write known keys as JSON. Raises OSError when the file cannot be written."""
        payload = {key: values[key] for key in KNOWN_KEYS if key in values}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self._path)
        # The file holds an API key; keep it owner-only where the OS allows.
        if os.name != "nt":
            os.chmod(self._path, 0o600)


class SettingsProblem(NamedTuple):
    """One invalid field. `detail` is safe to show; it never holds an API key."""

    field: str
    """Object name of the offending line edit."""

    code: str
    """Stable reason id: missing_file, missing_dir, bad_language, api_key_without_provider."""

    detail: str = ""
    """Offending value when safe to display, else empty."""


def validate_settings(values: Mapping[str, str]) -> list[SettingsProblem]:
    """Return problems for invalid values; empty means every value is fine.

    Empty fields are allowed (default/unset). Rules stay few and clear.
    """
    problems: list[SettingsProblem] = []

    sidecar = (values.get("paths_sidecar") or "").strip()
    if sidecar and not Path(sidecar).is_file():
        problems.append(
            SettingsProblem("settingsPathsSidecar", "missing_file", sidecar)
        )

    models = (values.get("paths_models") or "").strip()
    if models and not Path(models).is_dir():
        problems.append(SettingsProblem("settingsPathsModels", "missing_dir", models))

    language = (values.get("stt_language") or "").strip()
    if language and language.lower() != "auto" and not _LANGUAGE_RE.fullmatch(language):
        problems.append(
            SettingsProblem("settingsSttLanguage", "bad_language", language)
        )

    provider = (values.get("providers_name") or "").strip()
    api_key = (values.get("providers_api_key") or "").strip()
    if api_key and not provider:
        problems.append(
            SettingsProblem("settingsProvidersApiKey", "api_key_without_provider", "")
        )

    return problems


class SettingsWindow(QWidget):
    """Settings shell with three areas and local save on OK.

    Top-level by design: this widget never takes a parent, so closing the
    settings window cannot destroy the overlay or the meeting (AC 3).
    """

    def __init__(self, store: SettingsStore | None = None) -> None:
        # Deliberately no parent parameter: Qt would then own us under
        # another window and tear us down with it.
        super().__init__(None)
        self._store = store
        self.setWindowTitle(self.tr("Settings"))
        self.setObjectName("settingsWindow")
        self.setMinimumSize(420, 320)

        layout = QVBoxLayout(self)

        stt = QGroupBox(self.tr("Speech to Text"), self)
        stt.setObjectName("settingsSttGroup")
        stt_form = QFormLayout(stt)
        stt_model = QLineEdit(stt)
        stt_model.setObjectName("settingsSttModel")
        stt_model.setPlaceholderText(self.tr("Model name"))
        stt_form.addRow(self.tr("Model"), stt_model)
        stt_language = QLineEdit(stt)
        stt_language.setObjectName("settingsSttLanguage")
        stt_language.setPlaceholderText(self.tr("Language"))
        stt_form.addRow(self.tr("Language"), stt_language)
        layout.addWidget(stt)

        providers = QGroupBox(self.tr("Providers"), self)
        providers.setObjectName("settingsProvidersGroup")
        providers_form = QFormLayout(providers)
        provider_name = QLineEdit(providers)
        provider_name.setObjectName("settingsProvidersName")
        provider_name.setPlaceholderText(self.tr("Provider name"))
        providers_form.addRow(self.tr("Provider"), provider_name)
        provider_key = QLineEdit(providers)
        provider_key.setObjectName("settingsProvidersApiKey")
        provider_key.setPlaceholderText(self.tr("API key"))
        provider_key.setEchoMode(QLineEdit.EchoMode.Password)
        providers_form.addRow(self.tr("API key"), provider_key)
        layout.addWidget(providers)

        paths = QGroupBox(self.tr("Paths"), self)
        paths.setObjectName("settingsPathsGroup")
        paths_form = QFormLayout(paths)
        sidecar_path = QLineEdit(paths)
        sidecar_path.setObjectName("settingsPathsSidecar")
        sidecar_path.setPlaceholderText(self.tr("Sidecar binary"))
        paths_form.addRow(self.tr("Sidecar"), sidecar_path)
        models_path = QLineEdit(paths)
        models_path.setObjectName("settingsPathsModels")
        models_path.setPlaceholderText(self.tr("Models directory"))
        paths_form.addRow(self.tr("Models"), models_path)
        layout.addWidget(paths)

        message = QLabel("", self)
        message.setObjectName("settingsValidationMessage")
        message.setWordWrap(True)
        message.hide()
        layout.addWidget(message)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        ok = QPushButton(self.tr("OK"), self)
        ok.setObjectName("settingsOk")
        ok.clicked.connect(self._accept)
        buttons.addWidget(ok)
        close = QPushButton(self.tr("Close"), self)
        close.setObjectName("settingsClose")
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self._message = message

    def showEvent(self, event: QShowEvent) -> None:
        """Reload saved values whenever the window becomes visible."""
        super().showEvent(event)
        self._load_from_store()

    def _load_from_store(self) -> None:
        if self._store is None:
            return
        values = self._store.load()
        for name, key in FIELD_KEYS.items():
            field = self.findChild(QLineEdit, name)
            if field is not None:
                field.setText(values.get(key, ""))
        self._message.hide()
        self._message.setText("")

    def _collect(self) -> dict[str, str]:
        values: dict[str, str] = {}
        for name, key in FIELD_KEYS.items():
            field = self.findChild(QLineEdit, name)
            if field is not None:
                values[key] = field.text().strip()
        return values

    def _show_message(self, text: str) -> None:
        self._message.setText(text)
        self._message.show()

    def _problem_text(self, problem: SettingsProblem) -> str:
        if problem.code == "missing_file":
            return self.tr("Sidecar path is not an existing file: {0}").format(
                problem.detail
            )
        if problem.code == "missing_dir":
            return self.tr("Models path is not an existing directory: {0}").format(
                problem.detail
            )
        if problem.code == "bad_language":
            return self.tr("Language is not a code like en or en-US: {0}").format(
                problem.detail
            )
        if problem.code == "api_key_without_provider":
            return self.tr("API key needs a provider name")
        return self.tr("Invalid value in {0}").format(problem.field)

    def _accept(self) -> None:
        """Validate, save, and close. Invalid input stays on screen unsaved."""
        values = self._collect()
        problems = validate_settings(values)
        if problems:
            self._show_message("\n".join(self._problem_text(p) for p in problems))
            return
        if self._store is not None:
            try:
                self._store.save(values)
            except OSError as exc:
                reason = exc.strerror or str(exc)
                self._show_message(self.tr("Could not save settings: {0}").format(reason))
                return
        self._message.hide()
        self._message.setText("")
        self.close()


def make_open_settings_handler(*, settings: QWidget) -> Callable[[], None]:
    """Build the open-settings hook: show or focus the Settings window (T30).

    Idempotent: the same window instance is reused and merely raised, so
    repeated opens do not leak windows. Showing reloads saved values (T31).
    """

    def open_settings() -> None:
        settings.show()
        settings.raise_()
        settings.activateWindow()

    return open_settings
