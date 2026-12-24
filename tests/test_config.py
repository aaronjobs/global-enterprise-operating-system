"""Configuration tests."""

from geos.config import Settings


def test_fastapi_log_level_alias(monkeypatch):
    """The FastAPI log level environment variable is accepted."""
    monkeypatch.setenv("FASTAPI_LOG_LEVEL", "warning")

    settings = Settings()

    assert settings.log_level == "warning"
