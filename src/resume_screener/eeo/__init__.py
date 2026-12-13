"""EEO port package: voluntary self-identification data, held apart from scoring.

See eeo/base.py for why this is a separate port and who may import it.
"""

from __future__ import annotations

from resume_screener.config import AppConfig, ConfigError
from resume_screener.eeo.base import (
    EEOError,
    EEOSource,
    NoEEOSource,
    category_key,
    is_undisclosed,
)

__all__ = ["EEOError", "EEOSource", "NoEEOSource", "category_key", "get_eeo_source", "is_undisclosed"]


def get_eeo_source(config: AppConfig) -> EEOSource:
    """Adapter factory — the config switch (``eeo.provider``) ATS EEO adapters plug into."""
    provider = config.eeo.provider
    if provider == "none":
        return NoEEOSource()
    if provider == "csv":
        if not config.eeo.path:
            raise ConfigError("eeo.provider is 'csv' but eeo.path is not set in config.yaml.")
        from resume_screener.eeo.csv_file import CsvEEOSource

        return CsvEEOSource(config.eeo.path)
    raise ConfigError(f"Unknown EEO provider '{provider}' — use 'none' or 'csv'.")
