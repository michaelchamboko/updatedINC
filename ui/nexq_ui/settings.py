"""Stub settings window shell (T30): STT, providers, and paths placeholders.

Fields are visible and editable in-session. No persistence — save/load is
T31. The window is top-level and parentless like OverlayShell so closing it
cannot tear down the Meeting or the overlay. OK and Close only close.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class SettingsWindow(QWidget):
    """Minimal settings shell with three placeholder areas.

    Top-level by design: this widget never takes a parent, so closing the
    settings window cannot destroy the overlay or the meeting (AC 3).
    """

    def __init__(self) -> None:
        # Deliberately no parent parameter: Qt would then own us under
        # another window and tear us down with it.
        super().__init__(None)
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

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        ok = QPushButton(self.tr("OK"), self)
        ok.setObjectName("settingsOk")
        ok.clicked.connect(self.close)
        buttons.addWidget(ok)
        close = QPushButton(self.tr("Close"), self)
        close.setObjectName("settingsClose")
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)


def make_open_settings_handler(*, settings: QWidget) -> Callable[[], None]:
    """Build the open-settings hook: show or focus the Settings window (T30).

    Idempotent: the same window instance is reused and merely raised, so
    repeated opens do not leak windows.
    """

    def open_settings() -> None:
        settings.show()
        settings.raise_()
        settings.activateWindow()

    return open_settings
