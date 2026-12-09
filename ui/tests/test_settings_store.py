"""T31 settings persistence: local JSON store and validation rules."""

from __future__ import annotations

import json
from pathlib import Path

from nexq_ui.settings import (
    SettingsProblem,
    SettingsStore,
    default_settings_path,
    validate_settings,
)


# --- store: round-trip, injectable path, no cloud ---


def test_store_round_trips_saved_values(tmp_path: Path) -> None:
    store = SettingsStore(path=tmp_path / "settings.json")
    values = {
        "stt_model": "whisper-small",
        "stt_language": "en-US",
        "providers_name": "openai",
        "providers_api_key": "sk-test",
        "paths_sidecar": "C:/bin/nexq-core.exe",
        "paths_models": "C:/models",
    }
    store.save(values)
    assert store.load() == values


def test_store_loads_empty_when_the_file_is_missing(tmp_path: Path) -> None:
    store = SettingsStore(path=tmp_path / "absent.json")
    assert store.load() == {}


def test_store_loads_empty_when_the_file_is_not_json(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    store = SettingsStore(path=path)
    assert store.load() == {}


def test_store_save_creates_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "deeper" / "settings.json"
    store = SettingsStore(path=path)
    store.save({"stt_model": "m"})
    assert path.is_file()
    assert store.load() == {"stt_model": "m"}


def test_store_ignores_unknown_keys_on_load(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"stt_model": "m", "not_a_key": "x", "providers_api_key": "k"}),
        encoding="utf-8",
    )
    store = SettingsStore(path=path)
    assert store.load() == {"stt_model": "m", "providers_api_key": "k"}


def test_default_settings_path_is_local_not_a_url() -> None:
    path = default_settings_path()
    assert isinstance(path, Path)
    assert path.name == "settings.json"
    assert "cloud" not in str(path).lower()


# --- validation: few clear rules, empty means default/unset ---


def test_empty_values_are_all_valid() -> None:
    assert validate_settings(
        {
            "stt_model": "",
            "stt_language": "",
            "providers_name": "",
            "providers_api_key": "",
            "paths_sidecar": "",
            "paths_models": "",
        }
    ) == []


def test_sidecar_path_must_be_an_existing_file(tmp_path: Path) -> None:
    missing = tmp_path / "no-such.exe"
    problems = validate_settings({"paths_sidecar": str(missing)})
    assert problems == [
        SettingsProblem("settingsPathsSidecar", "missing_file", str(missing))
    ]


def test_sidecar_path_accepts_an_existing_file(tmp_path: Path) -> None:
    binary = tmp_path / "nexq-core.exe"
    binary.write_bytes(b"")
    assert validate_settings({"paths_sidecar": str(binary)}) == []


def test_models_path_must_be_an_existing_directory(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-dir"
    problems = validate_settings({"paths_models": str(missing)})
    assert problems == [
        SettingsProblem("settingsPathsModels", "missing_dir", str(missing))
    ]


def test_models_path_accepts_an_existing_directory(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir()
    assert validate_settings({"paths_models": str(models)}) == []


def test_language_accepts_short_and_region_codes() -> None:
    for code in ("en", "en-US", "yue", "auto", "zh-CN"):
        assert validate_settings({"stt_language": code}) == [], code


def test_language_rejects_implausible_text() -> None:
    problems = validate_settings({"stt_language": "english!"})
    assert problems == [
        SettingsProblem("settingsSttLanguage", "bad_language", "english!")
    ]


def test_api_key_alone_is_rejected() -> None:
    problems = validate_settings({"providers_api_key": "sk-test"})
    assert problems == [
        SettingsProblem("settingsProvidersApiKey", "api_key_without_provider", "")
    ]


def test_provider_name_alone_is_allowed() -> None:
    # Local providers (stub, ollama) need no API key.
    assert validate_settings({"providers_name": "ollama"}) == []


def test_provider_name_with_api_key_is_valid() -> None:
    assert (
        validate_settings(
            {"providers_name": "openai", "providers_api_key": "sk-test"}
        )
        == []
    )


def test_validation_detail_never_carries_the_api_key() -> None:
    secret = "sk-super-secret"
    problems = validate_settings(
        {"providers_api_key": secret, "paths_sidecar": "/no/such/file"}
    )
    blob = " ".join(p.detail for p in problems) + " ".join(p.code for p in problems)
    assert secret not in blob
