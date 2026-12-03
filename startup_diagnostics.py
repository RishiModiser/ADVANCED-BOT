"""Safe startup diagnostics; never records license keys or tokens."""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import tempfile
from pathlib import Path

_STARTUP_LOGGER = logging.getLogger("humanexbot.startup")


def configure_startup_logging(base_dir: Path) -> Path:
    """Set up the startup-diagnostics log.

    Sweep B2/B8: the old code attached a FileHandler to the ROOT logger
    via basicConfig, so every automation log line (which propagates to
    root) was duplicated into startup.log forever, with no rotation —
    and an unwritable app-data dir aborted startup entirely. Startup
    diagnostics now get their own non-propagating logger with a
    rotating file (1 MB x 2), and fall back to %TEMP% / console-only
    logging instead of raising.
    """
    log_dir = base_dir / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "startup.log"
        handler: logging.Handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    except OSError:
        try:
            log_path = Path(tempfile.gettempdir()) / "HumanexBot-startup.log"
            handler = logging.handlers.RotatingFileHandler(
                log_path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
        except OSError:
            log_path = Path(tempfile.gettempdir()) / "HumanexBot-startup.log"
            handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    _STARTUP_LOGGER.handlers.clear()
    _STARTUP_LOGGER.addHandler(handler)
    _STARTUP_LOGGER.setLevel(logging.INFO)
    _STARTUP_LOGGER.propagate = False
    _STARTUP_LOGGER.info("application_version=HUMANEX BOT v5.0")
    entry_point = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else Path(__file__).resolve().parent / "humanexbot_v5.py"
    _STARTUP_LOGGER.info("active_entry_point=%s", entry_point)
    _STARTUP_LOGGER.info("build_mode=%s", "packaged" if getattr(sys, "frozen", False) else "source")
    _STARTUP_LOGGER.info("logo_asset_path=%s", os.environ.get("HUMANEX_LOGO_PATH", "resource_path/assets/humanex_bot_v5.svg"))
    return log_path


def log_startup_status(license_configured: bool, activation_initialized: bool) -> None:
    _STARTUP_LOGGER.info("license_initialization=%s", "configured" if license_configured else "missing")
    _STARTUP_LOGGER.info("activation_window_initialization=%s", "ready" if activation_initialized else "failed")
