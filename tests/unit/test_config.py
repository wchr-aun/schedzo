from dataclasses import replace

import pytest

from app.config import Settings, validate_settings, webhook_base_url

SETTING_ENV_VARS = (
    "MONZO_CLIENT_ID",
    "MONZO_CLIENT_SECRET",
    "MONZO_REDIRECT_URI",
    "DATABASE_URL",
    "JWT_SECRET_KEY",
    "TOKEN_ENCRYPTION_KEY",
    "BFF_API_KEY",
    "JWT_EXPIRATION_SECONDS",
    "APP_ENV",
    "OTEL_ENABLED",
    "OTEL_SERVICE_NAME",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_TRACE_SAMPLE_RATIO",
    "MONZO_WEBHOOK_BASE_URL",
)


def clear_setting_environment(monkeypatch):
    for name in SETTING_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_settings_use_local_callback_defaults(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "ENV_FILE", "/missing/test.env")
    clear_setting_environment(monkeypatch)

    assert Settings.from_environment() == Settings(
        monzo_client_id="",
        monzo_client_secret="",
        monzo_redirect_uri="http://127.0.0.1:8000/monzo-callback",
    )


def test_settings_read_environment(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "ENV_FILE", "/missing/test.env")
    clear_setting_environment(monkeypatch)
    monkeypatch.setenv("MONZO_CLIENT_ID", "client")
    monkeypatch.setenv("MONZO_CLIENT_SECRET", "secret")
    monkeypatch.setenv("MONZO_REDIRECT_URI", "https://example.test/callback")

    assert Settings.from_environment() == Settings(
        monzo_client_id="client",
        monzo_client_secret="secret",
        monzo_redirect_uri="https://example.test/callback",
    )


def test_settings_load_dotenv_file_with_environment_precedence(tmp_path, monkeypatch):
    from app import config

    env_file = tmp_path / ".env"
    env_file.write_text(
        "MONZO_CLIENT_ID=file-client\n"
        "MONZO_CLIENT_SECRET=file-secret\n"
        "MONZO_REDIRECT_URI=http://localhost/callback\n"
        "JWT_EXPIRATION_SECONDS=1800\n"
    )
    monkeypatch.setattr(config, "ENV_FILE", env_file)
    clear_setting_environment(monkeypatch)
    monkeypatch.setenv("MONZO_CLIENT_ID", "environment-client")

    settings = Settings.from_environment()

    assert settings.monzo_client_id == "environment-client"
    assert settings.monzo_client_secret == "file-secret"
    assert settings.monzo_redirect_uri == "http://localhost/callback"
    assert settings.jwt_expiration_seconds == 1800


def test_settings_read_webhook_base_url(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "ENV_FILE", "/missing/test.env")
    clear_setting_environment(monkeypatch)
    monkeypatch.setenv("MONZO_WEBHOOK_BASE_URL", "https://hooks.example.test")

    assert (
        Settings.from_environment().monzo_webhook_base_url
        == "https://hooks.example.test"
    )


@pytest.mark.parametrize(
    ("redirect_uri", "base_url", "expected"),
    [
        ("https://api.example.test/monzo-callback", "", "https://api.example.test"),
        ("http://127.0.0.1:8000/monzo-callback", "", "http://127.0.0.1:8000"),
        (
            "https://api.example.test/monzo-callback",
            "https://hooks.example.test/",
            "https://hooks.example.test",
        ),
    ],
)
def test_webhook_base_url_defaults_to_redirect_origin(
    settings, redirect_uri, base_url, expected
):
    configured = replace(
        settings, monzo_redirect_uri=redirect_uri, monzo_webhook_base_url=base_url
    )

    assert webhook_base_url(configured) == expected


@pytest.mark.parametrize(
    "base_url",
    [
        "https://hooks.example.test",
        "https://hooks.example.test/",
        "http://localhost:8000",
    ],
)
def test_valid_webhook_base_urls_are_accepted(settings, base_url):
    validate_settings(replace(settings, monzo_webhook_base_url=base_url))


@pytest.mark.parametrize(
    "base_url",
    [
        "ftp://hooks.example.test",
        "hooks.example.test",
        "https://",
        "https://user:secret@hooks.example.test",
        "https://hooks.example.test/prefix",
        "https://hooks.example.test?token=x",
        "https://hooks.example.test?",
        "https://hooks.example.test#fragment",
        "https://hooks.example.test:99999",
        "https://[::1",
        "https://hooks.example.test /",
    ],
)
def test_invalid_webhook_base_urls_are_rejected(settings, base_url):
    with pytest.raises(RuntimeError, match="MONZO_WEBHOOK_BASE_URL"):
        validate_settings(replace(settings, monzo_webhook_base_url=base_url))


def _production(settings, **changes):
    return replace(
        settings,
        environment="production",
        monzo_redirect_uri="https://api.example.test/monzo-callback",
        jwt_secret_key="production-signing-secret-with-enough-bytes",
        token_encryption_key="ZmVybmV0LWtleS1mb3ItcHJvZHVjdGlvbi10ZXN0cyE=",
        bff_api_key="production-bff-api-key-with-enough-bytes",
        **changes,
    )


def test_production_requires_https_webhook_base_url(settings):
    validate_settings(_production(settings))
    validate_settings(
        _production(settings, monzo_webhook_base_url="https://hooks.example.test")
    )
    with pytest.raises(RuntimeError, match="MONZO_WEBHOOK_BASE_URL must use HTTPS"):
        validate_settings(
            _production(settings, monzo_webhook_base_url="http://hooks.example.test")
        )
