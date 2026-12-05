"""Shared file and console logging setup for metadata automation."""

from __future__ import annotations

import logging
from pathlib import Path


LOG = logging.getLogger("stash_metadata_automation")


def _has_file_handler(path: Path) -> bool:
    resolved = str(path.resolve())
    return any(
        isinstance(handler, logging.FileHandler)
        and handler.baseFilename == resolved
        for handler in LOG.handlers
    )


def configure_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    LOG.setLevel(logging.INFO)
    log_files = (
        (log_dir / "metadata_automation.log", logging.INFO),
        (log_dir / "metadata_automation_warnings_errors.log", logging.WARNING),
    )
    for path, level in log_files:
        if _has_file_handler(path):
            continue
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setLevel(level)
        handler.setFormatter(formatter)
        LOG.addHandler(handler)
    if not any(
        isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
        for handler in LOG.handlers
    ):
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        LOG.addHandler(stream_handler)
