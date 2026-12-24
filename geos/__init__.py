"""GEOS: Global Enterprise Operating System - Production v2"""

__version__ = "2.0.0"
__author__ = "Aaron Jobson"
__description__ = "Enterprise AI Agent Operating System"

__all__ = ["app", "Settings"]


def __getattr__(name: str):
    if name == "app":
        from geos.main import app

        return app
    if name == "Settings":
        from geos.config import Settings

        return Settings
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
