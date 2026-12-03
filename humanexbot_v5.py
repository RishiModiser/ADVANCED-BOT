#!/usr/bin/env python3
"""
Windows Desktop Automation System
Enterprise-grade RPA software for UX testing, sponsored content simulation,
and traffic behavior research.
"""

import sys
import os
import json
import html
import random
import re
import time
import logging
import logging.handlers
import math
import asyncio
import uuid
import weakref
import traceback
import subprocess
import tempfile
import threading
import shutil
import base64
import ipaddress
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple, Callable
from pathlib import Path
from urllib.parse import unquote

from user_agents import USER_AGENTS, gpu_for_user_agent

try:
    from PySide6.QtWidgets import (
        QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
        QPushButton, QLabel, QLineEdit, QTextEdit, QSpinBox, QDoubleSpinBox,
        QComboBox, QCheckBox, QTabWidget, QGroupBox, QListWidget,
        QSplitter,
        QMessageBox, QFileDialog, QScrollArea, QListWidgetItem, QFormLayout,
        QAbstractItemView, QRadioButton, QButtonGroup, QGridLayout, QStackedWidget,
        QStackedLayout, QFrame, QSlider, QSizePolicy, QDialog
    )
    from PySide6.QtCore import Qt, QThread, Signal, Slot, QObject, QTimer
    from PySide6.QtGui import QFont, QColor, QPalette, QPixmap, QIcon
    from shiboken6 import isValid
except ImportError as exc:
    raise RuntimeError(
        "PySide6 is not installed. "
        "'python -m pip install -r requirements.txt'."
    ) from exc

try:
    from playwright.async_api import (
        async_playwright, Browser, BrowserContext, Page, Playwright
    )
except ImportError as exc:
    raise RuntimeError(
        "Playwright is not installed. "
        "'python -m pip install -r requirements.txt'."
    ) from exc

# Import aiohttp for geolocation API calls (will be used in ProxyGeolocation class)
try:
    import aiohttp
except ImportError:
    aiohttp = None  # Will handle gracefully in ProxyGeolocation

# L11: log once per run when aiohttp is missing — geolocation and proxy
# mode depend on it. Guarded by a module-level flag so it logs exactly
# once instead of once per profile (the per-profile abort is unchanged).
_aiohttp_missing_logged = False
if aiohttp is None and not _aiohttp_missing_logged:
    _aiohttp_missing_logged = True
    logging.warning(
        "aiohttp is None — geolocation unavailable, proxy mode cannot run"
    )

# Import security manager for advanced protection
try:
    from security_manager import (
        CRYPTO_AVAILABLE,
        SecurityManager,
        RateLimiter,
        is_encrypted_blob,
    )
    SECURITY_AVAILABLE = True
except ImportError:
    SECURITY_AVAILABLE = False
    CRYPTO_AVAILABLE = False
    print("Warning: Security manager not available. Running with basic security.")

    def is_encrypted_blob(data) -> bool:
        # Fallback magic check (must match security_manager.ENCRYPTED_MAGIC)
        # so an encrypted cookie cache is still recognised as such when
        # the security manager cannot be imported.
        return isinstance(data, (bytes, bytearray)) and bytes(data[:4]) == b'HXB1'

from activation_dialog import ActivationDialog
from startup_diagnostics import configure_startup_logging, log_startup_status
from script_utils import validate_rpa_script_data
from app_runtime import (
    APP_LIFECYCLE,
    SUPPORTED_BROWSERS,
    SingleInstance,
    app_data_path,
    browser_installation_status,
    configure_browser_environment,
    orbita_browser_path,
    orbita_installation_status,
    resource_path,
)
from dependency_manager import BrowserComponentsPanel, SystemRequirementsPanel
from platform_behavior import device_window_size, get_device_profile, platform_for_user_agent


class _BrowserSetupWorker(QObject):
    """Detect and provision managed browsers without blocking the GUI thread."""

    finished = Signal(bool, str)
    status = Signal(str)

    @Slot()
    def run(self) -> None:
        # Check only — no silent auto-download. A missing browser is the
        # user's choice to download: each one has its own Download button
        # in the Downloads section (sidebar) and in the prompt shown when
        # Start is pressed.
        try:
            self.status.emit("Checking browser components...")
            current = browser_installation_status()
            logging.info("startup_component_check=%s", current)
            missing = [name for name, installed in current.items() if not installed]
            if missing:
                self.finished.emit(
                    False,
                    "Missing browser components: "
                    + ", ".join(name.title() for name in missing)
                    + ". Download them from the 'Downloads' section.",
                )
                return
            self.finished.emit(True, "Browser components ready.")
        except Exception as exc:
            # Catch-all: any other error must still emit finished, otherwise
            # the GUI can wait forever for a worker that will never report.
            self.finished.emit(False, f"Browser setup failed: {exc}")


# ============================================================================
# CONFIGURATION & CONSTANTS
# ============================================================================

# Consent buttons that ACCEPT cookies / dismiss a banner by agreeing.
# ONLY these texts count as a successful consent handling. Reject /
# settings / customize actions are in CONSENT_REJECT_SETTINGS_TEXTS below
# and must NEVER be reported as success.
CONSENT_ACCEPT_BUTTON_TEXTS = [
    'accept', 'accept all', 'agree', 'allow all', 'i agree',
    'agree and close', 'allow cookies', 'got it', 'ok', 'okay', 'consent',
    'agree and continue', 'akzeptieren', 'accepter', 'aceptar',
    'accept cookies', 'accepter tout', 'alle akzeptieren', 'tout accepter',
    'accept all cookies', 'allow all cookies', 'i accept', 'i understand',
    'agree to all', 'j\'accepte', 'acepto', 'accetto', 'continuar',
    'continue', 'understood', 'yes', 'allow',
    'enable', 'enable all', 'confirm', 'accept & close', 'agree & close',
    'that\'s ok', 'fine by me', 'sounds good', 'accept recommended',
    'proceed', 'agree all', 'allow cookies and close',
    'accept and proceed', 'accept selected',
    'all cookies',
]

# Buttons that REJECT cookies or open settings/customize dialogs.
# Clicking one of these is NOT a successful consent handling: it can open a
# settings dialog instead of dismissing the banner, so the handler must
# never return success for them.
CONSENT_REJECT_SETTINGS_TEXTS = [
    'reject all', 'only necessary', 'necessary cookies only',
    'customize', 'preferences', 'manage options',
    'cookie settings', 'privacy settings',
    'save and close', 'save preferences',
    'dismiss', 'close',
]

# Backwards-compatible alias: accept-only texts. (Previously this list mixed
# accept, reject and settings texts, so clicking "Reject all" / "Customize"
# was wrongly reported as "Successfully handled consent".)
CONSENT_BUTTON_TEXTS = CONSENT_ACCEPT_BUTTON_TEXTS

# Bare generic words that are only meaningful INSIDE a consent container
# (dialog/banner). The unscoped page-wide scan (Strategy 1) must not click
# them: a plain "OK" / "Continue" / "Yes" button on an ordinary page is not
# a consent control. They stay in CONSENT_ACCEPT_BUTTON_TEXTS so the
# dialog-scoped Strategy 2 can still use them (R24 F1).
CONSENT_UNSCOPED_DROPPED = (
    'ok', 'yes', 'continue', 'proceed', 'got it', 'confirm', 'enable',
)
CONSENT_UNSCOPED_BUTTON_TEXTS = [
    text for text in CONSENT_ACCEPT_BUTTON_TEXTS
    if text not in CONSENT_UNSCOPED_DROPPED
]

ZOOM_OUT_PERCENT_DEFAULT = 25
AUTO_GRID_LAYOUT_DEFAULT = True
AUTO_ZOOM_DEFAULT = False
ZOOM_LEVELS = (25, 50, 75, 90, 100)
ENABLE_SMART_TILING_DEFAULT = True
COMPACT_WINDOW_WIDTH_DEFAULT = 360
COMPACT_WINDOW_HEIGHT_DEFAULT = 260
# Grid View gaps: windows used to touch each other (spacing 0) and start
# at x=0, y=0, so the grid looked like one long strip. A visible gap plus
# an outer margin makes the tiled grid read as a neat rectangle.
WINDOW_SPACING_DEFAULT = 10
GRID_MARGIN_DEFAULT = 12
# Fraction of the screen height the grid may occupy (top portion only);
# the desktop stays visible below the grid, like the reference screenshot.
GRID_AREA_HEIGHT_FRACTION = 0.58
# Round 13: the old MAX_GRID_ASPECT = 1.6 cap is GONE — it forced every
# window to ~16:10 and made a portrait phone impossible. Window sizes
# now come from platform_behavior.device_window_size() (genuine device
# shapes); the grid fits them, never clamps them.
MIN_COMPACT_WINDOW_DIMENSION = 120

SPONSORED_SELECTORS = [
    '.promo', '.sponsored-demo', '.featured', '.recommended',
    '[data-sponsored="true"]', '[data-promo="true"]',
    '.promotion', '.advertisement-demo'
]


# ============================================================================
# SAFE/DEMO SPONSORED SELECTOR LISTS
# All safe sponsored selectors are centralised here for easy future expansion.
# To add more safe sponsored selectors, append them to the lists below.
# ============================================================================

# Safe sponsored / promo element selectors (demo/test only – NOT real ad networks)
SAFE_SPONSORED_SELECTORS = [
    '.promo',
    '.featured',
    '.recommended',
    '.sponsored-demo',
    '.demo-ad',
    '.test-ad',
    '[data-sponsored="true"]',
    '[data-demo-click="true"]',
    # Add additional safe sponsored selectors here
]

# Safe iFrame selectors (demo/test only – NOT real ad networks)
SAFE_IFRAME_SELECTORS = [
    'iframe[data-demo-sponsored="true"]',
    'iframe[data-safe-click="true"]',
    '.demo-sponsored iframe',
    '.test-click-frame',
    # Add additional safe iframe selectors here
]

# Click targets to search for inside safe iframes
SAFE_CLICK_TARGETS = [
    'a[href]',
    'button',
    '.demo-link',
    '.demo-button',
    '[data-clickable="true"]',
    # Add additional safe click targets here
]

# Default ad selectors shown in the Ad Selectors panel.
# Users can add/remove/toggle selectors from the GUI; this list is the factory default.
# M2: bare-'ad' substring defaults removed — they match almost any
# element with "ad" in its id/class/href (e.g. "header", "download").
# Only the plural 'ads' token and explicit sponsor/banner/advertisement
# markers remain.
AD_SELECTORS: List[Dict[str, Any]] = [
    {"selector": "iframe[src*='ads']", "enabled": True},
    {"selector": "ins[class*='ads']", "enabled": True},
    {"selector": "a[href*='ads']", "enabled": True},
    # NOTE: "div[data-ad-*]" / "div[data-ads-*]" were removed: '*' is not a
    # valid suffix wildcard in a CSS attribute name, so those selectors
    # raised on every scan. The over-broad a[href*='go'/'out'/'click'/
    # 'track'] patterns were removed too: they match almost any link.
    {"selector": "[id*='banner']", "enabled": True},
    {"selector": "[class*='banner']", "enabled": True},
    {"selector": "[id*='sponsor']", "enabled": True},
    {"selector": "[class*='sponsor']", "enabled": True},
    {"selector": "div[aria-label*='sponsor']", "enabled": True},
    {"selector": "div[role='button']:has-text('Ad')", "enabled": True},
    {"selector": "div:has-text('Sponsored')", "enabled": True},
    {"selector": "div:has-text('Advertisement')", "enabled": True},
    {"selector": "div:has-text('Promoted')", "enabled": True},
    {"selector": "a[href*='redirect']", "enabled": True},
]

# Paths to the bot settings / cookies cache files. Resolved lazily on first
# use (not at import time) so importing this module has no filesystem /
# app-data side effects; the files themselves live in the same locations.
class _LazyAppDataPath:
    """Path-like object that resolves an app-data path on first use."""

    def __init__(self, filename: str):
        self._filename = filename
        self._path = None

    def _resolve(self):
        if self._path is None:
            self._path = app_data_path(self._filename)
        return self._path

    def __fspath__(self):
        return os.fspath(self._resolve())

    def __str__(self):
        return str(self._resolve())

    def __repr__(self):
        return repr(self._resolve())

    def exists(self):
        return self._resolve().exists()

    def unlink(self, missing_ok: bool = False):
        return self._resolve().unlink(missing_ok=missing_ok)

    def open(self, *args, **kwargs):
        return self._resolve().open(*args, **kwargs)


_BOT_SETTINGS_FILE = _LazyAppDataPath('bot_settings.json')
# Cookie cache path. The '.json' name is legacy: the file now holds an
# encrypted blob (magic b'HXB1' + version + Fernet token, see
# security_manager - v2 blobs are keyed by a DPAPI-bound master key on
# Windows, v1 blobs by the HWID + per-install salt); the path is kept
# so a legacy plaintext cache can be migrated in place by
# _load_cached_cookies().
_COOKIES_CACHE_FILE = _LazyAppDataPath('cookies_cache.json')


# Referrer URLs for different sources
REFERRER_URLS = {
    # Using base referral URLs - actual target URLs will be appended in the referral logic
    'facebook': 'https://lm.facebook.com/l.php',  # Facebook link manager (referral pattern)
    'google': 'https://www.google.com/url',  # Google redirect URL (query params added at runtime)
    'twitter': 'https://t.co',  # Twitter link shortener (referral pattern)
    'telegram': 'https://t.me/s',  # Telegram share URL
    'instagram': 'https://l.instagram.com',  # Instagram link redirect
    'reddit': 'https://out.reddit.com',  # Reddit outbound link tracker
    'linkedin': 'https://www.linkedin.com/redir',  # LinkedIn redirect
    'pinterest': 'https://www.pinterest.com/pin/create/button',  # Pinterest sharing
    'youtube': 'https://www.youtube.com/redirect',  # YouTube redirect
    'tiktok': 'https://www.tiktok.com/redirect',  # TikTok redirect
    'whatsapp': 'https://chat.whatsapp.com',  # WhatsApp share
    'snapchat': 'https://www.snapchat.com/add',  # Snapchat add
    'discord': 'https://discord.gg',  # Discord invite
    'medium': 'https://medium.com/m/global-identity',  # Medium redirect
    'quora': 'https://www.quora.com/share',  # Quora share
    'tumblr': 'https://www.tumblr.com/share',  # Tumblr share
    'vk': 'https://vk.com/share.php',  # VK share
    'weibo': 'https://service.weibo.com/share/share.php',  # Weibo share
    'line': 'https://line.me/R/msg/text'  # LINE share
}

# Search engine configurations for SEARCH VISIT feature
SEARCH_ENGINES = {
    'Google': {
        'url': 'https://www.google.com',
        # Direct search-URL template (primary path): navigates straight to
        # results, skipping the homepage where Google often redirects to
        # consent.google.com or serves no search box. '{q}' is the
        # urlencoded keyword.
        'search_url_template': 'https://www.google.com/search?q={q}&hl=en',
        'search_box_selectors': [
            'textarea[name="q"]',
            'input[name="q"]',
            'textarea[title="Search"]',
            'textarea[aria-label*="Search"]',
            'input[aria-label*="Search"]',
            '[role="combobox"][name="q"]',
        ],
        'results_selector': ['div#search', '[id="rso"]', 'main'],
        'result_links_selector': (
            'div#search a[href], div#rso a[href], '
            'main a[href^="http"], main a[href^="/url"]'
        )
    },
    'Bing': {
        'url': 'https://www.bing.com',
        # Direct search-URL template (primary path, same as Google).
        'search_url_template': 'https://www.bing.com/search?q={q}',
        'search_box_selectors': ['textarea[name="q"]', 'input[name="q"]', '#sb_form_q'],
        'results_selector': ['#b_results', '.b_algo'],
        'result_links_selector': '#b_results a[href], .b_algo a[href]'
    },
    'Yahoo': {
        'url': 'https://www.yahoo.com',
        # Direct search-URL template (primary path, same as Google).
        'search_url_template': 'https://search.yahoo.com/search?p={q}',
        'search_box_selectors': [
            'input[name="p"]',           # Desktop main search input
            '#yschsp',                    # Desktop search helper
            'input#ybar-sbq',             # Desktop search bar query  
            'input[type="search"]',       # Generic search input (mobile/responsive)
            'input[placeholder*="earch"]',# Search input by placeholder text
            'input[aria-label*="earch"]', # Search input by aria-label
            'input.search-box',           # Search box class
            'form[role="search"] input',  # Input within search form
            '#header-search-input',       # Mobile header search
            '.mobile-search input'        # Mobile search container
        ],
        'results_selector': [
            '#web',                        # Desktop results container
            '.searchCenterMiddle',         # Desktop search center
            '#main',                       # Mobile main content
            '.results',                    # Generic results container
            # S3: '[role="main"]' was dropped — it matches the whole
            # results page, not just result links.
            '.compArticleList'             # Mobile article list
        ],
        'result_links_selector': '#web a[href], .searchCenterMiddle a[href], #main a[href], .results a[href]'
    },
    'DuckDuckGo': {
        'url': 'https://duckduckgo.com',
        # Direct search-URL template (primary path, same as Google).
        'search_url_template': 'https://duckduckgo.com/?q={q}',
        'search_box_selectors': ['input[name="q"]', '#search_form_input'],
        'results_selector': ['#links', '.results'],
        'result_links_selector': '#links a[href], .results a[href]'
    },
    'Yandex': {
        'url': 'https://www.yandex.com',
        # Direct search-URL template (primary path, same as Google).
        'search_url_template': 'https://yandex.com/search/?text={q}',
        'search_box_selectors': ['input[name="text"]', '.input__control'],
        'results_selector': ['#search-result', '.serp-list'],
        'result_links_selector': '#search-result a[href], .serp-list a[href]'
    },
    'Baidu': {
        'url': 'https://www.baidu.com',
        # Direct search-URL template (primary path, same as Google).
        'search_url_template': 'https://www.baidu.com/s?wd={q}',
        'search_box_selectors': ['input[name="wd"]', '#kw'],
        'results_selector': ['#content_left', '.result'],
        'result_links_selector': '#content_left a[href], .result a[href]'
    }
}

# Link filtering - URLs to skip when clicking content links
LINK_SKIP_PATTERNS = ['logout', 'login', 'signin', 'signup', 'facebook', 'twitter', 'instagram']

# Human behavior constants
BACK_SCROLL_CHANCE = 0.15  # 15% chance to scroll back up
READING_PAUSE_CHANCE = 0.3  # 30% chance to pause for reading
TIME_BROWSING_BACK_SCROLL_CHANCE = 0.3  # 30% chance to scroll back during time-based browsing


# ============================================================================
# CUSTOM WIDGETS
# ============================================================================

class DragDropTextEdit(QTextEdit):
    """Custom QTextEdit that supports drag and drop of files."""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
    
    def dragEnterEvent(self, event):
        """Handle drag enter event."""
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)
    
    def dragMoveEvent(self, event):
        """Handle drag move event."""
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)
    
    # Maximum size of a dropped .txt file (larger files are refused so a
    # huge drop cannot freeze the UI by loading everything into the editor).
    MAX_DROP_FILE_SIZE = 1 * 1024 * 1024  # 1 MB
    _DROP_READ_CHUNK_SIZE = 64 * 1024  # 64 KB

    def dropEvent(self, event):
        """Handle drop event for files."""
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                file_path = url.toLocalFile()
                if file_path.lower().endswith(('.txt', '.json')):
                    try:
                        file_size = os.path.getsize(file_path)
                        if file_size > self.MAX_DROP_FILE_SIZE:
                            QMessageBox.warning(
                            self, 'Check input',
                                f"'{os.path.basename(file_path)}' is "
                                f"{file_size / (1024 * 1024):.1f} MB; "
                                "only .txt/.json files up to 1 MB can be dropped here."
                            )
                            continue
                        chunks = []
                        with open(file_path, 'r', encoding='utf-8-sig') as f:
                            while True:
                                chunk = f.read(self._DROP_READ_CHUNK_SIZE)
                                if not chunk:
                                    break
                                chunks.append(chunk)
                        content = ''.join(chunks)
                        # L8: a dropped file that parses as a complete JSON
                        # document REPLACES the editor instead of appending
                        # (appending would create two root objects — invalid
                        # JSON). A .json drop goes through the load path
                        # (validate + normalize); a .txt drop replaces with
                        # the raw text when it parses as JSON, and appends
                        # only otherwise.
                        parsed = None
                        parses_as_json = False
                        try:
                            parsed = json.loads(content)
                            parses_as_json = isinstance(parsed, (dict, list))
                        except (json.JSONDecodeError, ValueError):
                            parses_as_json = False
                        if file_path.lower().endswith('.json'):
                            if not parses_as_json:
                                QMessageBox.warning(
                                    self, 'Check input',
                                    f"'{os.path.basename(file_path)}' is not valid JSON.\n\nFix the file, then drop it again."
                                )
                                continue
                            try:
                                validate_rpa_script_data(parsed)
                                normalized = normalize_rpa_script(parsed)
                            except ValueError as err:
                                QMessageBox.warning(
                                    self, 'Check input',
                                    f"'{os.path.basename(file_path)}' is not a valid RPA script: {err}\n\nFix the file, then drop it again."
                                )
                                continue
                            self.setPlainText(json.dumps(normalized, indent=2))
                        elif parses_as_json:
                            self.setPlainText(content)
                        else:
                            current_text = self.toPlainText()
                            if current_text.strip():
                                self.setPlainText(current_text + '\n' + content)
                            else:
                                self.setPlainText(content)
                    except OSError as e:
                        QMessageBox.warning(
                            self, 'Error',
                            f"Could not read '{os.path.basename(file_path)}': {e}\n\nCheck the file and try again."
                        )
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

# ============================================================================
# LOGGING MANAGER
# ============================================================================

# Module-level guard so logging is configured exactly once per process
# (see LogManager._setup_file_logger); _LOG_FILE_HANDLER / _LOG_STREAM_HANDLER
# are the handlers owned by the first LogManager, reused by later instances.
_LOGGING_CONFIGURED = False
_LOG_FILE_HANDLER = None
_LOG_STREAM_HANDLER = None


class LogManager:
    """Centralized logging management."""

    def __init__(self):
        self.logs = []
        # Sweep L1: worker thread appends while the GUI thread can
        # clear() — guard the list with a lock (log/clear/get only).
        self._logs_lock = threading.Lock()
        self.max_logs = 1000
        self.file_logger = None
        self._file_handler = None
        self._stream_handler = None
        self._setup_file_logger()

    def _setup_file_logger(self):
        """Setup file-based logging.

        Logging is configured exactly once per process (module-level guard):
        constructing a second LogManager reuses the existing handlers instead
        of calling basicConfig again and stacking duplicate FileHandlers.

        Sweep B2/B4/B15 + startup B8: the automation log is now a
        RotatingFileHandler (5 MB x 3 backups) instead of an unbounded
        FileHandler; the file handler logs at DEBUG (DEBUG entries used
        to be written as INFO); and setup never aborts startup — an
        unwritable app-data dir falls back to %TEMP%, then to console
        only. Any leftover root FileHandler pointing at startup.log
        (pre-fix startup diagnostics) is removed so the startup log
        stops duplicating the automation log.
        """
        global _LOGGING_CONFIGURED, _LOG_FILE_HANDLER, _LOG_STREAM_HANDLER
        try:
            log_dir = app_data_path('logs')
            log_dir.mkdir(exist_ok=True)
            log_file = log_dir / f'automation_{datetime.now().strftime("%Y%m%d_%H%M%S")}.log'
        except OSError:
            try:
                log_dir = Path(tempfile.gettempdir()) / 'HumanexBot' / 'logs'
                log_dir.mkdir(parents=True, exist_ok=True)
                log_file = log_dir / f'automation_{datetime.now().strftime("%Y%m%d_%H%M%S")}.log'
            except OSError:
                log_dir = None
                log_file = None

        # Round 23: old log files are never deleted (user request) —
        # the folder grows by one file per launch. Print its path once
        # so it can be cleaned manually.
        print(f"Log files are kept in: {log_dir}")

        if _LOGGING_CONFIGURED:
            # Reuse the handlers configured by the first LogManager.
            self._file_handler = _LOG_FILE_HANDLER
            self._stream_handler = _LOG_STREAM_HANDLER
            self.file_logger = logging.getLogger(__name__)
            return

        formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
        root_logger = logging.getLogger()
        # Drop any pre-fix startup.log root handler: startup diagnostics
        # now have their own non-propagating logger, and a leftover root
        # handler would duplicate every automation line into startup.log.
        for _handler in list(root_logger.handlers):
            if isinstance(_handler, logging.FileHandler):
                try:
                    if str(getattr(_handler, 'baseFilename', '')).endswith('startup.log'):
                        root_logger.removeHandler(_handler)
                        _handler.close()
                except Exception:
                    pass
        # Quick fix: the FIRST logging.info() call in the process (e.g.
        # "startup_lock_acquired=..." in main(), before any LogManager
        # exists) makes the logging module call basicConfig() for us,
        # which installs a default-format StreamHandler on the root
        # logger. This setup then added a second, formatted
        # StreamHandler — so every line printed TWICE (once as
        # "INFO:root:..." and once as "2026-... [INFO] ..."), and
        # DEBUG records (asyncio's "Using proactor: IocpProactor")
        # leaked to the terminal through the unfiltered default
        # handler. Drop any pre-existing console handler first, so
        # exactly one console handler remains: the INFO-level one
        # added below, with one format. DEBUG still goes to the log
        # file only (file handler level DEBUG).
        for _handler in list(root_logger.handlers):
            if isinstance(_handler, logging.StreamHandler) and not isinstance(
                _handler, logging.FileHandler
            ):
                root_logger.removeHandler(_handler)
                try:
                    _handler.close()
                except Exception:
                    pass
        file_handler = None
        if log_file is not None:
            try:
                file_handler = logging.handlers.RotatingFileHandler(
                    log_file, maxBytes=5 * 1024 * 1024, backupCount=3,
                    encoding='utf-8')
                file_handler.setFormatter(formatter)
                file_handler.setLevel(logging.DEBUG)
            except OSError:
                file_handler = None
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        stream_handler.setLevel(logging.INFO)

        root_logger.setLevel(logging.DEBUG)
        if file_handler is not None:
            root_logger.addHandler(file_handler)
        root_logger.addHandler(stream_handler)

        _LOG_FILE_HANDLER = file_handler
        _LOG_STREAM_HANDLER = stream_handler
        self._file_handler = file_handler
        self._stream_handler = stream_handler
        _LOGGING_CONFIGURED = True
        self.file_logger = logging.getLogger(__name__)

    def close(self):
        """Close and remove the logging handlers owned by this LogManager.

        Safe to call more than once; after close() a later LogManager()
        configures logging fresh.
        """
        global _LOGGING_CONFIGURED, _LOG_FILE_HANDLER, _LOG_STREAM_HANDLER
        root_logger = logging.getLogger()
        for handler in (self._file_handler, self._stream_handler):
            if handler is not None:
                try:
                    root_logger.removeHandler(handler)
                    handler.close()
                except Exception:
                    pass
        if self._file_handler is not None and _LOG_FILE_HANDLER is self._file_handler:
            _LOG_FILE_HANDLER = None
            _LOG_STREAM_HANDLER = None
            _LOGGING_CONFIGURED = False
        self._file_handler = None
        self._stream_handler = None
        self.file_logger = None
    
    def log(self, message: str, level: str = 'INFO'):
        """Add a log entry."""
        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        log_entry = f'[{timestamp}] [{level}] {message}'
        
        with self._logs_lock:
            self.logs.append(log_entry)
            if len(self.logs) > self.max_logs:
                self.logs.pop(0)
        
        # Log to file (sweep B15: DEBUG keeps its level instead of
        # collapsing to INFO, and a log() after close() no longer raises
        # AttributeError on a None file_logger).
        if self.file_logger is None:
            print(f'[{timestamp}] [{level}] {message}', file=sys.stderr)
            return log_entry
        if level == 'ERROR':
            self.file_logger.error(message)
        elif level == 'WARNING':
            self.file_logger.warning(message)
        elif level == 'DEBUG':
            self.file_logger.debug(message)
        else:
            self.file_logger.info(message)
        
        return log_entry
    
    def get_logs(self) -> List[str]:
        """Get all log entries."""
        with self._logs_lock:
            return self.logs.copy()
    
    def clear_logs(self):
        """Clear all log entries."""
        with self._logs_lock:
            self.logs.clear()


# ============================================================================
# FINGERPRINT MANAGER
# ============================================================================

class FingerprintManager:
    """Manages browser fingerprinting and user agent rotation."""
    
    def __init__(self, platform: str = 'windows'):
        self.platform = platform
        self.user_agent = None
        self.viewport = None
        self.timezone = None
        self.locale = None
        self.hardware_concurrency = None
        self.device_memory = None
        self.canvas_seed = None
        self.webgl_vendor = None
        self.webgl_renderer = None
    
    def generate_fingerprint(self, proxy_location: Optional[Dict[str, str]] = None,
                             user_agent: Optional[str] = None) -> Dict[str, Any]:
        """Generate a realistic browser fingerprint.
        
        If proxy_location is provided, generates fingerprint matching proxy's country.
        This ensures browser location matches proxy location (USA proxy → USA fingerprint).
        
        Args:
            proxy_location: Optional dict with 'country' and 'timezone' from proxy geolocation
            user_agent: the UA the context will actually use (picked by
                create_context from the profile pool, or an imported UA).
                The WebGL GPU is derived from the device named in it
                (M5). The fingerprint makes NO UA or viewport pick of
                its own any more (M1): it used to pick a UA with no
                engine/version filter while create_context made a
                second, independent pick, so the two could disagree on
                OS, browser family and Chrome major — and neither the
                fingerprint UA nor its viewport was ever read anywhere.
                The context's UA (and the profile viewport) are the
                single source of truth; values here are only DERIVED
                from the passed-in UA.
        """
        # The context UA, echoed for logging only — not a separate pick.
        self.user_agent = user_agent
        self.viewport = None
        
        # CRITICAL FIX: Match timezone and locale to proxy location if available
        if proxy_location:
            # Use timezone from proxy location if available
            proxy_timezone = proxy_location.get('timezone')
            if proxy_timezone:
                self.timezone = proxy_timezone
            else:
                # Fallback: Map country to common timezone
                country_code = proxy_location.get('countryCode', '')
                self.timezone = self._get_timezone_for_country(country_code)
            
            # Set locale based on country
            country_code = proxy_location.get('countryCode', '')
            self.locale = self._get_locale_for_country(country_code)
        else:
            # No proxy: use the SYSTEM timezone (None = omit timezone_id
            # so Playwright uses the machine's own zone) and the system
            # locale. A random timezone/locale here is exactly the
            # whoer.net mismatch (e.g. UTC or Tokyo on a US run).
            self.timezone = None
            self.locale = self._system_locale()
        
        # Per-device hardware values (GoLogin screenshot: desktop 4
        # cores / 8 GB). A random hardwareConcurrency was inconsistent
        # with the device the UA claims; consistency with the claimed
        # device beats random variety on whoer.net. platform here is
        # the profile key ('desktop' / 'android' / 'tablet'), set by
        # create_context before generate_fingerprint runs.
        #
        # M5: the WebGL GPU is derived from the device named in the
        # passed-in UA (user_agents.gpu_for_user_agent), NOT one fixed
        # GPU per platform — the old code claimed Mali-G710 for every
        # android run and Adreno 730 for every tablet while the UA
        # named a Galaxy S25 Ultra, OnePlus 13, Pixel 9, Xiaomi 14...
        # When the UA names no device (desktop / Firefox / iPad) or an
        # unmapped one, the GPU override is OMITTED (empty renderer)
        # rather than a specific wrong GPU.
        if self.platform == 'android':
            self.hardware_concurrency = 8
            self.device_memory = 8
            _gpu = gpu_for_user_agent(user_agent) if user_agent else None
            if _gpu is not None:
                self.webgl_vendor, self.webgl_renderer = _gpu
            else:
                self.webgl_vendor = 'Google Inc.'
                self.webgl_renderer = ''
        elif self.platform == 'tablet':
            self.hardware_concurrency = 8
            self.device_memory = 8
            _gpu = gpu_for_user_agent(user_agent) if user_agent else None
            if _gpu is not None:
                self.webgl_vendor, self.webgl_renderer = _gpu
            else:
                self.webgl_vendor = 'Google Inc.'
                self.webgl_renderer = ''
        else:
            # Desktop: 4 cores / 8 GB, NVIDIA RTX 4070 (verbatim from
            # the user's GoLogin screenshot). Desktop UAs carry no
            # device token, so the fixed GPU is at least self-consistent.
            self.hardware_concurrency = 4
            self.device_memory = 8
            self.webgl_vendor = 'Google Inc. (NVIDIA)'
            self.webgl_renderer = 'ANGLE (NVIDIA, NVIDIA GeForce RTX 4070 (0x00002786) Direct3D11 vs_5_0 ps_5_0, D3D11)'
        # Per-session seed for the deterministic fingerprint noise
        # (canvas / WebGL / audio / client rects): stable within this
        # profile's run, different across runs.
        self.canvas_seed = random.randint(0, 2**31 - 1)

        return {
            'user_agent': self.user_agent,
            'timezone': self.timezone,
            'locale': self.locale,
            'hardware_concurrency': self.hardware_concurrency,
            'device_memory': self.device_memory,
            'canvas_seed': self.canvas_seed,
            'webgl_vendor': self.webgl_vendor,
            'webgl_renderer': self.webgl_renderer
        }
    
    @staticmethod
    def _system_locale() -> str:
        """Best-effort system locale as a BCP 47 tag ('en-US')."""
        try:
            import locale as _locale_module
            lang, _encoding = _locale_module.getlocale()
            if lang:
                return lang.replace('_', '-')
        except Exception:
            pass
        return 'en-US'

    def _get_timezone_for_country(self, country_code: str) -> Optional[str]:
        """Map country code to common timezone."""
        # No guess when the country is unknown: returning a wrong zone
        # (the old US default) is exactly the whoer.net timezone
        # mismatch. None means "use the system timezone".
        timezone_map = {
            'US': 'America/New_York',
            'CA': 'America/Toronto',
            'GB': 'Europe/London',
            'DE': 'Europe/Berlin',
            'FR': 'Europe/Paris',
            'IT': 'Europe/Rome',
            'ES': 'Europe/Madrid',
            'NL': 'Europe/Amsterdam',
            'SE': 'Europe/Stockholm',
            'NO': 'Europe/Oslo',
            'DK': 'Europe/Copenhagen',
            'FI': 'Europe/Helsinki',
            'PL': 'Europe/Warsaw',
            'RU': 'Europe/Moscow',
            'JP': 'Asia/Tokyo',
            'CN': 'Asia/Shanghai',
            'IN': 'Asia/Kolkata',
            'SG': 'Asia/Singapore',
            'AU': 'Australia/Sydney',
            'NZ': 'Pacific/Auckland',
            'BR': 'America/Sao_Paulo',
            'MX': 'America/Mexico_City',
            'AR': 'America/Argentina/Buenos_Aires',
        }
        return timezone_map.get(country_code)
    
    def _get_locale_for_country(self, country_code: str) -> str:
        """Map country code to appropriate locale."""
        locale_map = {
            'US': 'en-US',
            'CA': 'en-CA',
            'GB': 'en-GB',
            'AU': 'en-AU',
            'NZ': 'en-NZ',
            'DE': 'de-DE',
            'AT': 'de-AT',
            'CH': 'de-CH',
            'FR': 'fr-FR',
            'BE': 'fr-BE',
            'IT': 'it-IT',
            'ES': 'es-ES',
            'MX': 'es-MX',
            'AR': 'es-AR',
            'NL': 'nl-NL',
            'SE': 'sv-SE',
            'NO': 'no-NO',
            'DK': 'da-DK',
            'FI': 'fi-FI',
            'PL': 'pl-PL',
            'RU': 'ru-RU',
            'JP': 'ja-JP',
            'CN': 'zh-CN',
            'IN': 'en-IN',
            'SG': 'en-SG',
            'BR': 'pt-BR',
        }
        return locale_map.get(country_code, 'en-US')  # Default to US English


# ============================================================================
# HUMAN BEHAVIOR ENGINE
# ============================================================================

def _is_closed_target_error(error: Exception) -> bool:
    """True when a Playwright error means the page/context/browser was
    closed. Such errors are not real failures: the browsing loop should
    exit quietly instead of logging them as errors on every iteration
    (they spam the log after a Stop, when force_close_all() closes the
    pages the scroll loop is still reading)."""
    message = str(error).lower()
    return (
        'target page, context or browser has been closed' in message
        or 'target closed' in message
        or 'browser has been closed' in message
        or 'context or browser has been closed' in message
    )


def _configure_utf8_output() -> None:
    """Force UTF-8 on stdout/stderr.

    Windows consoles and redirected streams default to cp1252, which
    cannot encode the emoji/box-drawing characters used in log messages
    (✅ ✓ 🔍 ℹ️ 🛑 🔴 ━) — every such log call then throws a
    UnicodeEncodeError inside the logging framework. Reconfiguring the
    streams to UTF-8 (errors='replace' as a safety net) fixes it without
    stripping any characters from the messages.
    """
    for stream_name in ('stdout', 'stderr'):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError, OSError):
            pass


class HumanBehavior:
    """Simulates human-like behavior patterns."""
    
    @staticmethod
    async def random_delay(min_ms: int = 500, max_ms: int = 2000):
        """Add random delay to simulate human reaction time."""
        # L5: coerce + swap like scroll_page does for min/max speed —
        # a min_ms > max_ms used to raise ValueError from uniform.
        try:
            min_ms = int(min_ms)
        except (TypeError, ValueError):
            min_ms = 500
        try:
            max_ms = int(max_ms)
        except (TypeError, ValueError):
            max_ms = 2000
        min_ms = max(0, min_ms)
        max_ms = max(0, max_ms)
        if min_ms > max_ms:
            min_ms, max_ms = max_ms, min_ms
        delay = random.uniform(min_ms, max_ms) / 1000
        await asyncio.sleep(delay)
    
    @staticmethod
    async def scroll_page(page: Page, depth_percent: int = None, position: str = 'Intermediate', scroll_type: str = 'Smooth', min_speed: int = 100, max_speed: int = 500, should_stop=None, enable_mouse_movement: bool = True):
        """Scroll page with enhanced human-like behavior - viewport-based, random direction, pauses, mouse movement.
        
        Args:
            page: The page to scroll
            depth_percent: Scroll depth percentage (0-100) - how much to scroll relative to the starting position
            position: Scroll position - 'Top' (scroll down from top), 'Intermediate' (scroll from middle), or 'Bottom' (scroll up from bottom)
            scroll_type: Type of scroll - 'Smooth' or 'Auto'
            min_speed: Minimum speed (pause duration in ms) between scroll steps
            max_speed: Maximum speed (pause duration in ms) between scroll steps
            should_stop: Optional callable returning True when the run should
                stop — checked each scroll iteration (M6). None = never stop.
            enable_mouse_movement: When False, the mouse is not moved
                during scrolling (H2: the Behavior tab's "Enable Mouse
                Movement" checkbox; off used to change nothing).
        """
        try:
            # A closed page has nothing left to scroll: exit quietly
            # instead of logging a "Scroll error" on every iteration.
            if page.is_closed():
                return False
            # Validate/coerce all numeric inputs BEFORE use. These values can
            # come from RPA-script JSON, so a non-int / out-of-range value
            # must never reach the page as interpolated JS (C8) or break
            # random.uniform (min_speed > max_speed raises ValueError, M13).
            if depth_percent is None:
                depth_percent = random.randint(30, 100)
            try:
                depth_percent = int(depth_percent)
            except (TypeError, ValueError):
                depth_percent = 50
            depth_percent = max(0, min(100, depth_percent))
            try:
                min_speed = int(min_speed)
            except (TypeError, ValueError):
                min_speed = 100
            try:
                max_speed = int(max_speed)
            except (TypeError, ValueError):
                max_speed = 500
            min_speed = max(0, min(5000, min_speed))
            max_speed = max(0, min(5000, max_speed))
            if min_speed > max_speed:
                min_speed, max_speed = max_speed, min_speed
            if position not in ('Top', 'Bottom', 'Intermediate'):
                position = 'Intermediate'

            # M6: Stop support — a tall page scrolls for minutes without
            # this; the callable is checked each loop iteration below.
            def _stop_requested() -> bool:
                if should_stop is None:
                    return False
                try:
                    return bool(should_stop())
                except Exception:
                    return False

            # Get page and viewport info
            page_height = await page.evaluate('document.documentElement.scrollHeight')
            viewport_height = await page.evaluate('window.innerHeight')
            page_height = max(0, int(page_height))
            viewport_height = max(1, int(viewport_height))

            # Calculate initial position and target based on position parameter
            if position == 'Top':
                # Start from top (0%) and scroll down to depth_percent
                start_position = 0
                target_scroll = int(page_height * (depth_percent / 100))
                scroll_direction = 1  # scroll down
            elif position == 'Bottom':
                # Start from bottom and scroll up by depth_percent
                start_position = page_height - viewport_height  # Start at actual bottom
                # For Bottom, depth_percent means how much to scroll UP from bottom
                # e.g., depth=50 means scroll up to 50% from bottom (which is 50% of page)
                target_scroll = int(page_height * ((100 - depth_percent) / 100))
                scroll_direction = -1  # scroll up
            else:  # Intermediate
                # Start from 30% and scroll down to start + depth_percent
                start_position = int(page_height * 0.3)
                target_scroll = int(page_height * ((30 + depth_percent * 0.7) / 100))  # Scale to remaining 70%
                scroll_direction = 1  # scroll down

            # Clamp positions to >= 0 (page shorter than viewport makes the
            # Bottom start position negative).
            start_position = max(0, start_position)
            target_scroll = max(0, target_scroll)

            # Scroll to start position first (value passed as an evaluate
            # argument, never interpolated into the JS string).
            await page.evaluate(
                '(top) => window.scrollTo({top: top, behavior: "smooth"})',
                start_position,
            )
            await asyncio.sleep(0.5)
            if _stop_requested():
                return False
            
            current_position = start_position
            
            # Scroll in steps towards target with variable speed
            while (scroll_direction == 1 and current_position < target_scroll) or \
                  (scroll_direction == -1 and current_position > target_scroll):
                if _stop_requested():
                    return False
                # Random step size based on viewport (more realistic).
                # L3: floor the step at 1 px — on a <= 3 px viewport the
                # int() truncation made the step 0, so next_position
                # never moved and this uncapped loop never progressed.
                step = max(1, int(viewport_height * random.uniform(0.3, 0.8))) * scroll_direction
                next_position = current_position + step
                
                # Clamp to valid range based on direction
                if scroll_direction == 1:  # scrolling down
                    next_position = max(start_position, min(next_position, target_scroll))
                else:  # scrolling up
                    next_position = max(target_scroll, min(next_position, start_position))
                
                # ENHANCED: Add mouse movement during scroll (simulating user moving mouse while scrolling)
                # H2: gated on enable_mouse_movement — unchecking the
                # Behavior tab box skips the mouse move entirely.
                if enable_mouse_movement:
                    try:
                        viewport_width = await page.evaluate('window.innerWidth')
                        # R24 F3: clamp the range — a viewport < 200 px made
                        # randint(100, width - 100) raise ValueError, so mouse
                        # movement was silently skipped on every scroll step
                        # for small windows.
                        x = random.randint(0, max(0, viewport_width - 1))
                        y = random.randint(0, max(0, viewport_height - 1))
                        await page.mouse.move(x, y)
                    except Exception:
                        pass
                
                # Use scroll behavior based on scroll_type
                scroll_behavior = 'smooth' if scroll_type == 'Smooth' else 'auto'
                await page.evaluate(
                    '(args) => window.scrollTo({top: args.top, behavior: args.behavior})',
                    {'top': next_position, 'behavior': scroll_behavior},
                )
                
                current_position = next_position
                
                # Variable pause between scrolls (human reading) using min_speed and max_speed
                # Convert ms to seconds for asyncio.sleep
                await asyncio.sleep(random.uniform(min_speed / 1000, max_speed / 1000))
                
                # Occasionally scroll back up a bit (human-like behavior)
                if random.random() < BACK_SCROLL_CHANCE and current_position > viewport_height:
                    back_scroll = int(viewport_height * random.uniform(0.1, 0.3))
                    current_position = max(0, current_position - back_scroll)
                    await page.evaluate(
                        '(top) => window.scrollTo({top: top, behavior: "smooth"})',
                        current_position,
                    )
                    await asyncio.sleep(random.uniform(0.4, 0.9))
                
                # Random pause to simulate reading content
                if random.random() < READING_PAUSE_CHANCE:
                    await asyncio.sleep(random.uniform(1.5, 4.0))
            
            if _stop_requested():
                return False
            # Final idle pause
            await asyncio.sleep(random.uniform(0.8, 2.5))
            return True

        except Exception as e:
            # A page closed mid-scroll (e.g. after Stop) is not an error:
            # exit quietly so time_based_browsing can end the visit.
            if _is_closed_target_error(e):
                return False
            logging.error(f'Scroll error: {e}')
            return False
    
    @staticmethod
    async def mouse_movement(page: Page, x: int, y: int):
        """Simulate natural mouse movement with easing."""
        try:
            # L6: clamp the target to >= 0 — an element at the viewport
            # edge (y = 0, ~0 height) used to yield a negative target,
            # and the jitter below could push a 0-coordinate negative.
            x = max(0, int(x))
            y = max(0, int(y))
            # Get current mouse position (start from 0,0 if not available)
            current_x = 0
            current_y = 0
            
            # Calculate steps for smooth movement
            steps = random.randint(10, 20)
            for i in range(steps):
                # Easing function for natural movement
                progress = (i + 1) / steps
                eased_progress = progress * progress * (3 - 2 * progress)  # Smoothstep
                
                # Calculate intermediate position
                intermediate_x = current_x + (x - current_x) * eased_progress
                intermediate_y = current_y + (y - current_y) * eased_progress
                
                # Add slight randomness
                jitter_x = random.randint(-3, 3)
                jitter_y = random.randint(-3, 3)
                
                await page.mouse.move(
                    max(0, int(intermediate_x + jitter_x)),
                    max(0, int(intermediate_y + jitter_y))
                )
                await asyncio.sleep(random.uniform(0.01, 0.03))
            
        except Exception as e:
            logging.error(f'Mouse movement error: {e}')
    
    @staticmethod
    async def natural_click(page: Page, selector: str, enable_mouse_movement: bool = True):
        """Perform a natural click with delays.

        Returns True only when the click was actually dispatched. A
        click that times out (element covered by another element),
        hits a stale handle, or runs on a closed page returns False.
        When enable_mouse_movement is False (H2: the Behavior tab box
        is unchecked) the click is dispatched directly, without moving
        the mouse to the element first.
        """
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        try:
            if page.is_closed():
                return False
            element = await page.query_selector(selector)
            if not element:
                return False

            # Get element position
            box = await element.bounding_box()
            if not box:
                return False

            # Move mouse to element
            x = box['x'] + box['width'] / 2
            y = box['y'] + box['height'] / 2
            if enable_mouse_movement:
                await HumanBehavior.mouse_movement(page, int(x), int(y))

            # Random pre-click delay
            await asyncio.sleep(random.uniform(0.1, 0.3))

            # Click. Short timeout: the 30 s default hangs the visit
            # when the element is covered by another element (the
            # search-result click bug).
            url_before = page.url
            try:
                pages_before = len(page.context.pages)
            except Exception:
                pages_before = -1
            await element.click(timeout=10000)

            # Random post-click delay
            await asyncio.sleep(random.uniform(0.3, 0.8))

            # Effect check (logged, not a success condition): a click
            # that navigates or opens a tab did something visible.
            try:
                navigated = page.url != url_before or (
                    pages_before >= 0 and len(page.context.pages) > pages_before
                )
            except Exception:
                navigated = False
            if navigated:
                logging.info(f'Natural click on "{selector}": dispatched, navigation observed')
            else:
                logging.info(f'Natural click on "{selector}": dispatched, no navigation observed')
            return True

        except PlaywrightTimeoutError as e:
            logging.error(f'Natural click timed out on "{selector}" (element may be covered by another element): {e}')
            return False
        except Exception as e:
            if _is_closed_target_error(e):
                return False
            logging.error(f'Natural click error: {e}')
            return False
    
    @staticmethod
    async def natural_click_element(page: Page, element, enable_mouse_movement: bool = True):
        """Click a specific element handle with human-like behaviour.

        natural_click() re-queries by selector and clicks the FIRST
        match — for a vetted element (e.g. the random ad click's chosen
        high-confidence element) that can click a DIFFERENT element
        than the one that was checked. This variant clicks the handle
        that was actually vetted. Returns True only when the click was
        dispatched. When enable_mouse_movement is False (H2) the click
        is dispatched directly, without moving the mouse first.
        """
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        try:
            if page.is_closed():
                return False
            if not await element.is_visible():
                return False
            box = await element.bounding_box()
            if not box:
                return False
            x = box['x'] + box['width'] / 2
            y = box['y'] + box['height'] / 2
            if enable_mouse_movement:
                await HumanBehavior.mouse_movement(page, int(x), int(y))
            await asyncio.sleep(random.uniform(0.1, 0.3))
            url_before = page.url
            try:
                pages_before = len(page.context.pages)
            except Exception:
                pages_before = -1
            await element.click(timeout=10000)
            await asyncio.sleep(random.uniform(0.3, 0.8))
            try:
                navigated = page.url != url_before or (
                    pages_before >= 0 and len(page.context.pages) > pages_before
                )
            except Exception:
                navigated = False
            if navigated:
                logging.info('Natural element click: dispatched, navigation observed')
            else:
                logging.info('Natural element click: dispatched, no navigation observed')
            return True
        except PlaywrightTimeoutError as e:
            logging.error(f'Natural element click timed out (element may be covered by another element): {e}')
            return False
        except Exception as e:
            if _is_closed_target_error(e):
                return False
            logging.error(f'Natural element click error: {e}')
            return False

    @staticmethod
    async def idle_pause():
        """Random idle pause to simulate reading/thinking.
        
        Simulates natural reading pauses that occur when humans read content.
        Used to make browsing behavior appear more realistic.
        """
        await asyncio.sleep(random.uniform(2.5, 6.0))
    
    @staticmethod
    async def highlight_text(page: Page, enable_mouse_movement: bool = True):
        """
        Enhanced AI-powered text highlighting to simulate human reading behavior.
        Selects random text elements and highlights them with realistic mouse drag simulation.

        Highlighting IS a mouse drag, so when enable_mouse_movement is
        False (H2: the Behavior tab box is unchecked) there is nothing
        to do and this returns without moving the mouse.
        """
        # A closed page has nothing left to highlight.
        if page.is_closed():
            return
        if not enable_mouse_movement:
            return
        try:
            # Find text elements (paragraphs, divs with text, articles)
            text_elements = await page.query_selector_all('p, div, span, article, section, h1, h2, h3, li')
            
            if not text_elements or len(text_elements) == 0:
                return
            
            # Randomly select 1-3 elements to highlight
            num_highlights = random.randint(1, 3)
            
            for _ in range(num_highlights):
                # Select random element
                element = random.choice(text_elements)
                
                try:
                    # Get bounding box
                    box = await element.bounding_box()
                    if not box:
                        continue
                    
                    # Get text content to ensure it has text
                    text = await element.inner_text()
                    if not text or len(text.strip()) < 10:
                        continue
                    
                    # Calculate highlight start and end positions
                    # Start somewhere in the middle-left of the element
                    # R24 F3: clamp both ranges — a narrow element (< ~33 px
                    # wide for the start, < 20 px for the end) made uniform
                    # raise ValueError and log an ERROR on every attempt.
                    # L6: clamp the results to >= 0 — an element at y = 0
                    # with ~0 height used to yield a negative start_y.
                    start_x = max(0, int(box['x'] + random.uniform(10, max(10, box['width'] * 0.3))))
                    start_y = max(0, int(box['y'] + box['height'] / 2 + random.randint(-5, 5)))
                    
                    # End somewhere in the middle-right (simulating reading direction)
                    end_x = max(0, int(box['x'] + random.uniform(box['width'] * 0.5, max(box['width'] * 0.5, box['width'] - 10))))
                    end_y = max(0, int(box['y'] + box['height'] / 2 + random.randint(-5, 5)))
                    
                    # Move mouse to start position with natural movement
                    await HumanBehavior.mouse_movement(page, start_x, start_y)
                    await asyncio.sleep(random.uniform(0.1, 0.3))
                    
                    # Press mouse down (start selection)
                    await page.mouse.down()
                    try:
                        await asyncio.sleep(random.uniform(0.05, 0.15))

                        # Drag to end position with intermediate steps (more realistic)
                        steps = random.randint(5, 10)
                        for i in range(steps):
                            progress = (i + 1) / steps
                            intermediate_x = int(start_x + (end_x - start_x) * progress)
                            intermediate_y = int(start_y + (end_y - start_y) * progress)

                            # L6: jitter can push a 0-coordinate negative.
                            await page.mouse.move(
                                max(0, intermediate_x + random.randint(-2, 2)),
                                max(0, intermediate_y + random.randint(-2, 2))
                            )
                            await asyncio.sleep(random.uniform(0.02, 0.05))
                    finally:
                        # Always release the mouse, even if the drag fails
                        # mid-way, so mouse.down() is never left held.
                        try:
                            await page.mouse.up()
                        except Exception:
                            pass
                    
                    # Pause to simulate reading the highlighted text
                    await asyncio.sleep(random.uniform(0.5, 2.0))
                    
                    # Click elsewhere to deselect (optional, human-like)
                    if random.random() < 0.5:
                        viewport_width = await page.evaluate('window.innerWidth')
                        viewport_height = await page.evaluate('window.innerHeight')
                        # R24 F3: same clamp as scroll_page — a viewport
                        # < 200 px raised ValueError here too.
                        random_x = random.randint(0, max(0, viewport_width - 1))
                        random_y = random.randint(0, max(0, viewport_height - 1))
                        await page.mouse.click(random_x, random_y)
                        await asyncio.sleep(random.uniform(0.3, 0.8))
                    
                except Exception as e:
                    logging.error(f'Error highlighting text on element: {e}')
                    continue
            
        except Exception as e:
            # Single handler: the old duplicated fallback implementation that
            # used to live here referenced `text_elements`, which is unbound
            # when query_selector_all itself raised, masking the original
            # error with an UnboundLocalError and leaving mouse.down() held.
            logging.error(f'Error in highlight_text: {e}')
    
    @staticmethod
    async def time_based_browsing(page: Page, min_time: int, max_time: int, enable_highlight: bool = False,
                                  consent_manager=None, log_manager=None, should_stop=None,
                                  scroll_depth: Optional[int] = None,
                                  content_ratio: Optional[int] = None,
                                  enable_mouse_movement: bool = True,
                                  enable_idle_pauses: bool = True):
        """
        Simulate advanced human browsing behavior for a specified time period.
        
        Args:
            page: Playwright page object
            min_time: Minimum time to spend in seconds (10-3600, the
                Website tab's range — H1: the old 120-480 clamp silently
                rewrote a 10 s stay to 120 s and a 3600 s stay to 480 s)
            max_time: Maximum time to spend in seconds (10-3600)
            enable_highlight: Enable random text highlighting
            consent_manager: Optional ConsentManager for continuous popup handling
            log_manager: Optional LogManager for logging
            should_stop: Optional callable returning True when the run stopped
            scroll_depth: Scroll depth % for each scroll (H2: the
                Behavior tab value; None keeps the old random 30-100)
            content_ratio: Content Interaction % 0-100 (H2: the chance
                each browsing loop interacts with page content — text
                highlight / scroll back — instead of a plain scroll;
                None keeps the old always-interact behaviour)
            enable_mouse_movement: When False, no mouse movement during
                scrolling/highlighting (H2: the Behavior tab checkbox)
            enable_idle_pauses: When False, the reading/idle sleeps
                between scrolls are skipped (H2: the Behavior tab
                checkbox). The scroll-step pauses inside scroll_page
                are part of scrolling and are unaffected.
        """
        try:
            # Validate and clamp time range (H1 + L4): coerce like
            # scroll_page does, then clamp to the UI's own 10-3600 s
            # range — the values the Website tab promises. A non-int
            # used to raise TypeError inside max/min.
            try:
                min_time = int(min_time)
            except (TypeError, ValueError):
                min_time = 120
            try:
                max_time = int(max_time)
            except (TypeError, ValueError):
                max_time = 120
            min_time = max(10, min(3600, min_time))
            max_time = max(10, min(3600, max_time))
            
            # Ensure min <= max
            if min_time > max_time:
                min_time, max_time = max_time, min_time

            # H2: coerce the behaviour settings the same way; None
            # means "caller did not pass one" (old behaviour).
            if scroll_depth is not None:
                try:
                    scroll_depth = max(0, min(100, int(scroll_depth)))
                except (TypeError, ValueError):
                    scroll_depth = None
            if content_ratio is not None:
                try:
                    content_ratio = max(0, min(100, int(content_ratio)))
                except (TypeError, ValueError):
                    content_ratio = None
            
            # Calculate actual time to spend (between min and max)
            time_to_spend = random.uniform(min_time, max_time)
            start_time = time.time()
            
            # H1: log the EFFECTIVE range actually used, not the raw
            # inputs — the old log printed the unclamped values while
            # the visit ran the clamped ones.
            logging.info(f'Starting time-based browsing for {time_to_spend:.1f} seconds (stay range {min_time}-{max_time}s)')
            
            last_consent_check = start_time  # Track last consent check time
            
            while time.time() - start_time < time_to_spend:
                # Stop promptly when the page is gone (closed by Stop) or
                # the run was stopped: a closed page must not be scrolled
                # for the remaining minutes of this visit.
                if page.is_closed():
                    break
                if should_stop is not None and should_stop():
                    break
                # Scroll depth: the configured value when given (H2),
                # otherwise the old random 30-100.
                if scroll_depth is not None:
                    loop_scroll_depth = scroll_depth
                else:
                    loop_scroll_depth = random.randint(30, 100)

                # Scroll down with human-like behavior. A False return
                # means the page closed mid-scroll: end the visit.
                if not await HumanBehavior.scroll_page(
                    page, loop_scroll_depth,
                    enable_mouse_movement=enable_mouse_movement,
                ):
                    break
                
                # Random reading pause (H2: skipped when idle pauses
                # are disabled).
                if enable_idle_pauses:
                    await asyncio.sleep(random.uniform(2.0, 5.0))
                
                # Periodically check for consent popups (every 10-15 seconds)
                if consent_manager and (time.time() - last_consent_check) > random.uniform(10, 15):
                    try:
                        await consent_manager.handle_consents(page, max_retries=1)
                        last_consent_check = time.time()
                    except Exception:
                        pass  # Silent failure for consent checks during browsing
                
                # H2: content_ratio is the chance this loop interacts
                # with page content (highlight / scroll back) instead
                # of just scrolling on. None keeps the old behaviour
                # (always interact).
                interact = (
                    True if content_ratio is None
                    else random.random() < content_ratio / 100
                )

                # Occasionally highlight text if enabled
                if interact and enable_highlight and random.random() < 0.2:  # 20% chance
                    await HumanBehavior.highlight_text(
                        page, enable_mouse_movement=enable_mouse_movement
                    )
                
                # Occasionally scroll back up
                if interact and random.random() < TIME_BROWSING_BACK_SCROLL_CHANCE:
                    if scroll_depth is not None:
                        back_scroll_depth = random.randint(
                            10, max(10, min(40, scroll_depth))
                        )
                    else:
                        back_scroll_depth = random.randint(10, 40)
                    await HumanBehavior.scroll_page(
                        page, back_scroll_depth,
                        enable_mouse_movement=enable_mouse_movement,
                    )
                    if enable_idle_pauses:
                        await asyncio.sleep(random.uniform(1.0, 3.0))
                
                # Check if we should continue
                elapsed = time.time() - start_time
                if elapsed >= time_to_spend:
                    break
                
                # Random idle pause (H2: the dedicated idle_pause(),
                # which previously had zero callers anywhere).
                if enable_idle_pauses:
                    await HumanBehavior.idle_pause()
                else:
                    # No idle pause: yield briefly so a Stop / page
                    # close is still noticed promptly.
                    await asyncio.sleep(0.1)
            
            logging.info(f'Completed time-based browsing ({time.time() - start_time:.1f} seconds)')

        except Exception as e:
            # A closed page (Stop / context closed) ends the visit
            # quietly instead of logging an error.
            if _is_closed_target_error(e):
                return
            logging.error(f'Time-based browsing error: {e}')


# ============================================================================
# CONSENT MANAGER - ADVANCED VERSION
# ============================================================================

class ConsentManager:
    """Advanced automatic cookie banner, popup, and consent dialog handler.
    
    Handles all types of consent popups including:
    - Cookie banners and GDPR notices
    - Permission requests (notifications, location, etc.)
    - Modal overlays and dialogs
    - Shadow DOM elements
    - Multiple sequential popups
    - iFrame-based consent managers
    """
    
    # Maximum handled-popup identifiers kept; the set is cleared when full
    # so it cannot grow unbounded over the app lifetime (L4).
    MAX_HANDLED_POPUPS = 500

    def __init__(self, log_manager: LogManager):
        self.log_manager = log_manager
        self.handled_popups = set()  # Track handled popups to avoid duplicates

    def _remember_handled_popup(self, element_id: str) -> None:
        """Record a handled popup, clearing the set when it hits the cap."""
        if len(self.handled_popups) >= self.MAX_HANDLED_POPUPS:
            self.handled_popups.clear()
        self.handled_popups.add(element_id)

    def reset_handled_popups(self) -> None:
        """Clear handled-popup memory; call after a navigation (new page state)."""
        self.handled_popups.clear()

    # Bare generic labels that only count as consent when they are the
    # WHOLE label (exact equality). A "Book now" / "Yesterday" /
    # "Continue to checkout" label must never match on a substring.
    _GENERIC_CONSENT_LABELS = frozenset({
        'ok', 'okay', 'yes', 'continue', 'proceed', 'confirm',
        'allow', 'enable', 'got it',
    })

    @staticmethod
    def _consent_text_matches(text: str, phrases) -> bool:
        """Whole-word/phrase match for consent button labels.

        Normalise the label (lower, collapse whitespace). A phrase
        matches iff it appears as a whole word or whole phrase
        (``\b`` boundaries; inner spaces match any whitespace).
        Bare generic words (``ok``, ``yes``, ...) match ONLY on exact
        equality with the whole label.
        """
        label = ' '.join((text or '').lower().split())
        if not label:
            return False
        for phrase in phrases:
            phrase = ' '.join(phrase.lower().split())
            if not phrase:
                continue
            if phrase in ConsentManager._GENERIC_CONSENT_LABELS:
                if label == phrase:
                    return True
                continue
            pattern = r'\b' + r'\s+'.join(
                re.escape(part) for part in phrase.split(' ')
            ) + r'\b'
            if re.search(pattern, label):
                return True
        return False

    async def _popup_id(self, element) -> str:
        """Stable id for a consent element (tag|id|class|text[:50])."""
        try:
            return await element.evaluate(
                'el => (el.tagName || "") + "|" + (el.id || "") + "|" +'
                ' (typeof el.className === "string" ? el.className : "") + "|" +'
                ' (el.textContent || "").trim().slice(0, 50)'
            )
        except Exception:
            return ''

    async def _is_consent_dialog(self, dialog) -> bool:
        """True when a dialog is itself a consent dialog.

        Checks the dialog's own text/class/id and its ancestors'
        class/id for a cookie/consent/gdpr/privacy marker. The dialog's
        role alone does NOT qualify (H2): a checkout / delete-confirm /
        payment dialog is also role="dialog".
        """
        try:
            return await dialog.evaluate(
                """(el) => {
                    const re = /cookie|consent|gdpr|privacy/i;
                    const text = (el.textContent || '');
                    if (re.test(text)) return true;
                    let node = el;
                    while (node) {
                        if (node.getAttribute) {
                            const cls = (typeof node.className === 'string' ? node.className : '');
                            const id = node.id || '';
                            if (re.test(cls) || re.test(id)) return true;
                        }
                        node = node.parentElement;
                    }
                    return false;
                }"""
            )
        except Exception:
            return False

    async def _click_consent(self, element, label: str) -> bool:
        """Click a consent control and verify it actually went away.

        Returns True only when the click was dispatched AND the control
        is no longer visible afterwards. A click that times out (element
        covered by another element), hits a stale handle, or leaves the
        dialog on screen returns False so the caller tries the next
        strategy instead of recording a fake success.
        """
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            await element.click(timeout=10000)
        except (PlaywrightError, PlaywrightTimeoutError) as e:
            self.log_manager.log(
                f'Consent click failed ({label}): {e}', 'WARNING'
            )
            return False
        await asyncio.sleep(0.3)
        try:
            if await element.is_visible():
                self.log_manager.log(
                    f'Consent clicked but dialog still visible ({label})', 'WARNING'
                )
                return False
        except Exception:
            pass  # Detached from the page = dismissed.
        self.log_manager.log(f'✓ Clicked consent: "{label}"')
        return True

    async def handle_consents(self, page: Page, max_retries: int = 3) -> bool:
        """Detect and handle consent dialogs with multiple strategies and retries.
        
        Args:
            page: Playwright Page object
            max_retries: Maximum number of retry attempts (default: 3)
            
        Returns:
            bool: True if any consent was handled, False otherwise
        """
        try:
            self.log_manager.log('🔍 Checking for consent dialogs...')
            
            # Wait a bit for dialogs to appear
            await asyncio.sleep(1.5)
            
            overall_handled = False
            
            # Try multiple times to catch delayed or sequential popups
            for retry in range(max_retries):
                handled = False
                
                # Strategy 1: Text-based button detection (comprehensive)
                handled = await self._handle_text_based_buttons(page)
                if handled:
                    overall_handled = True
                    await asyncio.sleep(1)  # Wait for popup to close
                    continue  # Check for more popups
                
                # Strategy 2: Role-based dialog detection
                handled = await self._handle_role_based_dialogs(page)
                if handled:
                    overall_handled = True
                    await asyncio.sleep(1)
                    continue
                
                # Strategy 3: Common CSS class-based detection
                handled = await self._handle_css_class_based_popups(page)
                if handled:
                    overall_handled = True
                    await asyncio.sleep(1)
                    continue
                
                # Strategy 4: iFrame-based consent managers
                handled = await self._handle_iframe_consents(page)
                if handled:
                    overall_handled = True
                    await asyncio.sleep(1)
                    continue
                
                # Strategy 5: Modal overlays and backdrops
                handled = await self._handle_modal_overlays(page)
                if handled:
                    overall_handled = True
                    await asyncio.sleep(1)
                    continue
                
                # Strategy 6: Shadow DOM elements
                handled = await self._handle_shadow_dom_consents(page)
                if handled:
                    overall_handled = True
                    await asyncio.sleep(1)
                    continue
                
                # If nothing was found in this iteration, break early
                if not handled:
                    break
            
            if overall_handled:
                self.log_manager.log('✅ Successfully handled consent dialog(s)')
            else:
                self.log_manager.log('ℹ️  No consent dialogs detected')
            
            return overall_handled
            
        except Exception as e:
            self.log_manager.log(f'⚠️  Consent handler error: {e}', 'ERROR')
            return False

    async def _is_inside_consent_container(self, element) -> bool:
        """True when the element sits inside a consent container.

        A consent container is an ancestor (or the element itself) with
        role dialog/alertdialog, aria-modal="true", or a class/id
        containing cookie/consent/gdpr/privacy. role="alert" qualifies
        only when a consent marker is also present (M9). The unscoped
        strategies (text scan, iframes) must only click elements that pass
        this check, so an ordinary page's "OK" / "Continue" button is never
        clicked as if it were a cookie banner (R24 F1).
        """
        try:
            return await element.evaluate(
                """(el) => {
                    const re = /cookie|consent|gdpr|privacy/i;
                    let node = el;
                    let sawConsentMarker = false;
                    while (node) {
                        if (node.getAttribute) {
                            const role = (node.getAttribute('role') || '').toLowerCase();
                            if (role === 'dialog' || role === 'alertdialog') return true;
                            if ((node.getAttribute('aria-modal') || '').toLowerCase() === 'true') return true;
                            const cls = (typeof node.className === 'string' ? node.className : '');
                            const id = node.id || '';
                            if (re.test(cls) || re.test(id)) {
                                sawConsentMarker = true;
                                return true;
                            }
                            if (role === 'alert' && sawConsentMarker) return true;
                        }
                        node = node.parentElement;
                    }
                    return false;
                }"""
            )
        except Exception:
            return False

    async def _handle_text_based_buttons(self, page: Page) -> bool:
        """Strategy 1: Detect buttons by text content.

        Only accept/allow/agree texts count as a handled consent. Reject /
        settings texts are never clicked here. Bare generic words ('ok',
        'yes', 'continue', ...) are dropped from this page-wide scan
        (CONSENT_UNSCOPED_BUTTON_TEXTS) and every candidate must sit inside
        a consent container, so an ordinary page's "OK" button is never
        clicked as if it were a cookie banner (R24 F1). Text matching uses
        locator.filter(has_text=...) so texts containing quotes (e.g.
        "j'accepte") need no selector escaping (M15).
        """
        try:
            base_locators = ['button', 'a', '[role="button"]', 'div[onclick]', 'span[onclick]']
            for text in CONSENT_UNSCOPED_BUTTON_TEXTS:
                for base in base_locators:
                    try:
                        elements = await page.locator(base).filter(has_text=text).all()
                        for element in elements:
                            # Check if element is visible and clickable
                            is_visible = await element.is_visible()
                            if is_visible:
                                # R24 F1: only click inside a consent
                                # container (dialog/banner); an ordinary
                                # page's button with the same text is not
                                # a consent control.
                                if not await self._is_inside_consent_container(element):
                                    continue
                                # Stable identifier (tag/id/class/text) instead
                                # of outerHTML[:100], which collides and churns.
                                element_id = await self._popup_id(element)
                                if element_id in self.handled_popups:
                                    continue

                                # Human-like delay before clicking
                                await HumanBehavior.random_delay(500, 1500)
                                if await self._click_consent(element, text):
                                    self._remember_handled_popup(element_id)
                                    await asyncio.sleep(0.5)
                                    return True
                    except Exception:
                        continue
            return False
        except Exception:
            return False
    
    async def _handle_role_based_dialogs(self, page: Page) -> bool:
        """Strategy 2: Detect dialogs by ARIA roles.

        H2: a dialog only counts when it is itself a consent dialog —
        an accept-worded button in a checkout / delete-confirm /
        payment dialog is never clicked. Button labels match
        whole-word only; bare generics ('ok', 'yes', ...) match only
        as the whole label.
        """
        try:
            # Check for dialogs, alertdialogs, and modals
            role_selectors = [
                '[role="dialog"]',
                '[role="alertdialog"]',
                '[role="alert"]',
                '[aria-modal="true"]'
            ]

            for role_selector in role_selectors:
                dialogs = await page.query_selector_all(role_selector)
                for dialog in dialogs:
                    is_visible = await dialog.is_visible()
                    if is_visible:
                        # H2: the dialog itself must be a consent
                        # dialog (a role="dialog" alone does not
                        # qualify — see _is_consent_dialog).
                        if not await self._is_consent_dialog(dialog):
                            continue
                        # Look for accept/allow buttons within dialog
                        buttons = await dialog.query_selector_all('button, a, [role="button"]')
                        for button in buttons:
                            try:
                                text = (await button.inner_text()).lower()
                                # Whole-word match only; bare generics
                                # match only as the whole label.
                                # Reject/settings phrases must never count as success.
                                if self._consent_text_matches(text, CONSENT_ACCEPT_BUTTON_TEXTS):
                                    element_id = await self._popup_id(button)
                                    if element_id and element_id in self.handled_popups:
                                        continue
                                    await HumanBehavior.random_delay(500, 1500)
                                    if await self._click_consent(button, text[:30]):
                                        if element_id:
                                            self._remember_handled_popup(element_id)
                                        return True
                            except Exception:
                                continue
            return False
        except Exception:
            return False
    
    async def _handle_css_class_based_popups(self, page: Page) -> bool:
        """Strategy 3: Detect popups by common CSS class patterns."""
        try:
            # Common class name patterns for cookie/consent banners
            class_patterns = [
                '[class*="cookie"]',
                '[class*="consent"]',
                '[class*="gdpr"]',
                '[class*="privacy"]',
                '[class*="banner"]',
                '[class*="notice"]',
                '[id*="cookie"]',
                '[id*="consent"]',
                '[id*="gdpr"]'
            ]
            
            for pattern in class_patterns:
                containers = await page.query_selector_all(pattern)
                for container in containers:
                    is_visible = await container.is_visible()
                    if is_visible:
                        # M4: the container itself must be a consent
                        # container — class patterns alone are broad
                        # (e.g. [class*="banner"] matches ad banners).
                        if not await self._is_inside_consent_container(container):
                            continue
                        # Look for buttons inside
                        buttons = await container.query_selector_all('button, a, [role="button"]')
                        for button in buttons:
                            try:
                                text = (await button.inner_text()).lower()
                                # Whole-word match only; bare generics
                                # match only as the whole label.
                                if self._consent_text_matches(text, ['accept', 'allow', 'agree', 'ok', 'okay', 'got it']):
                                    if not await self._is_inside_consent_container(button):
                                        continue
                                    element_id = await self._popup_id(button)
                                    if element_id and element_id in self.handled_popups:
                                        continue
                                    await HumanBehavior.random_delay(500, 1500)
                                    if await self._click_consent(button, text[:30]):
                                        if element_id:
                                            self._remember_handled_popup(element_id)
                                        return True
                            except Exception:
                                continue
            return False
        except Exception:
            return False
    
    async def _handle_iframe_consents(self, page: Page) -> bool:
        """Strategy 4: Handle consent managers in iframes."""
        try:
            # Get all iframes
            frames = page.frames
            for frame in frames:
                if frame == page.main_frame:
                    continue
                
                try:
                    # M10: only consent-manager frames (or at least not
                    # ad/chat frames) may be clicked inside. Empty /
                    # about:blank frame URLs fall back to the container
                    # check alone.
                    frame_url = (frame.url or '').lower()
                    if frame_url and not frame_url.startswith('about:'):
                        frame_host = frame_url.split('://', 1)[-1].split('/', 1)[0]
                        ad_chat_markers = (
                            'doubleclick', 'googlesyndication', 'ads',
                            'advert', 'chat', 'intercom', 'zendesk',
                            'drift', 'hubspot',
                        )
                        if any(m in frame_host for m in ad_chat_markers):
                            continue
                    # Check for consent-related content in iframe (accept texts only)
                    for text in ['accept', 'agree', 'allow', 'ok', 'okay', 'consent']:
                        for base in ['button', 'a']:
                            try:
                                elements = await frame.locator(base).filter(has_text=text).all()
                                for element in elements:
                                    is_visible = await element.is_visible()
                                    if is_visible:
                                        # R24 F1: same container check
                                        # inside each frame — an "OK" in
                                        # an ad/chat/login frame is not a
                                        # consent control.
                                        if not await self._is_inside_consent_container(element):
                                            continue
                                        # Frame-relative id, prefixed with
                                        # the frame URL to avoid cross-frame
                                        # collisions.
                                        element_id = await self._popup_id(element)
                                        if element_id:
                                            element_id = f'{frame.url}|{element_id}'
                                        if element_id and element_id in self.handled_popups:
                                            continue
                                        await HumanBehavior.random_delay(500, 1500)
                                        if await self._click_consent(element, f'iframe: {text}'):
                                            if element_id:
                                                self._remember_handled_popup(element_id)
                                            return True
                            except Exception:
                                continue
                except Exception:
                    continue
            return False
        except Exception:
            return False
    
    async def _handle_modal_overlays(self, page: Page) -> bool:
        """Strategy 5: Handle modal overlays and backdrops.

        R24 F1: the accept button is searched for INSIDE the high-z-index
        overlay elements only. The old code collected the overlays and then
        clicked the first page-wide button with a matching label — which
        could be an ordinary page button nowhere near the overlay.
        """
        try:
            # High-z elements (typically popups/modals) as handles, so the
            # button search below can be scoped inside each one.
            array_handle = await page.evaluate_handle("""() => {
                const elements = Array.from(document.querySelectorAll('*'));
                return elements.filter(el => {
                    const style = window.getComputedStyle(el);
                    const zIndex = parseInt(style.zIndex);
                    return zIndex > 1000 && style.display !== 'none' && style.visibility !== 'hidden';
                });
            }""")
            try:
                props = await array_handle.get_properties()
                # Document order: parents before children, so the first
                # handles are the outermost overlays. Cap the work.
                for key in sorted((k for k in props if k.isdigit()), key=int)[:20]:
                    element = props[key].as_element()
                    if element is None:
                        continue
                    # M4: the overlay itself must be a consent
                    # container — a high-z sticky header / chat widget /
                    # video player is not a consent dialog.
                    try:
                        if not await self._is_inside_consent_container(element):
                            continue
                    except Exception:
                        continue
                    try:
                        buttons = await element.query_selector_all('button, a, [role="button"]')
                    except Exception:
                        continue
                    for button in buttons:
                        try:
                            text = (await button.inner_text()).lower()
                            if self._consent_text_matches(text, ['accept', 'agree', 'allow', 'ok', 'okay', 'got it']):
                                if await button.is_visible():
                                    element_id = await self._popup_id(button)
                                    if element_id and element_id in self.handled_popups:
                                        continue
                                    await HumanBehavior.random_delay(500, 1500)
                                    if await self._click_consent(button, text[:30]):
                                        if element_id:
                                            self._remember_handled_popup(element_id)
                                        return True
                        except Exception:
                            continue
            finally:
                await array_handle.dispose()
            return False
        except Exception:
            return False
    
    async def _handle_shadow_dom_consents(self, page: Page) -> bool:
        """Strategy 6: Handle consents in Shadow DOM elements.

        R24 F1: whole-word matching only — the old substring test matched
        "Book now", "Cookie settings" and "Look" on the bare 'ok'. The
        button must be visible, and the click goes through _click_consent
        (which verifies the dialog actually closed) instead of a raw
        button.click() that returned True unconditionally.
        """
        try:
            button_handle = await page.evaluate_handle("""() => {
                const re = /\\b(accept|agree|allow|consent)\\b/i;
                const consentRe = /cookie|consent|gdpr|privacy/i;
                const hosts = Array.from(document.querySelectorAll('*'))
                    .filter(el => el.shadowRoot);
                for (const host of hosts) {
                    // M11: the shadow host must itself be consent-related
                    // (light-DOM equivalent of the container check).
                    let node = host;
                    let isConsentHost = false;
                    while (node) {
                        if (node.getAttribute) {
                            const role = (node.getAttribute('role') || '').toLowerCase();
                            if (role === 'dialog' || role === 'alertdialog'
                                || (node.getAttribute('aria-modal') || '').toLowerCase() === 'true') {
                                isConsentHost = true;
                                break;
                            }
                            const cls = (typeof node.className === 'string' ? node.className : '');
                            const id = node.id || '';
                            if (consentRe.test(cls) || consentRe.test(id)) {
                                isConsentHost = true;
                                break;
                            }
                        }
                        node = node.parentElement;
                    }
                    if (!isConsentHost) continue;
                    const buttons = host.shadowRoot.querySelectorAll('button, a, [role="button"]');
                    for (const button of buttons) {
                        const label = (button.textContent || '').trim().toLowerCase();
                        const style = window.getComputedStyle(button);
                        const rect = button.getBoundingClientRect();
                        const visible = rect.width > 0 && rect.height > 0
                            && style.visibility !== 'hidden' && style.display !== 'none';
                        if (!visible) continue;
                        if (re.test(label) || label === 'ok' || label === 'okay') {
                            return button;
                        }
                    }
                }
                return null;
            }""")
            try:
                element = button_handle.as_element()
                if element is None:
                    return False
                try:
                    label = (await element.inner_text())[:30]
                except Exception:
                    label = 'shadow-dom consent'
                await HumanBehavior.random_delay(500, 1500)
                return await self._click_consent(element, label)
            finally:
                await button_handle.dispose()
        except Exception:
            return False
    
# ============================================================================
# SPONSORED CLICK ENGINE
# ============================================================================

def _classify_selector(selector: str) -> str:
    """Classify a CSS selector string as 'iframe', 'href', or 'normal'.

    Returns one of: 'iframe', 'href', 'normal'.
    Classification is based on simple string heuristics so future selector
    types can be added here without touching call-sites.
    """
    import re
    s = selector.strip()
    if not s:
        return 'normal'
    s_lower = s.lower()
    # iframe selector: starts with 'iframe' as an element name
    # (handles: iframe, iframe[...], iframe.class, iframe#id, iframe:...)
    if re.match(r'^iframe[\s\[.#:>~+,]|^iframe$', s_lower):
        return 'iframe'
    # href selector: [href...] attribute selector or a[href...]
    if re.search(r'\[href', s_lower):
        return 'href'
    return 'normal'


def _is_valid_css_selector(selector: str) -> bool:
    """Lightweight structural check for a user-entered CSS selector.

    No browser page exists when a selector is added from the GUI, so
    this checks structure only: balanced [], () and quotes, no control
    characters, non-empty. A selector that passes here is still vetted
    per-scan (an invalid one is logged and skipped, never fatal).
    """
    s = selector.strip()
    if not s:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return False
    stack = []
    pairs = {']': '[', ')': '('}
    quote = None
    escaped = False
    for ch in s:
        if escaped:
            escaped = False
            continue
        if ch == '\\':
            escaped = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            continue
        if ch in '[(':
            stack.append(ch)
        elif ch in '])':
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not stack and quote is None


class RandomAdClickEngine:
    """Handles random ad / promo click interactions with unified selector support.

    Accepts any mix of CSS selectors (iframe, href, div, ins, anchor, normal)
    through ``custom_random_targets``.  Built-in safe selectors are always
    included as a baseline and are classified automatically.
    """

    def __init__(self, log_manager: LogManager, confidence_threshold: float = 0.7,
                 custom_random_targets: Optional[List[str]] = None,
                 should_stop: Optional[Callable[[], bool]] = None):
        self.log_manager = log_manager
        self.confidence_threshold = confidence_threshold
        # L9: checked between attempts and before each iframe click so
        # a stop request ends the ad-click loop promptly.
        self._should_stop = should_stop
        # Hrefs of ads clicked recently (cap 50, then cleared): without
        # this the bot clicks the same ad on every repeat visit to a
        # page.
        self._recently_clicked_ads = set()

        # Build a single merged target list from built-in + custom selectors.
        # Duplicates are preserved only once; order: built-ins first, then custom.
        all_selectors: List[str] = list(SAFE_SPONSORED_SELECTORS) + list(SAFE_IFRAME_SELECTORS)
        for s in (custom_random_targets or []):
            s = s.strip()
            if s and s not in all_selectors:
                all_selectors.append(s)

        # Partition into iframe selectors and non-iframe selectors.
        self._iframe_selectors: List[str] = [
            s for s in all_selectors if _classify_selector(s) == 'iframe'
        ]
        self._normal_selectors: List[str] = [
            s for s in all_selectors if _classify_selector(s) != 'iframe'
        ]

        # Keep a reference to all selectors for logging.
        self._all_selectors = all_selectors

    # Tag allow-list for clickable ad/promo elements. Anything else
    # (inputs, selects, scripts, ...) is never a safe click target.
    _SAFE_CLICK_TAGS = {'a', 'button', 'div', 'ins', 'span', 'iframe'}

    def _denylisted(self, href: str, text: str) -> bool:
        """True when a RANDOM_CLICK_DENYLIST entry appears in href or text."""
        haystack_href = (href or '').lower()
        haystack_text = (text or '').lower()
        return any(
            entry in haystack_href or entry in haystack_text
            for entry in AutomationWorker.RANDOM_CLICK_DENYLIST
        )

    async def is_safe_element(self, element, page: Page) -> bool:
        """Check if element is safe to click.

        Returns True only if the element is visible, has a non-empty
        bounding box at least partly inside the viewport, is not disabled
        or aria-hidden, and its tag is on the click allow-list. Anything
        that cannot be verified is unsafe (False).
        """
        try:
            if not await element.is_visible():
                return False

            box = await element.bounding_box()
            if not box or box['width'] <= 0 or box['height'] <= 0:
                return False

            viewport = page.viewport_size
            if viewport:
                # Must overlap the viewport (not hidden off-screen).
                if (box['x'] + box['width'] <= 0 or box['y'] + box['height'] <= 0
                        or box['x'] >= viewport['width']
                        or box['y'] >= viewport['height']):
                    return False

            tag_info = await element.evaluate(
                """el => ({
                    tag: (el.tagName || '').toLowerCase(),
                    disabled: !!el.disabled,
                    ariaHidden: el.getAttribute('aria-hidden') === 'true',
                    type: (el.getAttribute('type') || '').toLowerCase(),
                    inForm: !!el.closest('form')
                })"""
            )
            if tag_info.get('tag') not in self._SAFE_CLICK_TAGS:
                return False
            if tag_info.get('disabled') or tag_info.get('ariaHidden'):
                return False
            # Never click a submit control (could submit a form / pay).
            if tag_info.get('type') == 'submit':
                return False
            # M1: a typeless <button> inside a form defaults to submit.
            if (tag_info.get('tag') == 'button' and tag_info.get('type') == ''
                    and tag_info.get('inForm')):
                return False

            return True
        except Exception:
            return False

    async def calculate_confidence(self, element) -> float:
        """Calculate confidence score for an element."""
        try:
            score = 0.0

            # Check visibility
            is_visible = await element.is_visible()
            if not is_visible:
                return 0.0

            score += 0.3

            # Check size
            box = await element.bounding_box()
            if box and box['width'] > 50 and box['height'] > 30:
                score += 0.3

            # Check position (not hidden off-screen)
            if box and box['x'] >= 0 and box['y'] >= 0:
                score += 0.2

            # Check if has text or image
            text = await element.inner_text()
            if text and len(text.strip()) > 0:
                score += 0.2

            return score

        except Exception:
            return 0.0

    async def find_random_ad_elements(self, page: Page) -> List:
        """Find clickable ad/promo elements using all normal (non-iframe) selectors."""
        safe_elements = []

        try:
            selectors = self._normal_selectors
            self.log_manager.log(f'Random-ad search: checking {len(selectors)} selector(s)')

            seen = set()
            for selector in selectors:
                try:
                    elements = await page.query_selector_all(selector)
                    for element in elements:
                        # L8: dedup by handle across selectors.
                        handle_id = id(element)
                        if handle_id in seen:
                            continue
                        seen.add(handle_id)
                        # M1: never pool a denylisted element (logout /
                        # checkout / payment / ...), checked BEFORE the
                        # confidence score so it can never be clicked.
                        try:
                            href = (await element.get_attribute('href') or '').lower()
                        except Exception:
                            href = ''
                        try:
                            inner = (await element.inner_text() or '').lower()
                        except Exception:
                            inner = ''
                        if self._denylisted(href, inner):
                            continue
                        # M2: only leaf controls are click candidates —
                        # a matched container (div/span/...) is never
                        # clicked itself. (_SAFE_CLICK_TAGS is left
                        # alone: is_safe_element is shared with the
                        # iframe path, whose demo targets may be divs.)
                        try:
                            tag = (await element.evaluate(
                                'el => (el.tagName || "").toLowerCase()'
                            )) or ''
                        except Exception:
                            tag = ''
                        if tag not in {'a', 'button', 'ins'}:
                            continue
                        is_safe = await self.is_safe_element(element, page)
                        if not is_safe:
                            continue

                        confidence = await self.calculate_confidence(element)
                        if confidence >= self.confidence_threshold:
                            safe_elements.append({
                                'element': element,
                                'selector': selector,
                                'confidence': confidence,
                                'selector_type': _classify_selector(selector),
                            })

                except Exception as e:
                    self.log_manager.log(f'Error finding elements for selector "{selector}": {e}', 'WARNING')
                    continue

            # L8: cap the pool so a selector-heavy page cannot return
            # hundreds of candidates.
            if len(safe_elements) > 50:
                self.log_manager.log(
                    f'Random-ad candidate list capped at 50 '
                    f'(found {len(safe_elements)})'
                )
                safe_elements = safe_elements[:50]

            self.log_manager.log(f'Found {len(safe_elements)} random ad element(s)')
            return safe_elements

        except Exception as e:
            self.log_manager.log(f'Find random ad elements error: {e}', 'ERROR')
            return []

    async def find_ad_iframes(self, page: Page) -> List:
        """Find visible iframes using all iframe selectors."""
        safe_iframes = []

        try:
            selectors = self._iframe_selectors
            self.log_manager.log(f'iFrame search: checking {len(selectors)} iframe selector(s)')

            for selector in selectors:
                try:
                    elements = await page.query_selector_all(selector)
                    for element in elements:
                        try:
                            # Only include visible iframes
                            if await element.is_visible():
                                safe_iframes.append(element)
                        except Exception:
                            continue
                except Exception as e:
                    self.log_manager.log(f'Error finding iframes for selector "{selector}": {e}', 'WARNING')
                    continue

            self.log_manager.log(f'Found {len(safe_iframes)} iframe(s)')
            return safe_iframes

        except Exception as e:
            self.log_manager.log(f'Find ad iframes error: {e}', 'ERROR')
            return []

    async def _ad_href(self, item) -> str:
        """Best-effort href of a found ad element ('' when it has none)."""
        try:
            href = await item['element'].get_attribute('href')
            return (href or '').strip()
        except Exception:
            return ''

    async def click_inside_iframe(self, page: Page, iframe_element, enable_mouse_movement: bool = True) -> bool:
        """Search inside an iframe for clickable targets and perform a human-like click.

        When enable_mouse_movement is False (H2: the Behavior tab box
        is unchecked) the element is clicked directly, without moving
        the mouse to it first.
        """
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        try:
            # Obtain the content frame of the iframe element
            frame = await iframe_element.content_frame()
            if not frame:
                self.log_manager.log('iFrame has no accessible content frame – skipping', 'WARNING')
                return False

            # Search for clickable targets inside the frame using SAFE_CLICK_TARGETS
            # Add additional safe click targets to SAFE_CLICK_TARGETS at the top of the file
            for target_selector in SAFE_CLICK_TARGETS:
                try:
                    elements = await frame.query_selector_all(target_selector)
                    for element in elements:
                        try:
                            if not await element.is_visible():
                                continue
                            box = await element.bounding_box()
                            if not box:
                                continue

                            # M3: vet the candidate like a normal ad
                            # element (submit / denylisted targets are
                            # never clicked inside a frame either).
                            if not await self.is_safe_element(element, page):
                                continue
                            try:
                                _href = (await element.get_attribute('href') or '').lower()
                            except Exception:
                                _href = ''
                            try:
                                _inner = (await element.inner_text() or '').lower()
                            except Exception:
                                _inner = ''
                            if self._denylisted(_href, _inner):
                                continue
                            # L9: stop promptly when asked.
                            if self._should_stop is not None and self._should_stop():
                                return False

                            # Human-like mouse movement to element centre, then click
                            x = box['x'] + box['width'] / 2
                            y = box['y'] + box['height'] / 2
                            if enable_mouse_movement:
                                await HumanBehavior.mouse_movement(page, round(x), round(y))
                            await asyncio.sleep(random.uniform(0.1, 0.3))
                            # Short timeout: a covered element can never
                            # receive the click (the SERP-click bug) and
                            # the 30 s default hangs the visit.
                            try:
                                frame_url_before = frame.url
                                pages_before = len(page.context.pages)
                                await element.click(timeout=10000)
                            except PlaywrightTimeoutError as click_error:
                                self.log_manager.log(
                                    f'iFrame click timed out for "{target_selector}" '
                                    '(element may be covered): '
                                    f'{str(click_error)[:120]}', 'WARNING'
                                )
                                continue
                            await asyncio.sleep(random.uniform(0.3, 0.8))

                            # M3: success ONLY when the frame navigated
                            # or a new tab opened; a dispatched click
                            # that did nothing is not a success.
                            navigated = frame.url != frame_url_before
                            opened_tab = len(page.context.pages) > pages_before
                            if navigated or opened_tab:
                                self.log_manager.log(
                                    f'✓ iFrame click success – target selector: "{target_selector}"'
                                    f' (frame navigated: {navigated}, new tab: {opened_tab})'
                                )
                                return True  # Return immediately on first successful click
                            self.log_manager.log(
                                f'iFrame click dispatched for "{target_selector}" '
                                'but nothing navigated — trying next candidate',
                                'WARNING',
                            )
                            continue
                        except Exception as click_error:
                            self.log_manager.log(
                                f'iFrame click failed for "{target_selector}": '
                                f'{str(click_error)[:120]}', 'WARNING'
                            )
                            continue
                except Exception as e:
                    self.log_manager.log(
                        f'Error searching inside iframe for "{target_selector}": {e}', 'WARNING'
                    )
                    continue

            self.log_manager.log('No clickable target found inside iframe')
            return False

        except Exception as e:
            self.log_manager.log(f'click_inside_iframe error: {e}', 'ERROR')
            return False

    async def perform_random_ad_click(self, page: Page, ratio: float, enable_mouse_movement: bool = True):
        """Attempt a random ad click based on ratio.  Tries normal selectors first,
        then falls back to iframe selectors.  Ignores empty/invalid selectors safely.

        When enable_mouse_movement is False (H2: the Behavior tab box
        is unchecked) the chosen ad element is clicked directly,
        without moving the mouse to it first.
        """
        MAX_RETRIES = 3

        try:
            # Random decision based on ratio (ratio is 0.0–1.0)
            if random.random() > ratio:
                self.log_manager.log('Skipping random ad click (ratio check)')
                return False

            for attempt in range(1, MAX_RETRIES + 1):
                # L9: stop promptly when asked.
                if self._should_stop is not None and self._should_stop():
                    self.log_manager.log('Random ad click stopped (should_stop set)')
                    return False
                if attempt > 1:
                    self.log_manager.log(f'Random ad click retry attempt {attempt}/{MAX_RETRIES}')

                # --- Normal / href / div / ins / anchor selector path ---
                elements = await self.find_random_ad_elements(page)
                self.log_manager.log(
                    f'Random-ad selector scan: {len(elements)} element(s) found (attempt {attempt})'
                )

                if elements:
                    # Prefer an ad not clicked recently: without this
                    # the bot clicks the same ad on every repeat visit
                    # to a page. Falls back to the full list when
                    # everything was clicked recently.
                    fresh = []
                    for item in elements:
                        if await self._ad_href(item) not in self._recently_clicked_ads:
                            fresh.append(item)
                    pool = fresh if fresh else elements
                    selected = random.choice(pool)
                    sel_type = selected.get('selector_type', 'normal')
                    self.log_manager.log(
                        f'Clicking random-ad element (type: {sel_type}, '
                        f'confidence: {selected["confidence"]:.2f}, '
                        f'selector: "{selected["selector"]}")'
                    )
                    # Click the VETTED element handle, not the first
                    # element matching the selector (natural_click()
                    # re-queries and can click a different element).
                    success = await HumanBehavior.natural_click_element(
                        page, selected['element'],
                        enable_mouse_movement=enable_mouse_movement,
                    )
                    if success:
                        href = await self._ad_href(selected)
                        if href:
                            self._recently_clicked_ads.add(href)
                            if len(self._recently_clicked_ads) > 50:
                                self._recently_clicked_ads.clear()
                        self.log_manager.log('✓ Random ad click succeeded')
                        return True
                    self.log_manager.log('Random ad element click returned False – will retry', 'WARNING')
                    continue

                # --- iFrame fallback path ---
                iframes = await self.find_ad_iframes(page)
                self.log_manager.log(
                    f'iFrame scan: {len(iframes)} iframe(s) found (attempt {attempt})'
                )
                for iframe in iframes:
                    success = await self.click_inside_iframe(
                        page, iframe,
                        enable_mouse_movement=enable_mouse_movement,
                    )
                    if success:
                        self.log_manager.log('✓ iFrame random ad click succeeded')
                        return True

                if not iframes:
                    self.log_manager.log('No random ad elements or iframes found')

                self.log_manager.log(
                    f'No click target found on attempt {attempt}/{MAX_RETRIES}', 'WARNING'
                )

            self.log_manager.log(
                f'Random ad click gave up after {MAX_RETRIES} attempt(s)', 'WARNING'
            )
            return False

        except Exception as e:
            self.log_manager.log(f'Random ad click error: {e}', 'ERROR')
            return False


# ============================================================================
# SCRIPT EXECUTOR
# ============================================================================

class ScriptExecutor:
    """Executes RPA scripts with JSON-based steps.

    Conditional/loop steps are interpreted by _execute_steps, which
    recurses into nested step lists:

    - ``if``: ``condition_type`` / ``condition_value`` /
      ``condition_selector`` (see _evaluate_condition); the ``then_steps``
      list runs when the condition holds, ``else_steps`` otherwise.
      A legacy free-text ``condition`` string is treated as an
      element-exists check on the selector it names; it is never
      evaluated as code.
    - ``forLoopTimes``: repeats ``steps`` ``iterations`` times (alias
      ``count``), clamped to MAX_LOOP_TIMES.
    - ``forLoopElements``: runs ``steps`` once per element matching
      ``selector``, capped at MAX_LOOP_ELEMENTS. Inside the loop,
      ``self.loop_element`` is the current element: a ``click``/``input``
      step with no selector acts on it; a step WITH a selector behaves
      exactly as outside the loop.
    - ``while``: repeats ``steps`` while the condition holds, bounded by
      ``max_iterations`` (clamped to MAX_WHILE_ITERATIONS) and a
      per-loop wall-clock ``timeout`` in ms.
    - ``break``: exits the innermost enclosing loop only. It is
      implemented as a return signal ('break') from _execute_steps, so
      unlike the old global flag it can never leak into an outer loop.
      A 'break' with no enclosing loop ends the rest of the script.
    - ``quitBrowser`` ends the whole run: it returns a 'quit' signal
      that propagates out of every enclosing loop/if.

    Safety caps (all enforced here, even for scripts that bypass
    validation on the run path): loops are bounded as above, nesting
    depth is capped at MAX_NESTING_DEPTH, and every condition failure
    evaluates to False instead of crashing the script. No CAPTCHA
    solving or stealth behaviour is implemented.
    """

    # Hard caps for loop/condition execution (see class docstring).
    MAX_LOOP_TIMES = 100
    MAX_LOOP_ELEMENTS = 50
    MAX_WHILE_ITERATIONS = 100
    DEFAULT_WHILE_TIMEOUT_MS = 60000
    MAX_WHILE_TIMEOUT_MS = 600000
    MAX_NESTING_DEPTH = 10
    # H3: typing caps — a pasted text at the builder's 5000 ms/char max
    # would otherwise type for minutes with Stop unable to interrupt it.
    MAX_INPUT_TEXT_CHARS = 2000
    MAX_INPUT_TYPING_SECONDS = 120

    def __init__(self, log_manager: LogManager, consent_manager: Optional['ConsentManager'] = None,
                 should_stop=None, proxy_error_handler=None):
        self.log_manager = log_manager
        self.current_page = None
        self.consent_manager = consent_manager
        self.context = None
        # Stop support (R3): a callable returning True when the user
        # asked to stop the run — the same pattern time_based_browsing
        # uses (should_stop=lambda: not self.running). None = never stop.
        self.should_stop = should_stop
        # Proxy-error callback (R2): called as handler(context) when a
        # navigate step dies on a proxy error, so the worker can mark
        # that proxy failed instead of retrying it. None = log only.
        self.proxy_error_handler = proxy_error_handler
        # Failed-step counter (R4): incremented by _step_error for every
        # step that logs an ERROR; execute_script returns False when it
        # is non-zero so the slot counts the run as a failure.
        self.failed_step_count = 0
        # Set when the script was stopped by the user (R3): the caller
        # checks this so a stop is not counted as a failure.
        self.was_stopped = False
        # H1: set when a quitBrowser step ends the run — the caller checks
        # this (like was_stopped) so the slot does not relaunch a browser
        # and does not count the quit as a failure.
        self.was_quit = False
        # Last error swallowed by execute_script (R19 A): the caller
        # checks it so a user-closed browser (TargetClosedError) is
        # recognised instead of counting as a script failure. None
        # when the last run finished without an exception.
        self.last_error = None
        # Element / index of the current forLoopElements iteration, or
        # None / -1 outside such a loop. A click/input step with no
        # selector acts on loop_element while it is set.
        self.loop_element = None
        self.loop_index = -1

    def _step_error(self, idx: int, message: str) -> None:
        """Log a step failure at ERROR and count it for the script result.

        Every step failure in _execute_steps goes through here so
        execute_script can return False when any step failed (R4).
        """
        self.failed_step_count += 1
        # F5: most branch-level failures (navigate/click/input/close)
        # are swallowed here, never reaching execute_script's outer
        # handler — so last_error stayed None and the slot's R19 A
        # user-closed-browser check never fired. Record a
        # closed-target failure so the caller can tell it apart from
        # a real script failure (other messages never match).
        if _is_closed_target_error(message):
            self.last_error = message
        self.log_manager.log(f'✗ Step {idx + 1}: {message}', 'ERROR')

    def _check_stop(self) -> bool:
        """True when the user asked to stop the run (R3)."""
        try:
            return bool(self.should_stop is not None and self.should_stop())
        except Exception:
            return False

    async def _type_text(self, selector: str, text: str, typing_delay: float, idx: int) -> Optional[str]:
        """Type *text* into *selector* one character at a time.

        H3: Stop is checked inside the character loop (the per-step check
        cannot interrupt a long paste), and each pass is capped at
        MAX_INPUT_TYPING_SECONDS so a slow typing delay can never block
        the run for minutes. Returns 'stop' when the user stopped the
        run, else None. A timeout breaks out early — the caller's
        verification then fails the step with a clear message instead of
        hanging.
        """
        deadline = time.monotonic() + self.MAX_INPUT_TYPING_SECONDS
        for char in text:
            if self._check_stop():
                self.was_stopped = True
                self.log_manager.log(
                    f'■ Step {idx + 1}: Typing interrupted by stop', 'INFO'
                )
                return 'stop'
            if time.monotonic() >= deadline:
                self.log_manager.log(
                    f'⚠ Step {idx + 1}: Typing timed out after '
                    f'{self.MAX_INPUT_TYPING_SECONDS}s — typed text is '
                    'incomplete',
                    'WARNING',
                )
                break
            await self.current_page.type(
                selector, char,
                delay=random.uniform(typing_delay * 0.8, typing_delay * 1.2),
            )
        return None

    @staticmethod
    def _is_proxy_error_text(error: Exception) -> bool:
        """True when an exception is a proxy/connection failure.

        Same rule as AutomationWorker._is_proxy_error: a proxy failure
        must abort the step at once instead of being retried.
        """
        text = str(error).lower()
        return 'proxy' in text or 'net::err' in text

    @staticmethod
    def _step_field(step: Dict[str, Any], key: str, default: Any = None) -> Any:
        """Return a step field, flat or inside its 'config' dict.

        Normalized scripts store fields flat on the step, but raw
        (un-normalized) scripts may nest them under 'config'.
        """
        if key in step:
            return step.get(key)
        config = step.get('config')
        if isinstance(config, dict) and key in config:
            return config.get(key)
        return default

    @staticmethod
    def _coerce_count(value: Any, default: int) -> int:
        """Coerce a loop count to int, falling back to *default*.

        Accepts ints and int-like strings ('5'); bools and anything
        unparseable fall back. The result is NOT clamped here — callers
        clamp against the relevant MAX_* cap and log when they do.
        """
        try:
            if isinstance(value, bool):
                raise TypeError('bool is not a count')
            return int(value)
        except (TypeError, ValueError):
            return default

    def _nested_steps(self, step: Dict[str, Any], key: str) -> List[Dict[str, Any]]:
        """Return a step's nested step list (*key*), or [] if absent.

        A non-list value is a malformed script: log an error and treat
        it as empty rather than crashing the run (validation rejects it
        on the load/save paths).
        """
        nested = self._step_field(step, key, [])
        if nested is None:
            return []
        if not isinstance(nested, list):
            self.failed_step_count += 1
            self.log_manager.log(
                f"✗ Step '{step.get('type')}': '{key}' must be a list — "
                'nested steps skipped',
                'ERROR',
            )
            return []
        return nested

    async def _evaluate_condition(self, step: Dict[str, Any]) -> bool:
        """Evaluate an 'if' / 'while' condition. Never raises.

        Structured format (written by the GUI panels, validated by
        script_utils.validate_rpa_script_data):

        - ``condition_type``: 'element_exists' | 'text_contains' |
          'url_contains' | 'title_contains'
        - ``condition_selector``: CSS selector, used by 'element_exists'
          and (to scope the text) by 'text_contains'. Falls back to the
          step's plain 'selector' field.
        - ``condition_value``: text to look for (text_contains /
          url_contains / title_contains). Matching is a case-insensitive
          substring search.

        Legacy format: a free-text ``condition`` string (what the old GUI
        panel stored, e.g. ``page.locator(".x").is_visible()``). The
        quoted selector is extracted when present, otherwise the bare
        string is used as a CSS selector for an element-exists check.
        Free-form code is NEVER evaluated.

        Any failure (no page, bad selector, Playwright error, missing
        condition) evaluates to False and is logged, so a bad condition
        can only skip a branch / end a loop, never crash the script.
        """
        condition_type = self._step_field(step, 'condition_type', '')
        condition_value = self._step_field(step, 'condition_value', '')
        condition_selector = (
            self._step_field(step, 'condition_selector', '')
            or self._step_field(step, 'selector', '')
        )

        if not isinstance(condition_type, str) or not condition_type:
            # Legacy free-text condition: recover a selector from it.
            legacy = self._step_field(step, 'condition', '')
            if not isinstance(legacy, str) or not legacy.strip():
                self.log_manager.log(
                    "⚠ Condition has no 'condition_type'/'condition' — "
                    'treated as false',
                    'WARNING',
                )
                return False
            match = re.search(
                r'''locator\(\s*["']([^"']+)["']''', legacy
            )
            if match:
                condition_type = 'element_exists'
                condition_selector = match.group(1)
            elif '(' not in legacy and ' ' not in legacy.strip():
                condition_type = 'element_exists'
                condition_selector = legacy.strip()
            else:
                self.log_manager.log(
                    '⚠ Free-form code conditions are not supported '
                    f"(got {legacy!r}) — treated as false. Use "
                    "'condition_type' / 'condition_value' / "
                    "'condition_selector' instead.",
                    'WARNING',
                )
                return False

        if condition_type not in (
            'element_exists', 'text_contains', 'url_contains', 'title_contains'
        ):
            self.log_manager.log(
                f"⚠ Unknown condition_type {condition_type!r} — "
                'treated as false',
                'WARNING',
            )
            return False

        if self.current_page is None:
            self.log_manager.log(
                '⚠ Condition evaluated with no page available — '
                'treated as false',
                'WARNING',
            )
            return False

        try:
            if condition_type == 'element_exists':
                if not isinstance(condition_selector, str) or not condition_selector.strip():
                    self.log_manager.log(
                        "⚠ 'element_exists' needs a non-empty "
                        "'condition_selector' — treated as false",
                        'WARNING',
                    )
                    return False
                elements = await self.current_page.query_selector_all(
                    condition_selector
                )
                return len(elements) > 0

            needle = condition_value if isinstance(condition_value, str) else str(condition_value)
            if not needle:
                self.log_manager.log(
                    f"⚠ '{condition_type}' needs a non-empty "
                    "'condition_value' — treated as false",
                    'WARNING',
                )
                return False
            needle = needle.lower()

            if condition_type == 'text_contains':
                if isinstance(condition_selector, str) and condition_selector.strip():
                    elements = await self.current_page.query_selector_all(
                        condition_selector
                    )
                    for element in elements:
                        try:
                            text = await element.inner_text()
                        except Exception:
                            continue
                        if needle in (text or '').lower():
                            return True
                    return False
                body_text = await self.current_page.inner_text('body')
                return needle in (body_text or '').lower()

            if condition_type == 'url_contains':
                return needle in (self.current_page.url or '').lower()

            # title_contains
            title = await self.current_page.title()
            return needle in (title or '').lower()

        except Exception as e:
            self.log_manager.log(
                f'⚠ Condition evaluation failed ({condition_type}): {e} — '
                'treated as false',
                'WARNING',
            )
            return False
    
    async def execute_script(self, script: Dict[str, Any], context: BrowserContext):
        """Execute a full RPA script with enhanced error handling and logging.

        Returns True only when the script ran to the end with zero failed
        steps. Returns False when any step failed (R4) so the caller
        counts the run as a failure instead of resetting its backoff.
        A user stop is not a failure: it sets was_stopped and returns
        False, and the caller must check was_stopped first.
        """
        try:
            self.context = context
            self.failed_step_count = 0
            self.was_stopped = False
            self.was_quit = False
            self.last_error = None
            steps = script.get('steps', [])

            # Execute steps with loop control. _execute_steps returns a
            # control signal: None (ran to the end), 'break' (a break
            # step with no enclosing loop — remaining steps are skipped),
            # 'quit' (quitBrowser ended the run from inside a loop/if),
            # or 'stop' (the user pressed Stop — abort cleanly, R3).
            signal = await self._execute_steps(steps, 0, len(steps))
            if signal == 'break':
                self.log_manager.log(
                    "⚠ 'break' outside any loop — remaining steps skipped",
                    'WARNING',
                )
            if signal == 'stop':
                self.was_stopped = True
                self.log_manager.log('■ RPA script stopped by user')
                return False
            if signal == 'quit':
                # H1: quitBrowser ends the whole run by design — the quit
                # itself is not a failure; any earlier failed steps still
                # count via failed_step_count below.
                self.was_quit = True
                self.log_manager.log('■ RPA script ended by quitBrowser')

            if self.failed_step_count > 0:
                self.log_manager.log(
                    f'Script execution completed with '
                    f'{self.failed_step_count} failed step(s)',
                    'ERROR',
                )
                return False

            self.log_manager.log('Script execution completed')
            return True

        except Exception as e:
            # R19 A: remember the swallowed error so the RPA slot loop
            # can tell a user-closed browser (TargetClosedError) from a
            # real script failure.
            self.last_error = e
            self.log_manager.log(f'Script execution error: {e}', 'ERROR')
            return False

    async def _execute_steps(self, steps: List[Dict[str, Any]], start_idx: int, end_idx: int, _depth: int = 0, _deadline: float = None):
        """Execute a range of steps, recursing into nested step lists.

        Returns a control signal: None when the range ran to the end,
        'break' when a 'break' step was hit (the innermost enclosing
        loop consumes it; an 'if' propagates it), 'quit' when a
        'quitBrowser' step ended the run (propagates out of everything),
        'stop' when the user stopped the run, or 'timeout' when the
        _deadline passed down by an enclosing 'while' loop expired
        (L4: checked between steps, inside nested loops too).

        Nested-step depth is capped at MAX_NESTING_DEPTH so a malicious
        or malformed script cannot recurse forever. Per-step errors are
        logged and execution continues with the next step, as before.
        """
        if _depth > self.MAX_NESTING_DEPTH:
            self.failed_step_count += 1
            self.log_manager.log(
                f'✗ Nested steps too deep (>{self.MAX_NESTING_DEPTH}) — '
                'refusing to execute deeper levels',
                'ERROR',
            )
            return None

        idx = start_idx
        while idx < end_idx:
            # L4: a deadline passed down by an enclosing 'while' loop is
            # honoured between steps, not just between loop iterations.
            if _deadline is not None and time.monotonic() >= _deadline:
                return 'timeout'
            # R3: Stop must interrupt a running script — check before
            # every step, not just between browsers.
            if self._check_stop():
                self.was_stopped = True
                self.log_manager.log('■ RPA script stopped by user', 'INFO')
                return 'stop'

            try:
                # L5: the step fetch lives inside the per-step try, so a
                # malformed (non-dict) step fails just that step instead
                # of aborting the whole script.
                step = steps[idx]
                if not isinstance(step, dict):
                    raise TypeError(
                        f"step must be an object, got {type(step).__name__}"
                    )
                step_type = step.get('type')
                self.log_manager.log(f'▶ Starting step {idx + 1}/{len(steps)}: {step_type}')
                if step_type == 'newPage':
                    # Always create a new page when newPage action is used
                    # This ensures New Tab action works properly in RPA Script Creator
                    try:
                        # Check if context has existing pages
                        if not self.current_page and self.context.pages:
                            # R7: in a persistent context the first page
                            # may be a leftover (not blank / already
                            # closed). Reuse it only when it is alive and
                            # blank; otherwise open a fresh page.
                            existing = self.context.pages[0]
                            if not existing.is_closed() and (existing.url or '') in ('about:blank', ''):
                                self.current_page = existing
                                self.log_manager.log(f'✓ Step {idx + 1}: Using existing page')
                            else:
                                self.current_page = await self.context.new_page()
                                self.log_manager.log(f'✓ Step {idx + 1}: New page/tab opened successfully')
                        else:
                            # Create a new page/tab
                            self.current_page = await self.context.new_page()
                            self.log_manager.log(f'✓ Step {idx + 1}: New page/tab opened successfully')
                        
                        # Handle consent popups if consent manager is available
                        if self.consent_manager and self.current_page:
                            try:
                                await self.consent_manager.handle_consents(self.current_page)
                            except Exception as e:
                                self.log_manager.log(f'Consent handler error: {e}', 'WARNING')
                    except Exception as e:
                        self._step_error(idx, f'Failed to create new page: {e}')
                
                elif step_type == 'navigate':
                    url = step.get('url', '')
                    timeout = step.get('timeout', 30000)
                    if self.current_page:
                        # R2: verify the landing — a 4xx/5xx, browser
                        # error page, or proxy error page must never be
                        # logged as a successful navigation.
                        try:
                            response = await self.current_page.goto(url, wait_until='domcontentloaded', timeout=timeout)
                        except Exception as nav_error:
                            if self._is_proxy_error_text(nav_error):
                                if self.proxy_error_handler is not None and self.context is not None:
                                    try:
                                        self.proxy_error_handler(self.context)
                                    except Exception:
                                        pass
                                self._step_error(idx, f'Navigation failed: proxy error reaching {url} ({nav_error})')
                            else:
                                self._step_error(idx, f'Navigation failed: {nav_error}')
                        else:
                            status = response.status if response is not None else None
                            landed_url = self.current_page.url or ''
                            if status is not None and status >= 400:
                                self._step_error(idx, f'Navigation failed: {url} returned HTTP {status}')
                            elif landed_url.startswith('chrome-error://'):
                                if self.proxy_error_handler is not None and self.context is not None:
                                    try:
                                        self.proxy_error_handler(self.context)
                                    except Exception:
                                        pass
                                self._step_error(idx, f'Navigation failed: browser error page for {url}')
                            else:
                                self.log_manager.log(f'✓ Step {idx + 1}: Navigated to {url}')

                                # Handle consent popups after navigation if consent manager is available
                                if self.consent_manager:
                                    try:
                                        # New page state: previously handled popups
                                        # no longer apply.
                                        self.consent_manager.reset_handled_popups()
                                        await self.consent_manager.handle_consents(self.current_page)
                                    except Exception as e:
                                        self.log_manager.log(f'Consent handler error: {e}', 'WARNING')
                    else:
                        self._step_error(idx, 'No page available')
                elif step_type == 'wait':
                    # Support randomized wait ranges. The sleep is
                    # interruptible (R3): Stop during a long wait ends
                    # the script instead of sleeping to the end.
                    duration = step.get('duration', 1000)
                    min_duration = step.get('min_duration', duration)
                    max_duration = step.get('max_duration', duration)

                    actual_duration = random.uniform(min_duration, max_duration) / 1000
                    waited = 0.0
                    while waited < actual_duration:
                        if self._check_stop():
                            self.was_stopped = True
                            self.log_manager.log(f'■ Step {idx + 1}: Wait interrupted by stop', 'INFO')
                            return 'stop'
                        chunk = min(0.25, actual_duration - waited)
                        await asyncio.sleep(chunk)
                        waited += chunk
                    self.log_manager.log(f'✓ Step {idx + 1}: Waited {actual_duration:.2f}s')
                
                elif step_type == 'scroll':
                    if self.current_page:
                        depth = step.get('depth', 50)
                        position = step.get('position', 'Intermediate')
                        scroll_type = step.get('scroll_type', 'Smooth')
                        min_speed = step.get('min_speed', 100)
                        max_speed = step.get('max_speed', 500)
                        
                        # Human-like scroll with natural behavior. The
                        # return value is the truth: scroll_page returns
                        # False on a closed page (R5) — never log a
                        # success for a scroll that did not happen.
                        scrolled = await HumanBehavior.scroll_page(
                            self.current_page,
                            depth,
                            position,
                            scroll_type=scroll_type,
                            min_speed=min_speed,
                            max_speed=max_speed,
                            should_stop=self._check_stop
                        )
                        if scrolled:
                            self.log_manager.log(f'✓ Step {idx + 1}: Scrolled to depth {depth}% from {position} ({scroll_type} type)')
                        else:
                            self._step_error(idx, f'Scroll skipped — page closed or unavailable (depth {depth}%)')
                    else:
                        self._step_error(idx, 'No page available')
                
                elif step_type == 'click':
                    selector = step.get('selector', '')
                    confidence = step.get('confidence', 0.8)
                    
                    if not selector and self.loop_element is not None:
                        # Inside forLoopElements: a click with no selector
                        # acts on the current matched element.
                        try:
                            await self.loop_element.click(timeout=10000)
                            self.log_manager.log(f'✓ Step {idx + 1}: Clicked loop element #{self.loop_index + 1}')
                        except Exception as e:
                            self._step_error(idx, f'Click failed on loop element #{self.loop_index + 1}: {e}')
                    elif self.current_page and selector:
                        # Click with confidence scoring
                        try:
                            await self.current_page.wait_for_selector(selector, timeout=5000)
                            
                            # Check if element is visible (confidence check)
                            is_visible = await self.current_page.is_visible(selector)
                            
                            if is_visible:
                                # Natural click with human behavior. The
                                # return value is the truth: only log a
                                # success when the click was actually
                                # dispatched.
                                clicked = await HumanBehavior.natural_click(self.current_page, selector)
                                if clicked:
                                    self.log_manager.log(f'✓ Step {idx + 1}: Clicked {selector} (confidence: {confidence})')
                                else:
                                    self._step_error(idx, f'Click failed on {selector} (timeout, covered or stale element)')
                            else:
                                self._step_error(idx, f'Element not visible: {selector}')
                        except Exception as e:
                            self._step_error(idx, f'Click failed on {selector}: {e}')
                    else:
                        self._step_error(idx, 'No page or selector')
                
                elif step_type == 'input':
                    selector = step.get('selector', '')
                    text = step.get('text', '')
                    typing_delay = step.get('typing_delay', 100)  # ms between keystrokes
                    
                    if not selector and self.loop_element is not None:
                        # Inside forLoopElements: an input with no selector
                        # fills the current matched element.
                        try:
                            await self.loop_element.fill(text)
                            # R1: verify the value landed in the loop
                            # element, same as the page path above.
                            try:
                                loop_typed = await self.loop_element.input_value()
                            except Exception:
                                loop_typed = None
                            if loop_typed is None or loop_typed != text:
                                try:
                                    await self.loop_element.fill(text)
                                    loop_typed = await self.loop_element.input_value()
                                except Exception:
                                    loop_typed = None
                            if loop_typed is None or loop_typed != text:
                                self._step_error(idx, f'Input verification failed on loop element #{self.loop_index + 1}: typed value {loop_typed!r} != {text!r} after retype')
                            else:
                                self.log_manager.log(f'✓ Step {idx + 1}: Typed text into loop element #{self.loop_index + 1}')
                        except Exception as e:
                            self._step_error(idx, f'Input failed on loop element #{self.loop_index + 1}: {e}')
                    elif self.current_page and selector:
                        try:
                            await self.current_page.wait_for_selector(selector, timeout=5000)
                            
                            # Clear existing text
                            await self.current_page.fill(selector, '')

                            # H3: cap the text — an unbounded paste at the
                            # builder's 5000 ms/char max would type for
                            # minutes; only the first MAX_INPUT_TEXT_CHARS
                            # are typed (and verified against).
                            if len(text) > self.MAX_INPUT_TEXT_CHARS:
                                self.log_manager.log(
                                    f'⚠ Step {idx + 1}: Input text capped at '
                                    f'{self.MAX_INPUT_TEXT_CHARS} characters '
                                    f'({len(text)} given)',
                                    'WARNING',
                                )
                                text = text[:self.MAX_INPUT_TEXT_CHARS]
                            # Type with human-like delay (H3: stop-checked
                            # per character, time-capped — see _type_text).
                            if await self._type_text(selector, text, typing_delay, idx) == 'stop':
                                return 'stop'

                            # R1: verify the typed value actually landed —
                            # a swallowed / mistyped value must never be
                            # logged as "✓ Typed". Retype once, then ERROR.
                            try:
                                typed_value = await self.current_page.input_value(selector)
                            except Exception:
                                typed_value = None
                            if typed_value is None or typed_value != text:
                                try:
                                    await self.current_page.fill(selector, '')
                                    if await self._type_text(selector, text, typing_delay, idx) == 'stop':
                                        return 'stop'
                                    typed_value = await self.current_page.input_value(selector)
                                except Exception:
                                    typed_value = None
                            if typed_value is None or typed_value != text:
                                self._step_error(idx, f'Input verification failed on {selector}: typed value {typed_value!r} != {text!r} after retype')
                            else:
                                self.log_manager.log(f'✓ Step {idx + 1}: Typed text into {selector}')
                        except Exception as e:
                            self._step_error(idx, f'Input failed on {selector}: {e}')
                    else:
                        self._step_error(idx, 'No page or selector')
                
                elif step_type == 'closePage':
                    if self.current_page:
                        # L2: drop the reference BEFORE closing — if
                        # close() raises, later steps must not keep acting
                        # on the closed page object.
                        page = self.current_page
                        self.current_page = None
                        try:
                            await page.close()
                        except Exception as e:
                            self._step_error(idx, f'Failed to close page: {e}')
                        else:
                            self.log_manager.log(f'✓ Step {idx + 1}: Page closed')
                    else:
                        self._step_error(idx, 'No page to close')
                
                elif step_type == 'refresh':
                    # Refresh Webpage — checked like navigate (L3): a 4xx/5xx
                    # or browser error page is a step error, not a success.
                    if self.current_page:
                        timeout = step.get('timeout', 30000)
                        try:
                            response = await self.current_page.reload(wait_until='domcontentloaded', timeout=timeout)
                        except Exception as e:
                            self._step_error(idx, f'Refresh failed: {e}')
                        else:
                            status = response.status if response is not None else None
                            landed_url = self.current_page.url or ''
                            if status is not None and status >= 400:
                                self._step_error(idx, f'Refresh failed: page returned HTTP {status}')
                            elif landed_url.startswith('chrome-error://'):
                                self._step_error(idx, 'Refresh failed: browser error page')
                            else:
                                self.log_manager.log(f'✓ Step {idx + 1}: Page refreshed')

                                # Handle consent popups after refresh if consent manager is available
                                if self.consent_manager:
                                    try:
                                        self.consent_manager.reset_handled_popups()
                                        await self.consent_manager.handle_consents(self.current_page)
                                    except Exception as e:
                                        self.log_manager.log(f'Consent handler error: {e}', 'WARNING')
                    else:
                        self._step_error(idx, 'No page available')
                
                elif step_type == 'closeTab':
                    # Close Tab (same as closePage)
                    if self.current_page:
                        # L2: drop the reference BEFORE closing (see closePage).
                        page = self.current_page
                        self.current_page = None
                        try:
                            await page.close()
                        except Exception as e:
                            self._step_error(idx, f'Failed to close tab: {e}')
                        else:
                            self.log_manager.log(f'✓ Step {idx + 1}: Tab closed')
                    else:
                        self._step_error(idx, 'No tab to close')
                
                elif step_type == 'quitBrowser':
                    # Quit Browser - close all pages in context
                    if self.context:
                        try:
                            # L2: drop the page reference before closing,
                            # so a close() failure cannot leave later steps
                            # acting on a closed page.
                            self.current_page = None
                            await self.context.close()
                            self.log_manager.log(f'✓ Step {idx + 1}: Browser quit')
                            return 'quit'  # End the whole run, even from inside a loop/if
                        except Exception as e:
                            self._step_error(idx, f'Failed to quit browser: {e}')
                    else:
                        self._step_error(idx, 'No browser context')
                
                elif step_type == 'if':
                    # Conditional: run then_steps when the condition holds,
                    # else_steps otherwise. A 'break'/'quit' inside a
                    # branch propagates to the enclosing loop / run.
                    condition_result = await self._evaluate_condition(step)
                    branch_key = 'then_steps' if condition_result else 'else_steps'
                    branch = self._nested_steps(step, branch_key)
                    self.log_manager.log(
                        f'▶ Step {idx + 1}: If condition '
                        f"{'true' if condition_result else 'false'} — running "
                        f'{branch_key} ({len(branch)} step(s))'
                    )
                    signal = await self._execute_steps(
                        branch, 0, len(branch), _depth=_depth + 1,
                        _deadline=_deadline
                    )
                    if signal in ('break', 'quit', 'stop', 'timeout'):
                        return signal

                elif step_type == 'forLoopElements':
                    # Run nested steps once per element matching the
                    # selector (cap MAX_LOOP_ELEMENTS). The current
                    # element is exposed as self.loop_element so a
                    # selector-less click/input inside can act on it.
                    selector = self._step_field(step, 'selector', '')
                    nested = self._nested_steps(step, 'steps')
                    if not isinstance(selector, str) or not selector.strip():
                        self._step_error(idx, "'forLoopElements' requires a non-empty 'selector'")
                    elif self.current_page is None:
                        self._step_error(idx, 'No page available')
                    else:
                        requested = self._coerce_count(
                            self._step_field(step, 'max_items', self.MAX_LOOP_ELEMENTS),
                            self.MAX_LOOP_ELEMENTS,
                        )
                        limit = max(0, min(self.MAX_LOOP_ELEMENTS, requested))
                        if requested > self.MAX_LOOP_ELEMENTS:
                            self.log_manager.log(
                                f'⚠ Step {idx + 1}: max_items {requested} '
                                f'capped at {self.MAX_LOOP_ELEMENTS}',
                                'WARNING',
                            )
                        # M2: wait FIRST, then query — querying before the
                        # wait snapshots an empty DOM on slow pages and the
                        # loop silently runs 0 iterations.
                        try:
                            await self.current_page.wait_for_selector(selector, timeout=3000)
                        except Exception:
                            self.log_manager.log(
                                f'⚠ Step {idx + 1}: No elements appeared for {selector!r} within 3 s',
                                'WARNING',
                            )
                        elements = await self.current_page.query_selector_all(selector)
                        take = min(len(elements), limit)
                        self.log_manager.log(
                            f'▶ Step {idx + 1}: For-each loop over '
                            f'{len(elements)} element(s) for {selector!r} '
                            f'(running {take})'
                        )
                        prev_element, prev_index = self.loop_element, self.loop_index
                        try:
                            for element_idx in range(take):
                                self.loop_element = elements[element_idx]
                                self.loop_index = element_idx
                                signal = await self._execute_steps(
                                    nested, 0, len(nested), _depth=_depth + 1,
                                    _deadline=_deadline
                                )
                                if signal == 'break':
                                    self.log_manager.log(
                                        f'✓ Step {idx + 1}: Loop exited by '
                                        f'break after {element_idx + 1} '
                                        'element(s)'
                                    )
                                    break
                                if signal == 'quit':
                                    return 'quit'
                                if signal == 'stop':
                                    return 'stop'
                                if signal == 'timeout':
                                    return 'timeout'
                        finally:
                            self.loop_element, self.loop_index = prev_element, prev_index

                elif step_type == 'forLoopTimes':
                    # Repeat nested steps N times (clamped to
                    # MAX_LOOP_TIMES). 'count' is accepted as an alias
                    # for 'iterations'.
                    requested = self._coerce_count(
                        self._step_field(
                            step, 'iterations',
                            self._step_field(step, 'count', 5),
                        ),
                        5,
                    )
                    count = max(0, min(self.MAX_LOOP_TIMES, requested))
                    if requested > self.MAX_LOOP_TIMES:
                        self.log_manager.log(
                            f'⚠ Step {idx + 1}: iterations {requested} '
                            f'capped at {self.MAX_LOOP_TIMES}',
                            'WARNING',
                        )
                    nested = self._nested_steps(step, 'steps')
                    self.log_manager.log(
                        f'▶ Step {idx + 1}: For loop ×{count}'
                    )
                    for iteration in range(count):
                        signal = await self._execute_steps(
                            nested, 0, len(nested), _depth=_depth + 1,
                            _deadline=_deadline
                        )
                        if signal == 'break':
                            self.log_manager.log(
                                f'✓ Step {idx + 1}: Loop exited by break '
                                f'after {iteration + 1} iteration(s)'
                            )
                            break
                        if signal == 'quit':
                            return 'quit'
                        if signal == 'stop':
                            return 'stop'
                        if signal == 'timeout':
                            return 'timeout'
                    else:
                        self.log_manager.log(
                            f'✓ Step {idx + 1}: Loop finished '
                            f'({count} iteration(s))'
                        )

                elif step_type == 'while':
                    # Repeat nested steps while the condition holds,
                    # bounded by max_iterations (clamped to
                    # MAX_WHILE_ITERATIONS) and a per-loop wall-clock
                    # timeout so it cannot hang forever.
                    nested = self._nested_steps(step, 'steps')
                    requested = self._coerce_count(
                        self._step_field(step, 'max_iterations', 10), 10
                    )
                    limit = max(0, min(self.MAX_WHILE_ITERATIONS, requested))
                    if requested > self.MAX_WHILE_ITERATIONS:
                        self.log_manager.log(
                            f'⚠ Step {idx + 1}: max_iterations {requested} '
                            f'capped at {self.MAX_WHILE_ITERATIONS}',
                            'WARNING',
                        )
                    timeout_ms = self._coerce_count(
                        self._step_field(
                            step, 'timeout', self.DEFAULT_WHILE_TIMEOUT_MS
                        ),
                        self.DEFAULT_WHILE_TIMEOUT_MS,
                    )
                    timeout_ms = max(1000, min(self.MAX_WHILE_TIMEOUT_MS, timeout_ms))
                    deadline = time.monotonic() + timeout_ms / 1000.0
                    self.log_manager.log(
                        f'▶ Step {idx + 1}: While loop (max {limit} '
                        f'iteration(s), {timeout_ms} ms timeout)'
                    )
                    iteration = 0
                    stop_reason = 'max_iterations'
                    while iteration < limit:
                        # R3: Stop must interrupt a long while loop too.
                        if self._check_stop():
                            self.was_stopped = True
                            self.log_manager.log(f'■ Step {idx + 1}: While loop stopped by user', 'INFO')
                            return 'stop'
                        if time.monotonic() >= deadline:
                            stop_reason = 'timeout'
                            break
                        if not await self._evaluate_condition(step):
                            stop_reason = 'condition_false'
                            break
                        signal = await self._execute_steps(
                            nested, 0, len(nested), _depth=_depth + 1,
                            _deadline=deadline
                        )
                        iteration += 1
                        if signal == 'break':
                            stop_reason = 'break'
                            break
                        if signal == 'quit':
                            return 'quit'
                        if signal == 'stop':
                            return 'stop'
                        if signal == 'timeout':
                            stop_reason = 'timeout'
                            break
                    if stop_reason == 'timeout':
                        self.log_manager.log(
                            f'⚠ Step {idx + 1}: While loop stopped by '
                            f'timeout after {iteration} iteration(s)',
                            'WARNING',
                        )
                    elif stop_reason == 'max_iterations':
                        self.log_manager.log(
                            f'⚠ Step {idx + 1}: While loop stopped at max '
                            f'iterations ({limit}) — condition may still '
                            'be true',
                            'WARNING',
                        )
                    elif stop_reason == 'break':
                        self.log_manager.log(
                            f'✓ Step {idx + 1}: While loop exited by break '
                            f'after {iteration} iteration(s)'
                        )
                    else:
                        self.log_manager.log(
                            f'✓ Step {idx + 1}: While loop ended — '
                            f'condition false after {iteration} '
                            'iteration(s)'
                        )
                
                elif step_type == 'break':
                    # Exit the innermost loop only: return the signal and
                    # let the enclosing loop consume it. With no enclosing
                    # loop, execute_script ends the rest of the script.
                    self.log_manager.log(f'✓ Step {idx + 1}: Loop exit triggered')
                    return 'break'
                
                else:
                    self._step_error(idx, f'Unknown step type: {step_type}')
                
            except Exception as e:
                self.failed_step_count += 1
                # F5: same as _step_error above — an exception escaping
                # a branch (scroll, forLoopElements query, ...) was
                # swallowed here, leaving last_error None so the slot
                # could not recognise a user-closed browser. The slot
                # filters with _is_closed_target_error, so recording
                # every swallowed exception here is safe.
                self.last_error = e
                self.log_manager.log(f'✗ Step {idx + 1} error: {e}', 'ERROR')
                # Continue to next step even on error
            
            idx += 1


# ============================================================================
# PROXY MANAGER
# ============================================================================

class ProxyManager:
    """Manages proxy configurations with thread-safe queue."""
    
    def __init__(self):
        self.proxy_enabled = False
        self.proxy_list = []
        self.current_proxy_index = 0
        self.failed_proxies = set()
        self.proxy_queue = []  # Queue for thread-safe proxy distribution
        self.proxy_queue_index = 0  # Track position in queue
        # Guards proxy_queue / proxy_queue_index: get_proxy_config is called
        # from concurrent workers and the increment is not atomic (H11).
        self._queue_lock = threading.Lock()
        # Stats from the last parse_proxy_list() call. Only malformed
        # lines are counted as invalid. Duplicates are NOT skipped:
        # every well-formed line is a separate entry in the pool
        # (rotating proxies need every pasted line, even an exact
        # repeat, so the pool is not shrunk). last_parse_duplicates
        # is kept for compatibility and is always 0.
        self.last_parse_malformed = 0
        self.last_parse_duplicates = 0
        # Per-line parse errors from the last parse_proxy_list() call:
        # [{'line': <1-based line number>, 'error': <reason>}, ...].
        # The GUI shows these so the user sees WHICH line failed and
        # why, instead of a bare "N lines invalid". Raw lines are never
        # stored here — a line may contain a password.
        self.last_parse_errors: List[Dict[str, Any]] = []
        # Proxy distribution mode + loop count (Rotating/Sticky
        # selector in the proxy section; persisted in
        # bot_settings.json, applied at Start):
        # - 'rotating': walk the list line by line, then loop back
        #   and repeat it for proxy_loop_count passes. Even a single
        #   proxy is fetched again and again (the proxy rotates the
        #   IP on its side each time).
        # - 'sticky': walk the list line by line once, no loop back —
        #   each fetch takes the next line (a new proxy each time).
        # The loop-count input sits next to the mode selector in both
        # modes; it extends the run in Rotating mode.
        self.proxy_mode = 'rotating'
        self.proxy_loop_count = 1
        # Passes completed in the current queue cycle (Rotating only).
        self._loop_passes_done = 0
        # Pass of the proxy most recently handed out (Rotating only).
        # current_loop_pass() reports this, so a log line written
        # after a fetch names the pass that proxy belongs to — the
        # pass counter increments when the last line of a pass is
        # handed out, so reading _loop_passes_done + 1 after the
        # fetch would mislabel that proxy as the next pass.
        self._last_handed_pass = 1
        # Orbita W3 — per-profile proxy assignment + health:
        # - _failed_profile_proxy_identities: identities (see
        #   proxy_identity) of ASSIGNED proxies that failed, so a
        #   failed assignment is never handed out again this run.
        #   Pool proxies are NOT tracked here — duplicates are
        #   independent queue entries and failing one must never
        #   fail its identical twin (PR #170/#189).
        # - _assigned_handed: fetches served per assigned identity,
        #   enforcing the fetch budget (Sticky 1, Rotating
        #   proxy_loop_count) for a single assigned proxy exactly
        #   like a single-entry pool.
        # - proxy_health: identity -> {'status', 'checked_at',
        #   'reason'}; the last known health of a proxy, keyed by
        #   the same identity (credentials included — in-memory
        #   only, same as proxy_list; never logged).
        # - last_profile_proxy_error: reason the last profile
        #   assignment was rejected (invalid config/credentials) —
        #   surfaced to the log, never swallowed silently.
        self._failed_profile_proxy_identities = set()
        self._assigned_handed: Dict[Tuple, int] = {}
        self.proxy_health: Dict[Tuple, Dict[str, Any]] = {}
        self.last_profile_proxy_error: Optional[str] = None
    
    def set_proxy_mode(self, mode: str) -> None:
        """Set the proxy distribution mode ('rotating' or 'sticky').

        Unknown values fall back to 'rotating' so a bad stored value
        can never break proxy distribution.
        """
        self.proxy_mode = mode if mode in ('rotating', 'sticky') else 'rotating'

    def set_proxy_loop_count(self, count) -> None:
        """Set how many passes over the proxy list Rotating mode runs.

        Clamped to 1..1000. 1 = one pass (the old behaviour: each
        proxy handed out once, then the run stops on exhaustion).
        """
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = 1
        self.proxy_loop_count = max(1, min(1000, count))

    # Proxy line formats the user can force with the format selector
    # (proxy tab). 'auto' is the default: every form below is accepted
    # and an explicit scheme on the line always wins over the selector.
    PROXY_FORMATS = ('auto', 'host:port', 'host:port:user:pass',
                     'http', 'https', 'socks5', 'socks4')

    # Orbita W3 — the ONLY proxy health states (COORDINATION.md).
    # Every status display in the app uses exactly these strings.
    PROXY_HEALTH_STATUSES = (
        'Connected', 'Authentication Failed', 'Invalid Proxy',
        'Connection Timeout', 'Unreachable', 'Unknown',
    )

    @staticmethod
    def _validate_proxy_host(host: str) -> None:
        """Validate a proxy host: IPv4, bracketed IPv6, or DNS hostname.

        Raises ValueError on anything that cannot be a host. A host
        that only looks like an IPv4 address (digits and dots) must be
        a valid one — '999.1.1.1' is a typo, not a hostname — while any
        other shape is checked as a DNS name (RFC 1034 labels:
        1-63 chars each, letters/digits/hyphens, never starting or
        ending with a hyphen, 253 chars total).
        """
        if not host:
            raise ValueError("missing proxy host")
        if host.startswith('['):
            if not host.endswith(']'):
                raise ValueError("unclosed IPv6 bracket")
            try:
                ipaddress.IPv6Address(host[1:-1])
            except ValueError:
                raise ValueError("invalid IPv6 address") from None
            return
        if any(ch.isspace() for ch in host):
            raise ValueError("invalid proxy host (whitespace)")
        if all(ch.isdigit() or ch == '.' for ch in host):
            # Digits and dots only: must be a real IPv4 address.
            try:
                ipaddress.IPv4Address(host)
            except ValueError:
                raise ValueError("invalid IPv4 address") from None
            return
        name = host[:-1] if host.endswith('.') else host
        if len(name) > 253:
            raise ValueError("invalid proxy host (too long)")
        for label in name.split('.'):
            if not 1 <= len(label) <= 63:
                raise ValueError("invalid proxy host (bad label length)")
            if label.startswith('-') or label.endswith('-'):
                raise ValueError("invalid proxy host (label starts/ends with '-')")
            if not all(ch.isalnum() or ch == '-' for ch in label):
                raise ValueError("invalid proxy host (bad character)")

    @staticmethod
    def _parse_proxy_line(line: str, forced_format: str = 'auto') -> Dict[str, str]:
        """Parse ONE proxy line into a Playwright proxy config.

        Supported forms (scheme optional; type auto-detected at Start):
        - host:port
        - user:pass@host:port
        - host:port:user:pass
        - [ipv6]:port, [ipv6]:port:user:pass, user:pass@[ipv6]:port
        - protocol://... for any of the above (http/https/socks5/socks4 only)

        Credentials may be URL-encoded: user%40name:p%40ss%3Aword
        decodes to user@name / p@ss:word, so a password containing
        '@' or ':' survives parsing (encode it as %40 / %3A). Only
        the credentials are decoded — never the host.

        forced_format (from the proxy tab's format selector) only
        disambiguates SCHEME-LESS lines: an explicit scheme on the
        line always wins over the selector. 'auto' (default) keeps
        the old behaviour exactly — every form above is accepted.
        A scheme-less line that contradicts the selected format is
        rejected ('host:port' + auth, 'host:port:user:pass' without
        auth, ...); a scheme-less line under 'http'/'https'/
        'socks5'/'socks4' gets that scheme applied.

        A line without a scheme gets NO default scheme: the returned
        config carries 'detected_scheme': 'unknown' and a scheme-less
        server ('host:port'), and _validate_proxies resolves the real
        scheme (HTTP, HTTPS, SOCKS5, SOCKS4) before any browser opens.
        Never silently substitute http:// — that mis-typed SOCKS5
        proxies as HTTP and they failed.

        Raises ValueError for anything malformed (bad/missing port, auth
        without ':', unknown scheme, unclosed IPv6 bracket, extra fields,
        invalid host, format mismatch). Malformed lines are rejected,
        never silently repaired.
        """
        forced_format = forced_format if forced_format in ProxyManager.PROXY_FORMATS else 'auto'
        scheme = None
        had_explicit_scheme = False
        if '://' in line:
            scheme, line = line.split('://', 1)
            scheme = scheme.lower()
            if scheme not in ('http', 'https', 'socks5', 'socks4'):
                raise ValueError("unsupported proxy scheme")
            had_explicit_scheme = True

        username = password = None
        had_at_form = '@' in line
        if '@' in line:
            auth_part, line = line.rsplit('@', 1)
            if ':' not in auth_part:
                raise ValueError("proxy auth without ':'")
            username, password = auth_part.split(':', 1)
            if not username or not password:
                raise ValueError("empty proxy username/password")

        host = port = None
        if line.startswith('['):
            # IPv6: [ipv6]:port or [ipv6]:port:user:pass
            bracket_end = line.find(']')
            if bracket_end == -1:
                raise ValueError("unclosed IPv6 bracket")
            host = line[:bracket_end + 1]
            rest = line[bracket_end + 1:]
            if not rest.startswith(':'):
                raise ValueError("missing port after IPv6 host")
            # L7: split with maxsplit=2 so a password may itself
            # contain ':' — [port] or [port, user, pass]; 2 parts
            # (port+user, no password) is malformed.
            parts = rest[1:].split(':', 2)
            if len(parts) == 1:
                port = parts[0]
            elif len(parts) == 3:
                port, username, password = parts
            else:
                raise ValueError("malformed IPv6 proxy")
        else:
            # L7: split into at most 3 parts so a password may
            # itself contain ':' — [host, port] or [host, port, user:pass].
            parts = line.split(':', 2)
            if len(parts) == 2:
                host, port = parts
            elif len(parts) == 3:
                host, port, rest = parts
                if ':' not in rest:
                    raise ValueError("malformed proxy (expected host:port)")
                username, password = rest.split(':', 1)
            else:
                raise ValueError("malformed proxy (expected host:port)")

        if not host:
            raise ValueError("missing proxy host")
        ProxyManager._validate_proxy_host(host)
        try:
            port_num = int(port)
        except (TypeError, ValueError):
            raise ValueError("non-numeric proxy port") from None
        if not 1 <= port_num <= 65535:
            raise ValueError("proxy port out of range (1-65535)")
        if username is not None and (not username or not password):
            raise ValueError("incomplete proxy auth")
        if username is not None:
            # URL-decode credentials only (unquote, NOT unquote_plus:
            # a literal '+' in a password must stay '+'). A stray '%'
            # that is not a valid escape is left as-is by unquote.
            username = unquote(username)
            password = unquote(password)
            if not username or not password:
                raise ValueError("incomplete proxy auth")

        # Format selector: only scheme-less lines are disambiguated.
        # An explicit scheme on the line already won above.
        if not had_explicit_scheme and forced_format != 'auto':
            if forced_format in ('http', 'https', 'socks5', 'socks4'):
                scheme = forced_format
            elif forced_format == 'host:port' and username is not None:
                raise ValueError("line has proxy auth but the selected format is 'host:port' (no auth)")
            elif forced_format == 'host:port:user:pass':
                if username is None:
                    raise ValueError("line has no proxy auth but the selected format is 'host:port:user:pass'")
                if had_at_form:
                    raise ValueError("line uses user:pass@host:port but the selected format is 'host:port:user:pass'")

        if scheme is None:
            # No scheme on the line: type unknown until validation
            # resolves it (HTTP, HTTPS, SOCKS5, SOCKS4). The server stays
            # scheme-less on purpose — never guess http:// here.
            config: Dict[str, str] = {'server': f"{host}:{port_num}", 'detected_scheme': 'unknown'}
        else:
            config = {'server': f"{scheme}://{host}:{port_num}"}
        if username is not None:
            config['username'] = username
            config['password'] = password
        return config

    def parse_proxy_list(self, proxy_text: str, forced_format: str = 'auto') -> List[Dict[str, str]]:
        """Parse proxy list from text input.

        Supported formats (see _parse_proxy_line for the single parser):
        - ip:port or host:port
        - user:pass@ip:port or user:pass@host:port
        - ip:port:username:password or host:port:username:password
        - protocol://ip:port or protocol://host:port (http, https, socks5, socks4)
        - protocol://user:pass@ip:port or protocol://user:pass@host:port
        - IPv6: [ipv6]:port or protocol://[ipv6]:port
        - URL-encoded credentials: user%40name:p%40ss%3Aword@host:port

        Malformed lines are skipped with a warning, never silently
        repaired (a line that cannot be parsed exactly is rejected).
        Each rejected line is recorded in self.last_parse_errors as
        {'line': <1-based number>, 'error': <reason>} so the GUI can
        show WHICH line failed and why. The raw line is never stored
        or logged — it may contain a password.

        forced_format ('auto' by default) comes from the proxy tab's
        format selector and only disambiguates scheme-less lines; an
        explicit scheme on a line always wins. See _parse_proxy_line.

        Lines without a scheme have their type auto-detected at Start
        (HTTP, HTTPS, SOCKS5, SOCKS4); the counter counts them as loaded —
        detection happens at Start, never in the counter.

        Returns:
            List of parsed proxy configurations
        """
        forced_format = forced_format if forced_format in self.PROXY_FORMATS else 'auto'
        proxies = []
        malformed = 0
        errors: List[Dict[str, Any]] = []
        lines = proxy_text.strip().split('\n')

        for line_num, line in enumerate(lines, 1):
            line = line.strip()
            if not line or line.startswith('#'):
                continue

            try:
                proxy_config = self._parse_proxy_line(line, forced_format)
            except ValueError as e:
                # Reject malformed lines with a warning; never silently
                # repair them or drop credentials.
                # H1: never log the raw line — it may contain a
                # password (update_proxy_count re-parses on every
                # keystroke, so half-typed passwords hit logs/).
                logging.warning(
                    "Skipping malformed proxy on line %d: %s",
                    line_num, e,
                )
                malformed += 1
                errors.append({'line': line_num, 'error': str(e)})
                continue

            # No dedup: every well-formed line is a separate entry in
            # the pool, even an exact repeat. Rotating proxies need
            # every pasted line — each use of the same endpoint can
            # rotate to a different exit IP, so deduping would shrink
            # the pool.
            proxies.append(proxy_config)

        # Remember the split for the counter: only malformed lines are
        # invalid. last_parse_duplicates stays 0 (kept for
        # compatibility) — duplicates are entries now, not skips.
        self.last_parse_malformed = malformed
        self.last_parse_duplicates = 0
        self.last_parse_errors = errors
        # Quick fix: one summary line per CHANGE, not one line per
        # entry. The counter re-parses on every keystroke, so logging
        # each entry spammed the terminal (~10 lines in 7 ms for one
        # paste). Log only when the result changes — pasting N lines
        # logs once, typing does not spam at all.
        _summary = (len(proxies), malformed)
        if _summary != getattr(self, '_last_logged_proxy_summary', None):
            self._last_logged_proxy_summary = _summary
            if malformed:
                logging.info("Proxies loaded: %d entries (%d malformed skipped)",
                             len(proxies), malformed)
            else:
                logging.info("Proxies loaded: %d entries", len(proxies))
        return proxies

    def initialize_queue(self):
        """Initialize proxy queue from proxy list (call after parsing proxies).

        Also resets the loop-pass counter, so a fresh run starts its
        Rotating loops from pass 0.
        """
        with self._queue_lock:
            self.proxy_queue = [p for p in self.proxy_list]
            self.proxy_queue_index = 0
            self._loop_passes_done = 0
            self._last_handed_pass = 1
            # F1: a fresh queue is a fresh failure state. The set was
            # never cleared, so (a) a proxy failed in run 1 stayed
            # failed in run 2 until the app restarted, and (b) after
            # _validate_proxies rebuilds proxy_list with only the
            # working proxies, stale indices pointed at WORKING
            # proxies and the run skipped them (or stopped at once
            # with 'No more proxies').
            self.failed_proxies.clear()
            # Orbita W3: a fresh run is a fresh assignment state too
            # — a failed assignment or a spent fetch budget from the
            # previous run must not carry over.
            self._failed_profile_proxy_identities.clear()
            self._assigned_handed.clear()
            self.last_profile_proxy_error = None

    def get_proxy_config(self, profile: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, str]]:
        """Get a proxy according to the configured mode (thread-safe).

        profile: an Orbita profile dict (W2 shape) whose 'proxy' is
        a parsed entry dict, or None for the shared pool. See the
        assignment block at the top of the body.

        Modes (ProxyManager.proxy_mode, set at Start from the proxy
        section; the loop count is proxy_loop_count, default 1):
        - 'rotating' (default): walk the list line by line, then loop
          back and repeat it for proxy_loop_count passes. Even a
          single proxy is fetched again and again (the proxy rotates
          the IP on its side each time). Returns None once the loops
          are done or every proxy is failed.
        - 'sticky': walk the list line by line once, no loop back —
          each fetch takes the next line (a new proxy each time).
          Returns None when the list is exhausted.
        Failed proxies are skipped in both modes. The queue index is
        used directly for the failed check (not proxy_list.index),
        so duplicate entries — the same proxy pasted twice — are
        independent queue entries and are each handed out in turn.
        Returns None when proxies are disabled or no usable proxy
        exists.
        """
        with self._queue_lock:
            if not self.proxy_enabled:
                return None

            # Orbita W3 — per-profile assignment: a profile whose
            # 'proxy' is a parsed entry dict (the agreed W2 shape)
            # runs on THAT proxy, never on the pool. The assignment
            # is pinned: rotation only moves within the pool, never
            # away from an assigned proxy. A single assigned proxy
            # behaves like a single-entry pool — Sticky serves it
            # once, Rotating serves it proxy_loop_count times (the
            # provider rotates the exit IP per use). An invalid
            # assignment is NEVER silently replaced by a pool proxy:
            # the error is recorded in last_profile_proxy_error and
            # None is returned, so the caller logs it and the slot
            # stops instead of running on a proxy the user did not
            # assign. profile=None (or proxy None) = no assignment,
            # the pool path below runs exactly as before.
            if profile is not None:
                assigned, error = self.resolve_profile_proxy(profile)
                if error is not None:
                    self.last_profile_proxy_error = error
                    logging.error(
                        "Profile proxy assignment rejected: %s", error)
                    return None
                if assigned is not None:
                    identity = self.proxy_identity(assigned)
                    if identity in self._failed_profile_proxy_identities:
                        return None
                    handed = self._assigned_handed.get(identity, 0)
                    budget = (1 if self.proxy_mode == 'sticky'
                              else self.proxy_loop_count)
                    if handed >= budget:
                        return None
                    self._assigned_handed[identity] = handed + 1
                    self._last_handed_pass = 1
                    return dict(assigned)

            # Auto-initialize when proxies were loaded into proxy_list but
            # initialize_queue() was never called: without this, proxies
            # exist yet None is returned.
            if not self.proxy_queue and self.proxy_list:
                self.proxy_queue = list(self.proxy_list)
                self.proxy_queue_index = 0
                self._loop_passes_done = 0
                self._last_handed_pass = 1
                # F1: same fresh-queue rule as initialize_queue().
                self.failed_proxies.clear()

            if not self.proxy_queue:
                return None
            total = len(self.proxy_queue)

            if self.proxy_mode == 'sticky':
                # One pass, line by line, no wrap: each fetch takes
                # the next line (a new proxy each time).
                while self.proxy_queue_index < total:
                    queue_idx = self.proxy_queue_index
                    proxy = self.proxy_queue[queue_idx]
                    self.proxy_queue_index += 1
                    if queue_idx not in self.failed_proxies:
                        self._last_handed_pass = 1
                        return proxy
                return None

            # Rotating: line by line, wrapping to the start at the end
            # of each pass, for proxy_loop_count passes. A pass is
            # complete when the scan has covered the whole list, even
            # if the tail lines were failed — so a failed tail cannot
            # make the loop spin forever.
            while self._loop_passes_done < self.proxy_loop_count:
                # Scan forward from the current index to the end of
                # the list, handing out the first usable proxy.
                while self.proxy_queue_index < total:
                    queue_idx = self.proxy_queue_index
                    proxy = self.proxy_queue[queue_idx]
                    self.proxy_queue_index += 1
                    if queue_idx not in self.failed_proxies:
                        # The pass this proxy belongs to, stamped
                        # BEFORE the wrap below increments the
                        # counter — handing out the last line of a
                        # pass completes it, but the proxy itself is
                        # still part of the pass just served.
                        self._last_handed_pass = self._loop_passes_done + 1
                        # Handing out the last line completes a pass.
                        if self.proxy_queue_index >= total:
                            self.proxy_queue_index = 0
                            self._loop_passes_done += 1
                        return proxy
                # Reached the end without a usable proxy: the pass is
                # over (the rest were failed). Count it, then either
                # start the next pass or stop.
                self._loop_passes_done += 1
                if self._loop_passes_done >= self.proxy_loop_count:
                    return None
                self.proxy_queue_index = 0
            return None

    def get_remaining_proxies(self, profile: Optional[Dict[str, Any]] = None) -> int:
        """Get number of proxies still usable by the run.

        profile: an Orbita profile dict (W2 shape); with an
        assigned proxy this is the assignment's remaining fetch
        budget (Sticky 1, Rotating proxy_loop_count), 0 once the
        assignment failed or its budget is spent — never the pool
        size, so a slot with an assignment stops on ITS proxy, not
        on the pool's exhaustion.

        Pool path (no profile): Sticky counts the usable proxies
        from the current index onward (one pass, no wrap) — the run
        stops when this hits 0. Rotating counts the usable proxies
        in the whole list while a loop pass remains — 0 once the
        loops are done or every proxy is failed. Uses the queue index
        directly for the failed check, so duplicate entries are
        counted independently.
        """
        if not self.proxy_enabled:
            return 0
        # Orbita W3 — assignment path (mirrors get_proxy_config):
        # an invalid assignment has no remaining uses and is never
        # silently topped up from the pool.
        if profile is not None:
            assigned, error = self.resolve_profile_proxy(profile)
            if error is not None or assigned is None:
                return 0
            identity = self.proxy_identity(assigned)
            if identity in self._failed_profile_proxy_identities:
                return 0
            budget = (1 if self.proxy_mode == 'sticky'
                      else self.proxy_loop_count)
            return max(0, budget - self._assigned_handed.get(identity, 0))
        with self._queue_lock:
            if not self.proxy_queue and self.proxy_list:
                return len(self.proxy_list)
            if not self.proxy_queue:
                return 0
            if self.proxy_mode == 'sticky':
                remaining = 0
                for queue_idx in range(self.proxy_queue_index, len(self.proxy_queue)):
                    if queue_idx not in self.failed_proxies:
                        remaining += 1
                return remaining
            # Rotating: remaining proxy USES, not just usable entries.
            # The list repeats for proxy_loop_count passes, so the run
            # has (usable entries left in this pass) + (usable entries
            # x full passes still to come) fetches left. The old code
            # returned the usable count, which never moved during a
            # pass — the slot log showed "Remaining proxies: 9" from
            # the first fetch to the last, so the user could not see
            # the loop progressing (and concluded loop 2 "ran once").
            # This counts down to 0 exactly when the loops are done.
            if self._loop_passes_done >= self.proxy_loop_count:
                return 0
            usable_total = 0
            for queue_idx in range(len(self.proxy_queue)):
                if queue_idx not in self.failed_proxies:
                    usable_total += 1
            if usable_total == 0:
                return 0
            current_remaining = 0
            for queue_idx in range(self.proxy_queue_index, len(self.proxy_queue)):
                if queue_idx not in self.failed_proxies:
                    current_remaining += 1
            full_passes_left = self.proxy_loop_count - self._loop_passes_done - 1
            return current_remaining + usable_total * max(0, full_passes_left)

    def current_loop_pass(self) -> Tuple[int, int]:
        """(pass of the proxy most recently handed out, 1-based, total passes) for the log lines.

        Rotating: the pass the last fetched proxy belongs to
        (_last_handed_pass, stamped by get_proxy_config before any
        wrap increment). Sticky: always (1, 1) — one pass, no
        loop-back. Lets the slot logs show "pass 1 of 2" / "pass 2
        of 2" so the user can SEE the loop happening instead of
        wondering whether it ran.
        """
        if not self.proxy_enabled or self.proxy_mode != 'rotating':
            return (1, 1)
        return (self._last_handed_pass, self.proxy_loop_count)

    def mark_proxy_failed(self, proxy_config: Dict[str, str]):
        """Mark a proxy as failed (for logging purposes, doesn't affect queue)."""
        try:
            # F2: match by identity first. Duplicates are separate
            # queue entries (PR #170), and list.index() returns the
            # FIRST equal entry — marking the 2nd duplicate used to
            # fail the 1st one's queue index instead (and the dead
            # duplicate stayed usable). All call sites pass the
            # exact dict object from the queue, so identity works;
            # equality is only a fallback for a copied dict.
            idx = next(
                (i for i, p in enumerate(self.proxy_list)
                 if p is proxy_config),
                None,
            )
            if idx is None:
                idx = self.proxy_list.index(proxy_config)
            self.failed_proxies.add(idx)
        except ValueError:
            # Not a pool entry — an ASSIGNED proxy (W2 profile["proxy"])
            # lives outside proxy_list, so index() raises; the identity
            # is recorded below instead.
            pass
        # Orbita W3: record the identity as failed too, so an
        # ASSIGNMENT of this proxy stops as well (a profile assigned
        # a pool proxy that died in pre-flight must not keep running
        # on it). The pool path never consults this set — it uses the
        # index-based failed_proxies above — so duplicate pool entries
        # stay independent: failing one twin never fails the other.
        try:
            self._failed_profile_proxy_identities.add(
                self.proxy_identity(proxy_config))
        except Exception:
            pass
    
    def get_proxy_count(self) -> int:
        """Get total number of loaded proxies."""
        return len(self.proxy_list)

    @staticmethod
    def proxy_identity(proxy_config: Dict[str, str]) -> Tuple:
        """Normalized identity of one parsed proxy config.

        Two entries are the SAME proxy when they reach the same
        endpoint with the same credentials: hostname lowercased
        with any trailing dot stripped, port as an int, and the
        scheme as written (lowercased; 'unknown' for a scheme-less
        line — type detection happens at Start and must not merge
        a line typed as http:// with one typed bare).
        Authentication is part of the identity: the same endpoint
        with a different username/password is a DIFFERENT proxy
        (rotating providers hand out one endpoint with many
        session credentials), so it is never counted as a
        duplicate. Credentials are compared exactly (case
        matters) and never appear in any log or label — this
        tuple is for counting only.
        """
        server = proxy_config.get('server', '')
        if '://' in server:
            scheme, address = server.split('://', 1)
            scheme = scheme.lower()
        else:
            scheme = 'unknown'
            address = server
        host, _, port = address.rpartition(':')
        host = host.lower()
        if host.endswith('.'):
            host = host[:-1]
        try:
            port_num = int(port)
        except (TypeError, ValueError):
            port_num = port
        return (scheme, host, port_num,
                proxy_config.get('username'), proxy_config.get('password'))

    @staticmethod
    def count_unique_proxies(proxies: List[Dict[str, str]]) -> int:
        """Distinct proxy identities in a parsed list."""
        return len({ProxyManager.proxy_identity(p) for p in proxies})

    @staticmethod
    def count_duplicate_proxies(proxies: List[Dict[str, str]]) -> int:
        """Entries beyond the first occurrence of each identity (0 = no repeats)."""
        return len(proxies) - ProxyManager.count_unique_proxies(proxies)

    @staticmethod
    def deduplicate_proxies(proxies: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """First occurrence of each identity, in original order."""
        seen = set()
        kept = []
        for proxy_config in proxies:
            identity = ProxyManager.proxy_identity(proxy_config)
            if identity in seen:
                continue
            seen.add(identity)
            kept.append(proxy_config)
        return kept

    def analyze_proxy_text(self, proxy_text: str, forced_format: str = 'auto') -> Dict[str, Any]:
        """Parse proxy text and report counts WITHOUT logging.

        Same single-line parser as parse_proxy_list (so the GUI
        counter always agrees with what Start would load), but
        pure: it runs on every keystroke, so it must not log.
        forced_format comes from the proxy tab's format selector
        (same value Start passes to parse_proxy_list), so the
        counter and Start agree under the selected format too;
        'auto' (default) keeps the old behaviour exactly.
        Returns {'proxies', 'total', 'valid', 'unique',
        'duplicates', 'invalid': [(line_num, reason), ...]}.
        'total' counts every entered line (blank lines and '#'
        comments excluded); 'invalid' carries only the line
        number and the parser's reason — never the raw line,
        which may contain a password.
        """
        proxies: List[Dict[str, str]] = []
        invalid: List[Tuple[int, str]] = []
        total = 0
        for line_num, raw_line in enumerate(proxy_text.split('\n'), 1):
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            total += 1
            try:
                proxies.append(self._parse_proxy_line(line, forced_format))
            except ValueError as e:
                invalid.append((line_num, str(e)))
        unique = self.count_unique_proxies(proxies)
        return {
            'proxies': proxies,
            'total': total,
            'valid': len(proxies),
            'unique': unique,
            'duplicates': len(proxies) - unique,
            'invalid': invalid,
        }

    def deduplicate_proxy_text(self, proxy_text: str, forced_format: str = 'auto') -> str:
        """Drop repeated proxy lines from raw text, keep first occurrence.

        Blank lines and '#' comments are kept as-is; malformed
        lines are kept too (the user may still be typing them) —
        only a well-formed line whose normalized identity was
        already seen is removed. The returned text is what the
        input box gets when the user enables 'Remove duplicates'.
        forced_format is the proxy tab's format selector (same
        value Start passes to parse_proxy_list): a line's
        identity includes its scheme, and the selector can apply
        a scheme to a scheme-less line, so the dedupe must parse
        under the same format Start will use.
        """
        seen = set()
        kept_lines = []
        for raw_line in proxy_text.split('\n'):
            line = raw_line.strip()
            if not line or line.startswith('#'):
                kept_lines.append(raw_line)
                continue
            try:
                identity = self.proxy_identity(self._parse_proxy_line(line, forced_format))
            except ValueError:
                kept_lines.append(raw_line)
                continue
            if identity in seen:
                continue
            seen.add(identity)
            kept_lines.append(raw_line)
        return '\n'.join(kept_lines)

    # ==================================================================
    # ORBITA W3 — per-profile assignment, health, bulk import
    # ==================================================================

    @staticmethod
    def validate_proxy_config(proxy_config: Dict[str, str]) -> Tuple[bool, str]:
        """Validate ONE parsed proxy config (pure, no logging).

        Checks the shape parse_proxy_list returns: a server with a
        valid host + port 1-65535, an explicit scheme that is one of
        http/https/socks5/socks4 when present, and complete auth
        (username AND password together — never one without the
        other). A scheme-less entry ('detected_scheme': 'unknown')
        is VALID here: its type is resolved by _detect_proxy_scheme
        at Start, never guessed. Returns (True, '') or
        (False, reason). The reason names the fault only — it never
        contains credentials.
        """
        if not isinstance(proxy_config, dict):
            return False, 'assigned proxy is not a proxy entry dict'
        server = proxy_config.get('server', '')
        if not server or not isinstance(server, str):
            return False, 'assigned proxy has no server (host:port)'
        if '://' in server:
            scheme, address = server.split('://', 1)
            if scheme.lower() not in ('http', 'https', 'socks5', 'socks4'):
                return False, f"unsupported proxy scheme '{scheme}'"
        else:
            address = server
        host, _, port = address.rpartition(':')
        if not host or not port:
            return False, 'assigned proxy is missing host or port'
        try:
            ProxyManager._validate_proxy_host(host)
        except ValueError as e:
            return False, f'invalid proxy host: {e}'
        try:
            port_num = int(port)
        except (TypeError, ValueError):
            return False, 'assigned proxy port is not a number'
        if not 1 <= port_num <= 65535:
            return False, 'assigned proxy port out of range (1-65535)'
        has_user = 'username' in proxy_config
        has_pass = 'password' in proxy_config
        if has_user != has_pass:
            return False, 'incomplete proxy auth (username without password, or the reverse)'
        if has_user and (not proxy_config.get('username')
                         or not proxy_config.get('password')):
            return False, 'incomplete proxy auth (empty username/password)'
        return True, ''

    @staticmethod
    def resolve_profile_proxy(profile) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
        """Resolve a profile's assigned proxy (pure, no logging).

        profile is an Orbita profile dict (W2 shape): profile["proxy"]
        is a ProxyManager entry dict exactly as parse_proxy_list
        returns, or None. Returns (proxy_copy_or_None, error_or_None):
        - profile None / not a dict / proxy None -> (None, None):
          no assignment — the caller falls back to the pool.
        - proxy not a dict, or failing validate_proxy_config ->
          (None, reason): the assignment is rejected. The caller
          must surface the reason (log ERROR / show it) — never
          silently fall back to the pool, or a bad credential would
          run as a different proxy without anyone noticing.
        - valid -> (a COPY of the entry, None). The copy keeps the
          profile's stored dict out of the queue's hands (the queue
          mutates entries: scheme detection rewrites 'server').
        """
        if profile is None:
            return None, None
        if not isinstance(profile, dict):
            return None, 'profile is not a profile dict'
        assigned = profile.get('proxy')
        if assigned is None:
            return None, None
        valid, reason = ProxyManager.validate_proxy_config(assigned)
        if not valid:
            return None, reason
        return dict(assigned), None

    @staticmethod
    def classify_proxy_status(ok: bool, detail: str = '') -> str:
        """Map ONE probe outcome to a PROXY_HEALTH_STATUSES value.

        The probe is _probe_proxy (GET the existing neutral test
        endpoint — no new endpoints are invented here). Mapping, in
        the same order as AutomationWorker._proxy_failure_reason so
        the two can never disagree about a failure kind:
        - ok -> 'Connected'.
        - auth rejected (407 / unauthorized / proxy auth) ->
          'Authentication Failed'.
        - config-level fault (unsupported scheme, malformed,
          invalid) -> 'Invalid Proxy'.
        - timeout -> 'Connection Timeout'.
        - refused / reset / DNS / TLS / SOCKS / generic proxy
          failure -> 'Unreachable'.
        - anything else, including no detail at all and a probe the
          Playwright driver died inside of (the proxy was never
          tested) -> 'Unknown'. The raw detail is never stored or
          logged — it may contain a proxy URL with credentials.
        """
        if ok:
            return 'Connected'
        text = (detail or '').lower().replace('_', ' ')
        if not text:
            return 'Unknown'
        if 'connection closed while reading from the driver' in text:
            return 'Unknown'
        if ('407' in text or 'unauthorized' in text
                or 'proxy auth' in text
                or 'authentication required' in text):
            return 'Authentication Failed'
        if ('unsupported proxy scheme' in text or 'invalid proxy' in text
                or 'malformed proxy' in text or 'non-numeric proxy port' in text
                or 'proxy port out of range' in text or 'missing proxy host' in text):
            return 'Invalid Proxy'
        if 'etimedout' in text or 'timeout' in text or 'timed out' in text:
            return 'Connection Timeout'
        if ('econnrefused' in text or 'connection refused' in text
                or 'econnreset' in text or 'connection reset' in text
                or 'socket hang up' in text or 'econnaborted' in text
                or 'enotfound' in text or 'getaddrinfo' in text
                or 'name resolution' in text or 'name not resolved' in text
                or 'dns' in text or 'ssl' in text or 'tls' in text
                or 'certificate' in text or 'socks' in text
                or 'proxy' in text or 'err proxy' in text):
            return 'Unreachable'
        return 'Unknown'

    def record_proxy_health(self, proxy_config: Dict[str, str],
                            status: str, reason: str = '') -> None:
        """Store the last known health of one proxy.

        status must be one of PROXY_HEALTH_STATUSES (anything else
        is stored as 'Unknown' — the display only ever shows the
        six agreed states). reason is a classified, credential-free
        phrase (e.g. _proxy_failure_reason output), never raw probe
        detail. checked_at is a monotonic epoch float.
        """
        try:
            identity = self.proxy_identity(proxy_config)
        except Exception:
            return
        if status not in self.PROXY_HEALTH_STATUSES:
            status = 'Unknown'
        self.proxy_health[identity] = {
            'status': status,
            'checked_at': time.time(),
            'reason': reason or '',
        }

    def get_proxy_health(self, proxy_config: Dict[str, str]) -> Dict[str, Any]:
        """Last known health of one proxy, or 'Unknown' if never checked."""
        try:
            identity = self.proxy_identity(proxy_config)
        except Exception:
            return {'status': 'Unknown', 'checked_at': 0, 'reason': ''}
        return dict(self.proxy_health.get(
            identity, {'status': 'Unknown', 'checked_at': 0, 'reason': ''}))

    def import_proxy_text(self, existing_text: str, new_text: str,
                          forced_format: str = 'auto') -> Tuple[str, Dict[str, Any]]:
        """Bulk-import proxy lines into existing proxy text (pure).

        Appends new_text's lines to existing_text (blank lines and
        '#' comments in the import are skipped, exactly as the
        file-import button has always done) and returns
        (merged_text, stats) where stats is analyze_proxy_text on
        the MERGED text under forced_format — so the counts the
        caller shows are the counts Start will load. Duplicates are
        KEPT (never deduped: rotating proxies need every pasted
        line, PR #170/#189); malformed lines are KEPT in the text
        and reported in stats['invalid'] (line number + reason,
        never the raw line) so the user can fix them instead of
        losing a half-typed credential. No logging, no file I/O.
        """
        existing_text = existing_text or ''
        kept = []
        for raw_line in (new_text or '').splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            kept.append(stripped)
        if not kept:
            merged = existing_text
        elif existing_text.strip():
            merged = existing_text.rstrip('\n') + '\n' + '\n'.join(kept)
        else:
            merged = '\n'.join(kept)
        stats = self.analyze_proxy_text(merged, forced_format=forced_format)
        return merged, stats

    @staticmethod
    def _mask_ipv6_host(host: str) -> str:
        """Mask an IPv6 literal: first + last hextet only.

        E.g. [2001:db8:0:0:0:0:0:1] -> [2001:*:*:*:*:*:*:1].
        """
        inner = host[1:-1] if host.startswith('[') and host.endswith(']') else host
        hextets = [h for h in inner.split(':') if h]
        if len(hextets) >= 2:
            return '[' + ':'.join(
                [hextets[0]] + ['*'] * (len(hextets) - 2) + [hextets[-1]]
            ) + ']'
        return '[*:*]'

    def mask_proxy_for_logging(self, proxy_config: Dict[str, str]) -> str:
        """
        Mask sensitive proxy information for logging.

        Display shows the proxy the way the user entered it —
        host:port [AUTH] — with NO scheme prefix glued to it. The
        scheme (HTTP / HTTPS / SOCKS5 / SOCKS4) is internal only:
        Playwright needs it to know the proxy type, but the user
        types host:port:username:password, so the log shows
        host:port. The type is shown separately where it matters
        ("Auto-detected type HTTP for ...", "Proxy OK: ... (HTTP)").

        Args:
            proxy_config: Proxy configuration dictionary

        Returns:
            Masked proxy string safe for logging
        """
        if not proxy_config:
            return "No proxy"

        server = proxy_config.get('server', '')

        # Mask IP address (show only first and last octet)
        parts = server.split('://')
        if len(parts) == 2:
            protocol, address = parts
            if ':' in address:
                # L5: an IPv6 address splits into != 2 parts — handle
                # [ipv6]:port with rpartition before the plain split.
                if address.startswith('['):
                    host, _, port = address.rpartition(':')
                    masked_host = self._mask_ipv6_host(host)
                    auth_indicator = " [AUTH]" if 'username' in proxy_config else ""
                    # Scheme stripped from the display (see docstring).
                    return f"{masked_host}:{port}{auth_indicator}"
                host_port = address.split(':')
                if len(host_port) == 2:
                    host, port = host_port
                    # Mask IP (e.g., 192.*.*.*:8080)
                    if '.' in host:
                        octets = host.split('.')
                        if len(octets) == 4:
                            masked_host = f"{octets[0]}.*.*.{octets[3]}"
                        else:
                            masked_host = host[:4] + "***"
                    else:
                        masked_host = host[:4] + "***"

                    # Indicate if authentication is used (but don't show credentials)
                    auth_indicator = ""
                    if 'username' in proxy_config:
                        auth_indicator = " [AUTH]"

                    # Scheme stripped from the display (see docstring).
                    return f"{masked_host}:{port}{auth_indicator}"

        # No scheme yet (type not detected): mask the bare host:port the
        # same way so the log still names the proxy instead of falling
        # back to the generic "Proxy configured".
        if ':' in server:
            host, _, port = server.rpartition(':')
            if host.startswith('['):
                masked_host = self._mask_ipv6_host(host)
            elif '.' in host:
                octets = host.split('.')
                if len(octets) == 4:
                    masked_host = f"{octets[0]}.*.*.{octets[3]}"
                else:
                    masked_host = host[:4] + "***"
            else:
                masked_host = host[:4] + "***"
            auth_indicator = " [AUTH]" if 'username' in proxy_config else ""
            return f"{masked_host}:{port}{auth_indicator}"

        return "Proxy configured"


# ============================================================================
# PROXY GEOLOCATION
# ============================================================================

class ProxyGeolocation:
    """Fetches proxy geolocation information."""

    # Geolocation cache: host -> (fetched_at_epoch, location_info).
    # Bounded with a TTL so entries expire and the cache cannot grow forever.
    CACHE_TTL_SECONDS = 3600  # 1 hour
    CACHE_MAX_ENTRIES = 500
    # SHARED across ALL instances (class-level): one lookup per proxy host
    # per hour, no matter how many profiles start at once. The old
    # per-instance cache was created fresh inside every create_context
    # call, so it never survived a single profile — N workers starting
    # together fired N parallel ip-api.com requests, hit the free-tier
    # rate limit, and the failures leaked the system timezone.
    _shared_cache: Dict[str, Tuple[float, Dict[str, str]]] = {}
    # In-flight lookups, keyed by host: concurrent profiles awaiting the
    # same host share one request instead of firing duplicates.
    _inflight: Dict[str, Any] = {}
    # Round 21 (S5): clock-skew diagnostic state (class-level, once per
    # run): the offset between the local clock and the network time
    # (seconds; None = not measured yet), and whether the warning has
    # already been logged.
    _clock_skew_seconds: Optional[float] = None
    _clock_skew_warned: bool = False

    def __init__(self):
        pass

    def _cache_get(self, key: str) -> Optional[Dict[str, str]]:
        """Return a cached location if present and not expired, else None."""
        entry = ProxyGeolocation._shared_cache.get(key)
        if entry is None:
            return None
        fetched_at, location_info = entry
        if time.time() - fetched_at > self.CACHE_TTL_SECONDS:
            del ProxyGeolocation._shared_cache[key]
            return None
        return location_info

    def _cache_put(self, key: str, location_info: Dict[str, str]) -> None:
        """Store a location, evicting the oldest entry when the cache is full."""
        cache = ProxyGeolocation._shared_cache
        if len(cache) >= self.CACHE_MAX_ENTRIES:
            oldest_key = min(cache, key=lambda k: cache[k][0])
            del cache[oldest_key]
        cache[key] = (time.time(), location_info)
    
    def extract_ip_from_proxy(self, proxy_config: Dict[str, str]) -> Optional[str]:
        """
        Extract IP address from proxy configuration.
        
        Args:
            proxy_config: Dict with 'server' key containing proxy URL
                         (e.g., {'server': 'http://31.56.70.200:8080'})
        
        Returns:
            IP address as string, or None if extraction fails
        """
        try:
            server = proxy_config.get('server', '')
            # Remove protocol prefix
            if '://' in server:
                server = server.split('://', 1)[1]
            # Extract IP/host before port
            if ':' in server:
                # Handle IPv6 [ip]:port
                if server.startswith('['):
                    bracket_end = server.find(']')
                    if bracket_end != -1:
                        return server[1:bracket_end]
                else:
                    return server.split(':', 1)[0]
            return server
        except Exception:
            return None
    
    async def _resolve_hostname_to_ip(self, hostname: str) -> Optional[str]:
        """
        Resolve a hostname to an IP address using DNS.
        
        Args:
            hostname: Hostname to resolve (e.g., 'geo.g-w.info')
        
        Returns:
            Resolved IP address as string, or None if resolution fails
        """
        import socket
        try:
            # Check if it's already an IP address (IPv4 or IPv6). These
            # checks do not touch the network.
            try:
                socket.inet_aton(hostname)  # IPv4 check
                return hostname  # Already an IP
            except socket.error:
                # Not IPv4, check IPv6
                try:
                    socket.inet_pton(socket.AF_INET6, hostname)
                    return hostname  # Already an IPv6
                except socket.error:
                    pass  # Not an IP, proceed with DNS resolution

            # Async DNS via the event loop: loop.getaddrinfo runs the
            # lookup off the loop instead of blocking it (the old
            # socket.gethostbyname call blocked every concurrent worker).
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(
                hostname, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
            )
            if not infos:
                return None
            ip = infos[0][4][0]
            logging.info(f'Resolved hostname {hostname} to IP {ip}')
            return ip
        except (socket.gaierror, OSError) as e:
            logging.warning(f'Failed to resolve hostname {hostname}: {e}')
            return None
        except Exception as e:
            logging.warning(f'Error resolving hostname {hostname}: {e}')
            return None
    
    async def fetch_location(self, proxy_config: Dict[str, str]) -> Dict[str, str]:
        """
        Fetch geolocation for a proxy using real geolocation API.
        Returns a dictionary with location info like country, city, timezone.

        Uses ip-api.com free API for accurate geolocation.
        Supports both IP addresses and hostnames (hostnames are resolved to IPs first).

        The shared class-level cache and the in-flight table mean N workers
        starting at once for the same proxy host make ONE lookup, not N.
        A failed lookup is NEVER cached — a transient rate-limit failure
        must not poison the cache for an hour.
        """
        try:
            host_or_ip = self.extract_ip_from_proxy(proxy_config)
            if not host_or_ip:
                return {
                    'ip': 'unknown',
                    'country': 'Unknown',
                    'city': 'Unknown',
                    'timezone': None,
                    'lat': None,
                    'lon': None
                }

            # Resolve hostname to IP if needed
            ip = await self._resolve_hostname_to_ip(host_or_ip)
            if not ip:
                # If DNS resolution fails, use hostname as-is and try API
                # (API might resolve it, or we fall back to Unknown)
                ip = host_or_ip

            # Check the shared cache (use original host_or_ip as key to
            # cache both hostname and IP results)
            cache_key = host_or_ip
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached

            # Share an in-flight lookup for the same host instead of
            # firing a duplicate request (rate-limit protection).
            inflight = ProxyGeolocation._inflight.get(cache_key)
            if inflight is not None:
                return await inflight
            task = asyncio.ensure_future(
                self._fetch_location_with_retry(ip, cache_key)
            )
            ProxyGeolocation._inflight[cache_key] = task
            # M8: pop the in-flight entry only when THIS task
            # completes (done-callback, identity-checked). The old
            # finally-pop also removed it on cancellation, so a
            # concurrent caller could no longer join the running task.
            def _pop_inflight(done_task, _key=cache_key, _task=task):
                if ProxyGeolocation._inflight.get(_key) is done_task:
                    ProxyGeolocation._inflight.pop(_key, None)
            task.add_done_callback(_pop_inflight)
            return await task

        except Exception as e:
            logging.error(f'Proxy geolocation error: {e}')
            return {
                'ip': 'error',
                'country': 'Unknown',
                'countryCode': '',
                'city': 'Unknown',
                'timezone': None,
                'lat': None,
                'lon': None
            }

    async def _fetch_location_with_retry(self, ip: str, cache_key: str) -> Dict[str, str]:
        """One geolocation lookup with a single retry on failure.

        Returns the location on success (cached) or the Unknown fallback
        on failure (NOT cached — a transient failure must not poison the
        shared cache). Never raises.
        """
        last_error = None
        for attempt in (1, 2):
            # Try to fetch real geolocation data from ip-api.com (over
            # plain HTTP — the free tier is HTTP-only; HTTPS returns 403
            # "SSL unavailable for this endpoint" and the old https:// URL
            # failed every lookup, which the W2 abort turned into a total
            # launch failure).
            if aiohttp is not None:
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(
                            f'http://ip-api.com/json/{ip}',
                            timeout=aiohttp.ClientTimeout(total=5)
                        ) as response:
                            if response.status == 200:
                                # Round 21 (S5): clock-skew diagnostic —
                                # whoer.net flags "system time deviates"
                                # when the Windows clock is off vs the
                                # proxy zone. Zero new requests: reuse
                                # this response's Date header. Measured
                                # once per run (class-level flag); logged
                                # once when |skew| > 60 s.
                                try:
                                    _date_hdr = response.headers.get('Date')
                                    if _date_hdr and ProxyGeolocation._clock_skew_seconds is None:
                                        from email.utils import parsedate_to_datetime
                                        from datetime import timezone as _dt_timezone
                                        _server_time = parsedate_to_datetime(_date_hdr)
                                        if _server_time is not None:
                                            if _server_time.tzinfo is None:
                                                _server_time = _server_time.replace(tzinfo=_dt_timezone.utc)
                                            ProxyGeolocation._clock_skew_seconds = time.time() - _server_time.timestamp()
                                            if abs(ProxyGeolocation._clock_skew_seconds) > 60 and not ProxyGeolocation._clock_skew_warned:
                                                ProxyGeolocation._clock_skew_warned = True
                                                logging.warning(
                                                    f"⚠ System clock is off by {int(ProxyGeolocation._clock_skew_seconds)}s vs the network time "
                                                    "(sync Windows time: Settings → Time & language → Sync now; "
                                                    "whoer.net flags this as system-time deviation)"
                                                )
                                except Exception:
                                    # Never break the geo lookup on a diagnostic.
                                    pass
                                data = await response.json()
                                if data.get('status') == 'success':
                                    location_info = {
                                        'ip': ip,
                                        'country': data.get('country', 'Unknown'),
                                        'countryCode': data.get('countryCode', ''),  # 2-letter country code; '' = unknown, never guess
                                        'city': data.get('city', 'Unknown'),
                                        'timezone': data.get('timezone'),
                                        # Round 21 (S4): ip-api's UTC
                                        # offset in seconds — the geo
                                        # validation compares it against
                                        # the timezone's own offset.
                                        # May be None; never guess.
                                        'offset': data.get('offset'),
                                        # Same ip-api.com response, same
                                        # request — lat/lon fill the
                                        # browser geolocation (G1). May be
                                        # None; never guess.
                                        'lat': data.get('lat'),
                                        'lon': data.get('lon')
                                    }
                                    # Cache the successful result
                                    self._cache_put(cache_key, location_info)
                                    return location_info
                                last_error = data.get('message') or 'API status fail'
                            else:
                                last_error = f'HTTP {response.status}'
                except Exception as api_error:
                    last_error = str(api_error)
                    logging.warning(f'Failed to fetch real geolocation (attempt {attempt}/2): {api_error}')
            if attempt == 1:
                await asyncio.sleep(1)

        # API failed or aiohttp unavailable: report Unknown. Do NOT guess
        # a country from the IP (the old first-octet guess was labelled
        # demo/mock data but FingerprintManager used it as real
        # timezone/locale data). NOT cached — the next profile retries.
        logging.warning(
            f'Geolocation lookup failed after 2 attempts ({last_error}); '
            'returning Unknown (not cached)'
        )
        return {
            'ip': ip,
            'country': 'Unknown',
            'countryCode': '',
            'city': 'Unknown',
            'timezone': None,
            'offset': None,
            'lat': None,
            'lon': None
        }


# ============================================================================
# AD DETECTION MANAGER
# ============================================================================

# ============================================================================
# BROWSER MANAGER
# ============================================================================

def _platform_from_user_agent(user_agent: str) -> Optional[Tuple[str, str]]:
    """Return (navigator.platform, navigator.userAgentData.platform) for a UA.

    Single source of truth lives in platform_behavior.platform_for_user_agent
    (derived FROM the UA string actually used — never from the profile key:
    a Windows UA on an android profile used to report 'Linux armv8l'
    under a Windows UA, exactly the whoer.net 'Win10.0 / Linux Why?'
    mismatch). Returns None when the UA carries no recognisable OS token.
    """
    return platform_for_user_agent(user_agent)


def _chrome_major_from_user_agent(user_agent: str) -> Optional[int]:
    """Chrome major version from a UA string ('Chrome/158.0.0.0' -> 158).

    CriOS UAs carry 'CriOS/158' and no 'Chrome/' token, so match both —
    otherwise an imported iPad CriOS UA skips the version check entirely
    and a stale one passes validation (L9).
    """
    match = re.search(r'(?:Chrome|CriOS)/(\d+)', user_agent or '')
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def normalize_url(raw: Any) -> Optional[str]:
    """Validate + normalise a target URL (L1/L8 shared helper).

    Used by both the Add-URL button and the Start-path validation
    (target URLs + High CPC URLs), so a string the Add button rejects
    can no longer sail through Start unvalidated. Accepts http(s) URLs
    and bare hosts (scheme defaults to https). Dot-less hosts are
    allowed — http://localhost:8080 and intranet names are legitimate
    targets the old '.' check rejected. Returns the normalised URL,
    or None when the input cannot be a URL.
    """
    from urllib.parse import urlparse

    text = raw.strip() if isinstance(raw, str) else ''
    if not text or any(ch.isspace() for ch in text):
        return None
    if '://' not in text:
        text = 'https://' + text
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https'):
        return None
    if not (parsed.hostname or '').strip():
        return None
    return text


# JS guard injected into every context (via add_init_script): the
# --force-webrtc-ip-handling-policy launch flag alone is not enough with
# HTTP proxies that do not relay UDP/STUN — Chromium can fall back to
# host candidates and leak the machine's real IP (whoer.net leak). This
# wraps RTCPeerConnection so gathering is relay-only and any host/srflx
# candidate that slips through is swallowed before page code sees it.
WEBRTC_GUARD_JS = """
(function () {
    var OrigPC = window.RTCPeerConnection || window.webkitRTCPeerConnection;
    if (!OrigPC) { return; }
    function isLeaky(candidate) {
        if (!candidate || !candidate.candidate) { return false; }
        return /(^|\\s)typ\\s+(host|srflx)(\\s|$)/.test(candidate.candidate);
    }
    function wrapPC(config) {
        var cfg = Object.assign({}, config || {}, { iceTransportPolicy: 'relay' });
        var pc = new OrigPC(cfg);
        var handler = null;
        try {
            Object.defineProperty(pc, 'onicecandidate', {
                configurable: true,
                get: function () { return handler; },
                set: function (fn) {
                    handler = fn ? function (event) {
                        if (event && event.candidate && isLeaky(event.candidate)) { return; }
                        return fn.call(pc, event);
                    } : null;
                }
            });
        } catch (e) { /* property not configurable on this engine */ }
        var origAddEventListener = pc.addEventListener.bind(pc);
        pc.addEventListener = function (type, listener, options) {
            if (type === 'icecandidate' && typeof listener === 'function') {
                var wrapped = function (event) {
                    if (event && event.candidate && isLeaky(event.candidate)) { return; }
                    return listener.call(pc, event);
                };
                return origAddEventListener(type, wrapped, options);
            }
            return origAddEventListener(type, listener, options);
        };
        return pc;
    }
    wrapPC.prototype = OrigPC.prototype;
    window.RTCPeerConnection = wrapPC;
    if (window.webkitRTCPeerConnection) { window.webkitRTCPeerConnection = wrapPC; }
})();
"""


def _fingerprint_guard_js(fingerprint: Dict[str, Any]) -> str:
    """GoLogin-style fingerprint protections (Round 11), injected via
    the SAME add_init_script call as WEBRTC_GUARD_JS — one injection
    point for all fingerprint overrides. Values come from
    FingerprintManager.generate_fingerprint (per device).

    Everything is deterministic from the per-session canvas_seed
    (stable within a run, different across runs). Every wrapper is
    guarded so Firefox never breaks. Deliberately NOT implemented:
    fonts-list masking (Chromium exposes no API to mask the installed
    font list — see PR body), window.screen override (the real monitor
    is already consistent), DoNotTrack (already off by default).
    """
    _seed = int(fingerprint.get('canvas_seed') or 0)
    _vendor = json.dumps(fingerprint.get('webgl_vendor') or 'Google Inc. (NVIDIA)')
    _renderer = json.dumps(fingerprint.get('webgl_renderer') or '')
    _device_memory = int(fingerprint.get('device_memory') or 8)
    _locale = fingerprint.get('locale') or 'en-US'
    _languages = json.dumps([_locale] if _locale == 'en' else [_locale, 'en'])
    return f"""
(function () {{
    // Deterministic PRNG from the per-session seed (integer hash).
    // Same seed -> same noise within a run; a new profile gets a new
    // seed, so the fingerprint differs across runs.
    var _fpSeed = {_seed};
    function _fpRand(n) {{
        var x = (_fpSeed ^ Math.imul(n + 1, 2654435761)) >>> 0;
        x = (x ^ (x >>> 13)) >>> 0;
        x = Math.imul(x, 1597334677) >>> 0;
        x = (x ^ (x >>> 16)) >>> 0;
        return x / 4294967296;
    }}
    function _fpNoise(n) {{ return Math.floor(_fpRand(n) * 3) - 1; }}  // -1, 0 or 1
    function _clampByte(v) {{ return Math.max(0, Math.min(255, v)); }}
    // F1 - Canvas noise. NOTE: GoLogin's screenshot had Canvas "Off"
    // (real fingerprint); this implements Noise instead, so the canvas
    // fingerprint is stable within a run but differs across runs and
    // cannot track the profile across sessions.
    try {{
        if (window.HTMLCanvasElement && HTMLCanvasElement.prototype.toDataURL) {{
            var _origToDataURL = HTMLCanvasElement.prototype.toDataURL;
            HTMLCanvasElement.prototype.toDataURL = function () {{
                try {{
                    var w = this.width, h = this.height;
                    if (w && h) {{
                        var off = document.createElement('canvas');
                        off.width = w; off.height = h;
                        var octx = off.getContext('2d');
                        if (octx) {{
                            octx.drawImage(this, 0, 0);
                            var img = octx.getImageData(0, 0, w, h);
                            var d = img.data;
                            for (var i = 0; i < d.length; i += 4) {{
                                if (_fpRand(i) < 0.02) {{
                                    d[i] = _clampByte(d[i] + _fpNoise(i));
                                    d[i + 1] = _clampByte(d[i + 1] + _fpNoise(i + 1));
                                    d[i + 2] = _clampByte(d[i + 2] + _fpNoise(i + 2));
                                }}
                            }}
                            octx.putImageData(img, 0, 0);
                            return _origToDataURL.apply(off, arguments);
                        }}
                    }}
                }} catch (e) {{ /* fall through to the original */ }}
                return _origToDataURL.apply(this, arguments);
            }};
        }}
    }} catch (e) {{}}
    // F1b - Canvas toBlob noise (Round 21): a checker using toBlob
    // got the REAL canvas while toDataURL was noised — inconsistent.
    // Same offscreen-noise path as toDataURL; toBlob is async
    // (callback), so the original is called on the noised offscreen
    // canvas with the caller's arguments.
    try {{
        if (window.HTMLCanvasElement && HTMLCanvasElement.prototype.toBlob) {{
            var _origToBlob = HTMLCanvasElement.prototype.toBlob;
            HTMLCanvasElement.prototype.toBlob = function () {{
                try {{
                    var w = this.width, h = this.height;
                    if (w && h) {{
                        var off = document.createElement('canvas');
                        off.width = w; off.height = h;
                        var octx = off.getContext('2d');
                        if (octx) {{
                            octx.drawImage(this, 0, 0);
                            var img = octx.getImageData(0, 0, w, h);
                            var d = img.data;
                            for (var i = 0; i < d.length; i += 4) {{
                                if (_fpRand(i) < 0.02) {{
                                    d[i] = _clampByte(d[i] + _fpNoise(i));
                                    d[i + 1] = _clampByte(d[i + 1] + _fpNoise(i + 1));
                                    d[i + 2] = _clampByte(d[i + 2] + _fpNoise(i + 2));
                                }}
                            }}
                            octx.putImageData(img, 0, 0);
                            return _origToBlob.apply(off, arguments);
                        }}
                    }}
                }} catch (e) {{ /* fall through to the original */ }}
                return _origToBlob.apply(this, arguments);
            }};
        }}
    }} catch (e) {{}}
    try {{
        if (window.CanvasRenderingContext2D && CanvasRenderingContext2D.prototype.getImageData) {{
            var _origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
            CanvasRenderingContext2D.prototype.getImageData = function () {{
                var img = _origGetImageData.apply(this, arguments);
                try {{
                    var d = img.data;
                    for (var i = 0; i < d.length; i += 4) {{
                        if (_fpRand(i) < 0.02) {{
                            d[i] = _clampByte(d[i] + _fpNoise(i));
                            d[i + 1] = _clampByte(d[i + 1] + _fpNoise(i + 1));
                            d[i + 2] = _clampByte(d[i + 2] + _fpNoise(i + 2));
                        }}
                    }}
                }} catch (e) {{}}
                return img;
            }};
        }}
    }} catch (e) {{}}
    // F2 - WebGL metadata mask: vendor/renderer derived from the
    // device the picked UA names (desktop NVIDIA RTX 4070, or the
    // per-device GPU from user_agents.gpu_for_user_agent); when the
    // device is unknown the renderer is omitted rather than a wrong
    // specific GPU. Everything else passes through. The
    // WEBGL_debug_renderer_info extension object itself is untouched.
    try {{
        var _fpVendor = {_vendor};
        var _fpRenderer = {_renderer};
        function _wrapGetParameter(proto) {{
            if (!proto || !proto.getParameter) {{ return; }}
            var _orig = proto.getParameter;
            proto.getParameter = function (pname) {{
                if (pname === 37445) {{ return _fpVendor; }}   // UNMASKED_VENDOR_WEBGL
                if (pname === 37446) {{ return _fpRenderer; }} // UNMASKED_RENDERER_WEBGL
                return _orig.apply(this, arguments);
            }};
        }}
        if (window.WebGLRenderingContext) {{ _wrapGetParameter(WebGLRenderingContext.prototype); }}
        if (window.WebGL2RenderingContext) {{ _wrapGetParameter(WebGL2RenderingContext.prototype); }}
    }} catch (e) {{}}
    // F3 - WebGL image noise (readPixels +-1 on a deterministic 2% of
    // byte pixels; float pixel data is left alone). toDataURL on a
    // WebGL canvas is already covered by F1.
    try {{
        function _wrapReadPixels(proto) {{
            if (!proto || !proto.readPixels) {{ return; }}
            var _orig = proto.readPixels;
            proto.readPixels = function (x, y, width, height, format, type, pixels) {{
                var result = _orig.apply(this, arguments);
                try {{
                    var arr = pixels;
                    if (arr && (arr instanceof Uint8Array || arr instanceof Uint8ClampedArray)) {{
                        for (var i = 0; i < arr.length; i++) {{
                            if (_fpRand(i) < 0.02 && arr[i] > 0 && arr[i] < 255) {{
                                arr[i] = arr[i] + _fpNoise(i);
                            }}
                        }}
                    }}
                }} catch (e) {{}}
                return result;
            }};
        }}
        if (window.WebGLRenderingContext) {{ _wrapReadPixels(WebGLRenderingContext.prototype); }}
        if (window.WebGL2RenderingContext) {{ _wrapReadPixels(WebGL2RenderingContext.prototype); }}
    }} catch (e) {{}}
    // F4 - Audio Context noise: +-1e-7 on a deterministic 2% of
    // samples. Inaudible, but the audio fingerprint differs per run.
    try {{
        if (window.AudioBuffer && AudioBuffer.prototype.getChannelData) {{
            var _origGetChannelData = AudioBuffer.prototype.getChannelData;
            AudioBuffer.prototype.getChannelData = function () {{
                var data = _origGetChannelData.apply(this, arguments);
                try {{
                    for (var i = 0; i < data.length; i++) {{
                        if (_fpRand(i) < 0.02) {{ data[i] = data[i] + _fpNoise(i) * 1e-7; }}
                    }}
                }} catch (e) {{}}
                return data;
            }};
        }}
    }} catch (e) {{}}
    try {{
        if (window.AnalyserNode) {{
            if (AnalyserNode.prototype.getFloatFrequencyData) {{
                var _origFloatFreq = AnalyserNode.prototype.getFloatFrequencyData;
                AnalyserNode.prototype.getFloatFrequencyData = function (array) {{
                    var r = _origFloatFreq.apply(this, arguments);
                    try {{
                        for (var i = 0; i < array.length; i++) {{
                            array[i] = array[i] + _fpNoise(i) * 1e-7;
                        }}
                    }} catch (e) {{}}
                    return r;
                }};
            }}
            if (AnalyserNode.prototype.getByteFrequencyData) {{
                var _origByteFreq = AnalyserNode.prototype.getByteFrequencyData;
                AnalyserNode.prototype.getByteFrequencyData = function (array) {{
                    var r = _origByteFreq.apply(this, arguments);
                    try {{
                        for (var i = 0; i < array.length; i++) {{
                            if (array[i] > 0 && array[i] < 255) {{ array[i] = array[i] + _fpNoise(i); }}
                        }}
                    }} catch (e) {{}}
                    return r;
                }};
            }}
        }}
    }} catch (e) {{}}
    // F5 - Client Rects noise: a uniform sub-pixel offset (at most
    // +-0.05 px, derived from the session seed) applied to every rect
    // on the page. Relative layout is preserved exactly, so the RPA
    // click vetting (bounding boxes, centre clicks) is unaffected;
    // the noise stays far below 1 px and width/height never collapse.
    try {{
        if (window.Element && Element.prototype.getBoundingClientRect) {{
            var _rectDx = (_fpRand(101) - 0.5) * 0.1;
            var _rectDy = (_fpRand(102) - 0.5) * 0.1;
            var _rectDw = (_fpRand(103) - 0.5) * 0.1;
            var _rectDh = (_fpRand(104) - 0.5) * 0.1;
            function _noiseRect(r) {{
                var left = r.left + _rectDx;
                var top = r.top + _rectDy;
                var width = Math.max(0, r.width + _rectDw);
                var height = Math.max(0, r.height + _rectDh);
                return {{
                    x: left, y: top, left: left, top: top,
                    width: width, height: height,
                    right: left + width, bottom: top + height,
                    toJSON: function () {{ return {{ x: this.x, y: this.y, width: this.width, height: this.height, top: this.top, right: this.right, bottom: this.bottom, left: this.left }}; }}
                }};
            }}
            var _origRect = Element.prototype.getBoundingClientRect;
            Element.prototype.getBoundingClientRect = function () {{
                try {{ return _noiseRect(_origRect.apply(this, arguments)); }} catch (e) {{ return _origRect.apply(this, arguments); }}
            }};
            if (Element.prototype.getClientRects) {{
                var _origRects = Element.prototype.getClientRects;
                Element.prototype.getClientRects = function () {{
                    try {{
                        var list = _origRects.apply(this, arguments);
                        var out = [];
                        for (var i = 0; i < list.length; i++) {{ out.push(_noiseRect(list[i])); }}
                        return out;
                    }} catch (e) {{ return _origRects.apply(this, arguments); }}
                }};
            }}
        }}
    }} catch (e) {{}}
    // F6 - Media Devices mask (GoLogin: 1 video / 1 audio-in /
    // 1 audio-out). getUserMedia is NOT touched (real permission flow).
    try {{
        if (navigator.mediaDevices && navigator.mediaDevices.enumerateDevices) {{
            navigator.mediaDevices.enumerateDevices = function () {{
                return Promise.resolve([
                    {{ deviceId: 'default-video', kind: 'videoinput', label: 'Integrated Camera', groupId: '' }},
                    {{ deviceId: 'default-audio-in', kind: 'audioinput', label: 'Microphone', groupId: '' }},
                    {{ deviceId: 'default-audio-out', kind: 'audiooutput', label: 'Speakers', groupId: '' }}
                ]);
            }};
        }}
    }} catch (e) {{}}
    // F7 - deviceMemory, per device (8 GB on all three profiles).
    // hardwareConcurrency keeps its existing override above - it now
    // reads the per-device value from generate_fingerprint.
    try {{
        Object.defineProperty(navigator, 'deviceMemory', {{
            get: function () {{ return {_device_memory}; }}
        }});
    }} catch (e) {{}}
    // F8 - Plugins spoof: Chrome PDF Viewer + Chromium PDF Viewer
    // only (this is Chrome - no Edge/Safari-only entries).
    try {{
        function _makePlugin(name, filename, description) {{
            var p;
            try {{ p = Object.create(Plugin.prototype); }} catch (e) {{ p = {{}}; }}
            // defineProperty (not assignment): the prototype exposes
            // these as getter-only, so plain assignment would silently
            // fail and leave the fields undefined.
            Object.defineProperty(p, 'name', {{ value: name }});
            Object.defineProperty(p, 'filename', {{ value: filename }});
            Object.defineProperty(p, 'description', {{ value: description }});
            Object.defineProperty(p, 'length', {{ value: 0 }});
            return p;
        }}
        var _pdfViewer = _makePlugin('Chrome PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format');
        var _chromiumPdfViewer = _makePlugin('Chromium PDF Viewer', 'mhjfbmdgcfjbbpaeojofohoefgiehjai', 'Portable Document Format');
        var _fpPlugins = [_pdfViewer, _chromiumPdfViewer];
        var _pluginArray = {{
            length: 2,
            item: function (i) {{ return _fpPlugins[i] || null; }},
            namedItem: function (name) {{
                for (var i = 0; i < _fpPlugins.length; i++) {{
                    if (_fpPlugins[i].name === name) {{ return _fpPlugins[i]; }}
                }}
                return null;
            }}
        }};
        _pluginArray[0] = _pdfViewer;
        _pluginArray[1] = _chromiumPdfViewer;
        _pluginArray[Symbol.iterator] = function () {{
            var i = 0;
            return {{ next: function () {{
                return i < _fpPlugins.length
                    ? {{ value: _fpPlugins[i++], done: false }}
                    : {{ done: true }};
            }} }};
        }};
        Object.defineProperty(navigator, 'plugins', {{ get: function () {{ return _pluginArray; }} }});
        function _makeMimeType(type, description, suffixes, plugin) {{
            var m;
            try {{ m = Object.create(MimeType.prototype); }} catch (e) {{ m = {{}}; }}
            Object.defineProperty(m, 'type', {{ value: type }});
            Object.defineProperty(m, 'description', {{ value: description }});
            Object.defineProperty(m, 'suffixes', {{ value: suffixes }});
            Object.defineProperty(m, 'enabledPlugin', {{ value: plugin }});
            return m;
        }}
        var _fpMimeTypes = [
            _makeMimeType('application/pdf', 'Portable Document Format', 'pdf', _pdfViewer),
            _makeMimeType('application/x-google-chrome-pdf', 'Portable Document Format', 'pdf', _pdfViewer)
        ];
        var _mimeArray = {{
            length: 2,
            item: function (i) {{ return _fpMimeTypes[i] || null; }},
            namedItem: function (name) {{
                for (var i = 0; i < _fpMimeTypes.length; i++) {{
                    if (_fpMimeTypes[i].type === name) {{ return _fpMimeTypes[i]; }}
                }}
                return null;
            }}
        }};
        _mimeArray[0] = _fpMimeTypes[0];
        _mimeArray[1] = _fpMimeTypes[1];
        _mimeArray[Symbol.iterator] = function () {{
            var i = 0;
            return {{ next: function () {{
                return i < _fpMimeTypes.length
                    ? {{ value: _fpMimeTypes[i++], done: false }}
                    : {{ done: true }};
            }} }};
        }};
        Object.defineProperty(navigator, 'mimeTypes', {{ get: function () {{ return _mimeArray; }} }});
    }} catch (e) {{}}
    // F9 - Languages explicit (the context locale already sets this;
    // one line for determinism).
    try {{
        Object.defineProperty(navigator, 'languages', {{
            get: function () {{ return {_languages}; }}
        }});
    }} catch (e) {{}}
    // Deliberately NOT implemented: fonts-list masking (F10 -
    // Chromium exposes no API to mask the installed font list;
    // intercepting measureText breaks layout and is itself
    // detectable), window.screen override (F11 - the real monitor is
    // already consistent), DoNotTrack (F12 - already off by default).
}})();
"""


class BrowserManager:
    """Manages Playwright browser instances using persistent contexts."""
    
    def __init__(self, log_manager: LogManager, lifecycle=None):
        self.log_manager = log_manager
        # Centralized lifecycle manager (stability §1/§2): the launch
        # guard in create_context and the init-once guard in
        # initialize() consult it. Defaults to the process-wide
        # singleton; AutomationWorker passes its own reference down.
        self.lifecycle = lifecycle if lifecycle is not None else APP_LIFECYCLE
        # Playwright init-once state (stability §2): the lock serializes
        # concurrent first-wave starts (asyncio.Lock binds to its loop
        # lazily, so constructing it here on the GUI thread is safe on
        # Python 3.10+); the flag makes a repeat initialize() a no-op.
        # Both are cleared by close()/force_close_all() so the next
        # run — or a driver restart — starts a fresh driver.
        self._playwright_init_lock = asyncio.Lock()
        self._playwright_started = False
        # Cache of detected Chrome major per executable path, so the
        # --version probe for an engine browser (e.g. Orbita 157) runs
        # once per distinct executable, not once per profile.
        self._exe_major_cache: Dict[str, Optional[int]] = {}
        self.playwright: Optional[Playwright] = None
        self.browser: Optional[Browser] = None  # Kept for compatibility but not used with persistent context
        self.context: Optional[BrowserContext] = None
        self.fingerprint_manager = FingerprintManager()
        self.proxy_manager = ProxyManager()
        self.headless = False
        self.active_contexts = []  # Track all active persistent contexts for cleanup
        self.imported_useragents = []  # Store imported useragents
        self.imported_cookies = []  # Store imported cookies
        self.geo_failed_servers = set()  # Proxy servers whose geolocation aborted (R8: rotate, don't retry)
        # Driver-crash recovery: the Node Playwright driver process
        # can die (e.g. the proxy provider resets a TLS handshake
        # and the driver's socket error is unhandled), after which
        # EVERY Playwright call fails with "Connection closed while
        # reading from the driver". _last_context_error is the real
        # reason the last context creation failed (so the caller can
        # log it); _last_driver_restart bounds restarts so concurrent
        # slots hitting the same dead driver do not restart twice.
        self._last_context_error: Optional[Exception] = None
        self._last_driver_restart: float = 0.0

    def remove_context(self, context) -> None:
        """Drop one context from the live-window list (Round 20, S5).

        ``active_contexts`` is the list the first-wave count check
        reads, so a closed context must come off it — otherwise a
        window that died inside the first 5 s is still counted.
        Never raises (missing entries are already gone).
        """
        try:
            self.active_contexts.remove(context)
        except ValueError:
            pass

    async def initialize(self):
        """Initialize Playwright only (no browser launch with persistent contexts).

        Init-once per lifecycle (stability §2): the first wave of slots
        used to race here — each saw ``self.playwright`` unset and
        started its own driver, and the second overwrote the reference,
        leaking the first driver process. The lock serializes starts
        and the flag makes a repeat call a no-op, so concurrent
        ``create_context`` calls share exactly one driver.
        """
        if self.playwright is not None and self._playwright_started:
            return True
        async with self._playwright_init_lock:
            return await self._initialize_locked()

    async def _initialize_locked(self):
        """Driver start itself; caller must hold ``_playwright_init_lock``."""
        if self.playwright is not None and self._playwright_started:
            return True
        try:
            self.log_manager.log('━━━ Browser Initialization Started ━━━')
            browser_root = configure_browser_environment()
            self.log_manager.log(f'Browser directory: {browser_root}')
            self.log_manager.log('Initializing Playwright...')
            self.playwright = await async_playwright().start()
            self.log_manager.log('✓ Playwright started successfully')
            self.log_manager.log('Browser engine initialized')
            # Log the exact managed browser executables so there is no
            # doubt which browser the bot launches: the Playwright
            # bundled Chromium (the same one the Downloads section
            # installs), never the system Chrome.
            for _browser_name in SUPPORTED_BROWSERS:
                _exe = Path(getattr(self.playwright, _browser_name).executable_path)
                self.log_manager.log(
                    f'✓ Managed {_browser_name.title()} executable: {_exe} '
                    f'(exists: {_exe.exists()})'
                )
            self.log_manager.log('━━━ Browser Initialization Complete ━━━')
            self._playwright_started = True

            return True

        except Exception as e:
            error_msg = str(e)
            self.log_manager.log(f'Playwright initialization error: {error_msg}', 'ERROR')
            # A half-started driver must never be kept: clear the
            # reference so the next attempt starts fresh instead of
            # reusing a dead object.
            self.playwright = None
            self._playwright_started = False
            return False

    @staticmethod
    def _is_driver_dead_error(error) -> bool:
        """True when an exception means the Playwright driver process
        itself died (not a proxy/site failure).

        The Node driver dies on an unhandled socket error — e.g. a
        proxy provider resetting a TLS handshake to the proxy port —
        and every later Playwright call fails with exactly this
        message. Retrying the same call on the dead driver can never
        succeed; the only recovery is restarting the driver process.
        """
        return 'connection closed while reading from the driver' in str(error or '').lower()

    async def restart_playwright(self) -> bool:
        """Restart the Playwright driver process after it died.

        Stops the dead driver (best-effort, short timeout), drops
        the stale object, and starts a fresh driver via
        initialize(). The browsers the dead driver managed are
        uncontrollable after its death, so their leftover windows
        are closed too (the slots relaunch fresh ones) — otherwise
        every driver crash would leave its windows on screen next
        to the relaunched ones. Guarded by a 2 s cooldown:
        concurrent slots hitting the same dead driver must not
        restart twice — the second caller just takes the fresh
        driver the first caller started. Returns True when a live
        driver is in place.
        """
        now = time.monotonic()
        if now - self._last_driver_restart < 2.0 and self.playwright is not None:
            return True
        self._last_driver_restart = now
        self.log_manager.log(
            '⚠ Playwright driver died — restarting it (all browser windows will relaunch)…',
            'WARNING',
        )
        if self.playwright is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.playwright.stop()), timeout=3.0)
            except Exception:
                pass
            self.playwright = None
        # The dead driver's browsers are orphaned windows now —
        # close them so they do not pile up next to the relaunched
        # ones. (run_automation does the same at run start.)
        try:
            orphaned = await asyncio.to_thread(BrowserManager.close_orphaned_browsers)
        except Exception:
            orphaned = 0
        if orphaned:
            self.log_manager.log(f'✓ Closed {orphaned} leftover browser window(s) from the dead driver', 'INFO')
        try:
            ok = await self.initialize()
        except Exception:
            ok = False
        if ok and self.playwright is not None:
            self.log_manager.log('✓ Playwright driver restarted', 'INFO')
            return True
        self.log_manager.log('✗ Playwright driver restart failed — restart the bot and try again', 'ERROR')
        return False

    async def _inject_cookies(self, context, cookies):
        """Inject cookies into a browser context.

        Tries the whole batch first (fast path). If Playwright rejects
        the batch (e.g. one expired or malformed cookie), retries
        cookie-by-cookie so one bad cookie cannot drop the rest.
        Returns (injected_count, failed_count). Adding a cookie that is
        already present overwrites it, so a partial batch followed by
        the per-cookie retry cannot double-count.
        """
        try:
            await context.add_cookies(cookies)
            return len(cookies), 0
        except Exception:
            pass
        injected = 0
        failed = 0
        for cookie in cookies:
            try:
                await context.add_cookies([cookie])
                injected += 1
            except Exception:
                failed += 1
        return injected, failed

    def pop_geo_failed(self, server: str) -> bool:
        """One-shot check: did this proxy server's geolocation abort?

        create_context records the server when a profile is aborted for a
        missing timezone. The slot consumes the record here so a geo abort
        rotates to the next proxy instead of retrying the same one (which
        fails identically forever). Returns True once per recorded abort.
        """
        if server and server in self.geo_failed_servers:
            self.geo_failed_servers.discard(server)
            return True
        return False


    async def create_context(
        self,
        platform: str = 'windows',
        use_proxy: bool = True,
        proxy_override: Optional[Dict] = None,
        engine: str = 'Chromium',
        window_bounds: Optional[Dict[str, int]] = None,
    ) -> Optional[BrowserContext]:
        """Create a new browser persistent context with unique profile.
        
        Uses launch_persistent_context to create real Chrome windows with their own taskbar icons.
        Each context gets a unique profile folder in profiles/profile_XXXX.
        
        CRITICAL: Fetches proxy location FIRST, then generates fingerprint matching proxy country.
        This ensures browser location matches proxy location (USA proxy → USA fingerprint).

        Args:
            engine: One of 'Chromium', 'Firefox' or 'Orbita'. Controls
                    which browser is launched: 'Chromium' = the
                    Playwright-managed build, 'Firefox' = Firefox,
                    'Orbita' = the bot's OWN Orbita copy (downloaded by
                    the Downloads section into the bot's own folder; if
                    it has not been downloaded yet the profile is
                    aborted, never silently replaced by Chromium).
            platform: Device profile key ('desktop' / 'android' /
                    'tablet'). The per-profile pick from the caller —
                    NOT overridden by any single config value — so the
                    launched browser is the device the user selected.
        """
        # Lifecycle §1 — startup / launch guard: this is the single
        # funnel for every visible browser launch (all three call sites
        # go through here), and a window may open only while a run is
        # active. A call from startup code, a download worker, or a
        # half-torn-down run is refused instead of opening Chrome
        # before START. The worker confirms RUNNING before the pool
        # opens its first browser (see run_automation).
        if not self.lifecycle.browser_launch_allowed():
            self.log_manager.log(
                'Refusing to launch a browser: no automation run is '
                f'active (lifecycle phase={self.lifecycle.phase})',
                'WARNING',
            )
            return None
        # B6: the cleanup close below catches plain Exception, so no
        # Playwright-specific import is needed here anymore.
        try:
            # H3: track the temp profile dir (and any half-created context)
            # so the except path below can remove them instead of leaking.
            temp_dir = None
            context = None
            if not self.playwright:
                success = await self.initialize()
                if not success or not self.playwright:
                    self.log_manager.log('Cannot create context: Playwright initialization failed', 'ERROR')
                    return None
            
            # CRITICAL FIX: Fetch proxy BEFORE generating fingerprint
            # This allows fingerprint to match proxy location
            proxy_config = None
            proxy_location = None
            if use_proxy:
                if proxy_override is not None:
                    # Use provided proxy directly (retry scenario — don't consume from queue)
                    proxy_config = proxy_override
                else:
                    proxy_config = self.proxy_manager.get_proxy_config()
                if proxy_config:
                    # Fetch proxy geolocation FIRST
                    geo_manager = ProxyGeolocation()
                    # H2: a hung geolocation lookup must not block the worker
                    # slot forever — 15s timeout (2 attempts x 5s + 1s
                    # sleep = max 11s), treated as proxy failure.
                    try:
                        proxy_location = await asyncio.wait_for(
                            geo_manager.fetch_location(proxy_config), timeout=15
                        )
                    except asyncio.TimeoutError:
                        self.log_manager.log('✗ Proxy geolocation timed out after 15s — treating as proxy failure; profile aborted', 'ERROR')
                        self.geo_failed_servers.add(proxy_config.get('server', ''))
                        return None
                    
                    # Validate proxy_location: a proxy run MUST have a
                    # timezone. Without one the context omits timezone_id
                    # and Playwright silently uses the SYSTEM timezone —
                    # the whoer.net leak (Asia/Karachi on a US proxy).
                    # Never proceed without it: abort the profile like a
                    # proxy failure instead of leaking the system zone.
                    if proxy_location and proxy_location.get('timezone'):
                        # Display the proxy the way the user entered it
                        # (host:port [AUTH]) — never the raw server
                        # with its scheme prefix glued on. The pass
                        # note names the loop pass this proxy belongs
                        # to (Rotating only) — logged after the fetch,
                        # so it is exact in both modes.
                        masked = self.proxy_manager.mask_proxy_for_logging(proxy_config)
                        pass_no, pass_total = self.proxy_manager.current_loop_pass()
                        pass_note = f' | 🔁 Pass {pass_no} of {pass_total}' if self.proxy_manager.proxy_mode == 'rotating' else ''
                        self.log_manager.log(f'✓ Proxy selected: {masked}{pass_note}')
                        self.log_manager.log(f'✓ Proxy Location: {proxy_location["country"]} ({proxy_location.get("countryCode", "?")}), IP: {proxy_location["ip"]}')
                        self.log_manager.log(f'✓ Proxy Timezone: {proxy_location["timezone"]}')
                        # Round 21 (S4): geo-consistency validation —
                        # the ip-api answer itself can be wrong (a NYC
                        # IP reporting Europe/Berlin). Reject ONLY
                        # plainly impossible combinations, never exact
                        # zones: the timezone's continent must be
                        # plausible for the country, and the timezone's
                        # current UTC offset must equal ip-api's offset.
                        # On failure use the existing geo-failure path
                        # (log loudly, mark the proxy failed, abort and
                        # rotate) — never apply a wrong zone.
                        _geo_ok = True
                        _geo_why = ''
                        _geo_tz = proxy_location.get('timezone')
                        _geo_cc = proxy_location.get('countryCode') or ''
                        _geo_offset = proxy_location.get('offset')
                        _geo_continents = {
                            'US': {'America', 'Pacific'},  # Pacific/Honolulu
                            'CA': {'America'},
                            'GB': {'Europe'},
                            'DE': {'Europe'},
                            'FR': {'Europe'},
                            'IT': {'Europe'},
                            'ES': {'Europe'},
                            'NL': {'Europe'},
                            'SE': {'Europe'},
                            'NO': {'Europe'},
                            'DK': {'Europe'},
                            'FI': {'Europe'},
                            'PL': {'Europe'},
                            'RU': {'Europe', 'Asia'},  # spans both
                            'JP': {'Asia'},
                            'CN': {'Asia'},
                            'IN': {'Asia'},
                            'SG': {'Asia'},
                            'AU': {'Australia'},
                            'NZ': {'Pacific'},
                            'BR': {'America'},
                            'MX': {'America'},
                            'AR': {'America'},
                        }.get(_geo_cc)
                        if _geo_tz and _geo_continents:
                            if not any(_geo_tz == c or _geo_tz.startswith(c + '/') for c in _geo_continents):
                                _geo_ok = False
                                _geo_why = f"timezone '{_geo_tz}' is not in {sorted(_geo_continents)} for country {_geo_cc}"
                        if _geo_ok and _geo_tz and _geo_offset is not None:
                            try:
                                from datetime import timezone as _dt_timezone
                                from zoneinfo import ZoneInfo
                                _now_utc = datetime.now(_dt_timezone.utc)
                                _tz_offset = _now_utc.astimezone(ZoneInfo(_geo_tz)).utcoffset()
                                if _tz_offset is not None and _tz_offset.total_seconds() != float(_geo_offset):
                                    _geo_ok = False
                                    _geo_why = f"timezone '{_geo_tz}' offset {int(_tz_offset.total_seconds())}s != ip-api offset {int(float(_geo_offset))}s"
                            except Exception:
                                # Unknown zone name or bad offset: do not
                                # fail a profile on an unparseable answer.
                                pass
                        if not _geo_ok:
                            self.log_manager.log(f'✗ Proxy geolocation inconsistent ({_geo_why}) — profile aborted, proxy rotated', 'ERROR')
                            self.geo_failed_servers.add(proxy_config.get('server', ''))
                            return None
                        _geo_offset_note = f" (offset {_geo_offset}s)" if _geo_offset is not None else ""
                        self.log_manager.log(f'✓ Proxy geo consistent: {_geo_tz} / {_geo_cc}{_geo_offset_note}')
                    else:
                        self.log_manager.log('✗ Proxy geolocation failed: no timezone for this proxy — profile aborted (system timezone would leak)', 'ERROR')
                        self.geo_failed_servers.add(proxy_config.get('server', ''))
                        return None
            
            # The fingerprint is generated AFTER the UA is final (below),
            # passing proxy_location so it matches the proxy country.
            # The profile comes from the per-profile `platform` pick —
            # there is NO single device_mode override any more: the old
            # config device_mode always won over the per-profile pick,
            # so "Desktop selected, Mobile Chrome opens" was the result.
            profile = get_device_profile(platform)
            platform = profile.key

            # Normalise engine name for logging and selection.
            # engine_lower drives all conditional logic; engine_display is used for logs.
            engine_lower = (engine or 'Chromium').strip().lower()
            _engine_display_map = {'firefox': 'Firefox'}
            engine_display = _engine_display_map.get(engine_lower, 'Chromium')

            # Resolve the browser executable BEFORE picking the UA, so the
            # picked UA can match the launched binary's version. Priority:
            #   1. the engine the user selected: 'orbita' uses the bot's
            #      OWN Orbita copy (downloaded by the Downloads section
            #      into the bot's own folder) — and ONLY then;
            #   2. Playwright-managed Chromium (default, 'chromium').
            # A selected Orbita that has not been downloaded yet aborts
            # the profile loudly — silently falling back would launch a
            # different browser than the user asked for. The profile is
            # aborted with a clear message telling the user to download
            # Orbita from the Downloads section — Chromium is NEVER
            # silently launched when Orbita was chosen. Orbita is
            # Chromium-based, so it is ignored for the Firefox engine.
            playwright_browser = self.playwright.firefox if engine_lower == 'firefox' else self.playwright.chromium
            executable_path: Optional[Path] = None
            if engine_lower != 'firefox':
                if engine_lower == 'orbita':
                    orbita_path = orbita_browser_path()
                    if orbita_path.is_file():
                        executable_path = orbita_path
                        self.log_manager.log(f'✓ Browser: Orbita (bot download) — {executable_path}')
                    else:
                        self.log_manager.log('✗ Orbita selected but not downloaded — open the Downloads section and download Orbita, then press Start again. Chromium was NOT launched instead; profile aborted', 'ERROR')
                        return None
            if executable_path is None:
                executable_path = Path(playwright_browser.executable_path)
                if not executable_path.exists():
                    raise RuntimeError(
                        f'Managed {engine_display} executable not found: {executable_path} — '
                        'download it from the Downloads section.'
                    )
            launched_major = await asyncio.to_thread(self._detect_chrome_major, executable_path)
            if launched_major is not None:
                self.log_manager.log(f'✓ Browser executable reports major version {launched_major}')

            self.fingerprint_manager.platform = platform

            # Pick this instance's UA from the profile's genuine pool —
            # one random real UA per browser, matching the launched
            # binary's version (chrome_major) and the engine (Firefox
            # never gets a Chrome UA). This pick is also the reference
            # for the imported-UA checks below.
            profile_user_agent, _profile_platform = profile.pick_user_agent(
                engine_lower, chrome_major=launched_major
            )

            # Use imported useragent if available, otherwise use generated one
            # M1: validate imported user-agents (strip, non-empty); drop
            # invalid entries with a log line instead of using them blindly.
            valid_imported_useragents = [
                ua.strip() for ua in (self.imported_useragents or [])
                if isinstance(ua, str) and ua.strip()
            ]
            if self.imported_useragents and len(valid_imported_useragents) != len(self.imported_useragents):
                self.log_manager.log(
                    f'⚠ Dropped {len(self.imported_useragents) - len(valid_imported_useragents)} invalid imported user agent(s) (empty/non-string)',
                    'WARNING',
                )
            # W3/W4: an imported UA must agree with the profile it runs
            # under AND with the launched browser's version. A Windows UA
            # on an android profile (or a stale Chrome 157 UA on a
            # Chromium 158 launch) shows up on whoer.net as a UA/OS or
            # UA/browser mismatch — drop it with a warning instead of
            # using it blindly. The picked profile UA is the reference:
            # it is maintained to match the launched browser version.
            expected_platform, _expected_ua_data = (
                _platform_from_user_agent(profile_user_agent)
                or ('Win32', 'Windows')
            )
            expected_chrome_major = _chrome_major_from_user_agent(profile_user_agent)
            consistent_imported_useragents = []
            dropped_platform = 0
            dropped_version = 0
            for ua in valid_imported_useragents:
                ua_platform = _platform_from_user_agent(ua)
                if ua_platform is not None and ua_platform[0] != expected_platform:
                    dropped_platform += 1
                    continue
                ua_major = _chrome_major_from_user_agent(ua)
                if (
                    ua_major is not None
                    and expected_chrome_major is not None
                    and ua_major != expected_chrome_major
                ):
                    dropped_version += 1
                    continue
                consistent_imported_useragents.append(ua)
            if dropped_platform:
                self.log_manager.log(
                    f'⚠ Dropped {dropped_platform} imported user agent(s) '
                    f'whose OS does not match this {profile.key} profile '
                    '(would show as a UA/OS mismatch)',
                    'WARNING',
                )
            if dropped_version:
                self.log_manager.log(
                    f'⚠ Dropped {dropped_version} imported user agent(s) '
                    f'whose Chrome version does not match the launched '
                    f'browser (Chrome {expected_chrome_major})',
                    'WARNING',
                )
            if consistent_imported_useragents:
                user_agent = random.choice(consistent_imported_useragents)
                self.log_manager.log(f'✓ Using imported user agent')
            else:
                # The picked profile UA matches the launched browser
                # (desktop Chrome 156-158 / Android Chrome 156-158
                # Mobile / Firefox 142-144). The old random USER_AGENTS
                # list contained stale versions (Chrome 100/110) and a
                # random 'android' pick on a desktop run — both show up
                # on whoer.net as a UA/browser/OS mismatch.
                user_agent = profile_user_agent

            # Generate the fingerprint AFTER the UA is final, so the
            # WebGL GPU is derived from the device the UA actually
            # names (M5) — generating it before the pick meant the
            # fingerprint could only guess the device. The fingerprint
            # makes no UA/viewport pick of its own any more (M1).
            # No await sits between the pick above and this call, so
            # the shared FingerprintManager stays race-free across
            # concurrent slots (same property as before the move).
            fingerprint = self.fingerprint_manager.generate_fingerprint(
                proxy_location, user_agent=user_agent
            )

            # Create temporary profile directory that will be cleaned up automatically
            # Use tempfile.mkdtemp to create a unique temporary directory
            # The directory will persist during browser use but can be cleaned up after
            profile_root = app_data_path("profiles")
            profile_root.mkdir(parents=True, exist_ok=True)
            temp_dir = tempfile.mkdtemp(prefix="profile_", dir=profile_root)
            user_data_dir = Path(temp_dir)
            
            self.log_manager.log(f'━━━ Creating Browser Persistent Context ━━━')
            self.log_manager.log(f'Platform: {platform}')
            self.log_manager.log(f'Engine: {engine_display}')
            self.log_manager.log(f'Profile: {user_data_dir}')
            self.log_manager.log(f'User Agent: {user_agent[:60]}...')
            self.log_manager.log(f'Timezone: {fingerprint["timezone"] or "system"}, Locale: {fingerprint["locale"]}')
            # Log the anti-leak settings so the user can verify on
            # whoer.net what was actually applied.
            self.log_manager.log(
                'WebRTC: ' + (
                    'forced through proxy (disable_non_proxied_udp)'
                    if proxy_config else 'default (no proxy in use)'
                )
            )
            if proxy_location:
                self.log_manager.log(f'✓ Fingerprint MATCHED to proxy location: {proxy_location["country"]}')

            # G1: fill the browser geolocation from the SAME proxy geo
            # lookup (ip-api also returns lat/lon — captured in S1).
            # Best-effort only: missing or invalid coordinates warn and
            # skip, but the profile CONTINUES — the timezone is the hard
            # requirement (abort above); coordinates are not. Never fall
            # back to the system location, never invent coordinates.
            # Per profile: proxy_location is fetched fresh per
            # create_context call, so a different proxy means different
            # coordinates automatically, on all 4 launch paths.
            geo_coords = None
            if proxy_location:
                try:
                    _lat = float(proxy_location.get('lat'))
                    _lon = float(proxy_location.get('lon'))
                    if -90.0 <= _lat <= 90.0 and -180.0 <= _lon <= 180.0:
                        geo_coords = {'latitude': _lat, 'longitude': _lon}
                        # City-level only, 2 decimals — never full
                        # precision, never street level.
                        self.log_manager.log(
                            f"✓ Geolocation filled: {proxy_location.get('city', 'Unknown')}, "
                            f"{proxy_location.get('countryCode', '?')} (lat {_lat:.2f}, lon {_lon:.2f})"
                        )
                    else:
                        self.log_manager.log('⚠ Proxy geolocation coordinates out of range — skipping geolocation fill (timezone still applied)', 'WARNING')
                except (TypeError, ValueError):
                    self.log_manager.log('⚠ No usable proxy geolocation coordinates — skipping geolocation fill (timezone still applied)', 'WARNING')

            viewport_width = None
            viewport_height = None
            # Grid bounds apply to every profile (desktop, android,
            # tablet): the window itself must be small and positioned,
            # whichever device the profile emulates. The post-launch
            # CDP grid step already sets the viewport to these bounds
            # for all profiles, so the launch viewport must agree.
            if window_bounds:
                try:
                    raw_width = int(window_bounds.get('width', 0))
                    raw_height = int(window_bounds.get('height', 0))
                    if raw_width > 0 and raw_height > 0:
                        viewport_width = max(MIN_COMPACT_WINDOW_DIMENSION, raw_width)
                        viewport_height = max(MIN_COMPACT_WINDOW_DIMENSION, raw_height)
                except (TypeError, ValueError):
                    viewport_width = None
                    viewport_height = None

            viewport = (
                {'width': viewport_width, 'height': viewport_height}
                if viewport_width and viewport_height
                else profile.context_options()['viewport']
            )

            # Round 13 (S6): window.screen must report the device size,
            # not the real monitor — a 3440x1440 screen under a 412x915
            # mobile viewport is a fingerprint mismatch (whoer reads
            # window.screen). The window is sized to the viewport in
            # both modes (grid cell, or the genuine device size when
            # Grid View is off), so screen = the viewport size.
            screen = {'width': viewport['width'], 'height': viewport['height']}

            # Build engine-specific context options. Playwright-managed Chromium
            # is intentionally used instead of the user's installed Chrome.
            if engine_lower in ('firefox',):
                context_options = {
                    'user_agent': user_agent,
                    'viewport': viewport,
                    'locale': fingerprint['locale'],
                    'headless': False,
                    # The device selection must drive Firefox too: a
                    # mobile profile gets touch + mobile viewport flags,
                    # not a desktop context under a mobile UA.
                    'is_mobile': profile.is_mobile,
                    'has_touch': profile.has_touch,
                    'device_scale_factor': profile.device_scale_factor,
                    'screen': screen,
                }
                if window_bounds and viewport_width and viewport_height:
                    # Round 20 (S4): Firefox takes no --window-size;
                    # its CLI accepts -width/-height for the initial
                    # window instead. Best-effort: if the flags do not
                    # size the window on Windows, device shapes stay
                    # Chromium/Orbita-only (see the PR body).
                    context_options['args'] = [
                        '-width', str(viewport_width),
                        '-height', str(viewport_height),
                    ]
                if fingerprint.get('timezone'):
                    context_options['timezone_id'] = fingerprint['timezone']
                # else: omit timezone_id — Playwright uses the system
                # timezone (no proxy, or proxy geo unknown).
                if proxy_config:
                    context_options['proxy'] = proxy_config
                    if geo_coords:
                        # G2: grant + fill — behaves as GoLogin "Allow"
                        # with proxy-filled coordinates. Playwright has
                        # no real "Prompt" state (ungranted prompts
                        # auto-deny in automation), so no real prompt is
                        # claimed. (geo_coords is only set when a proxy
                        # location was fetched, so nesting it inside the
                        # proxy block is equivalent. It sits here — not
                        # after the proxy block — so the 3-way merge
                        # against the old base stays clean: Round 6
                        # deleted the lines below this block.)
                        context_options['geolocation'] = geo_coords
                        context_options['permissions'] = ['geolocation']
                    # Firefox equivalent of the Chromium WebRTC flag:
                    # only use the proxy for WebRTC (ICE) traffic.
                    context_options['firefox_user_prefs'] = {
                        'media.peerconnection.ice.proxy_only': True,
                    }
            else:
                # Chromium (default) – use the resolved executable
                # (auto-detected Orbita, or the Playwright-managed build
                # — see the resolution above).
                # C1: no security-disabling flags. '--disable-web-security'
                # and '--disable-features=IsolateOrigins,site-per-process'
                # are removed outright. '--no-sandbox' is only added on
                # non-Windows platforms (containers/CI), never by default.
                chromium_args = [
                    '--disable-blink-features=AutomationControlled',
                    '--disable-dev-shm-usage',
                    '--disable-infobars',
                    '--test-type',
                    '--disable-automation',
                    # Never show the "Restore pages?" bubble: a bot
                    # Chromium whose profile session ended abnormally
                    # (killed orphan / crash) must not offer to restore
                    # it. Real Chromium switch; ignored if unrecognised.
                    '--disable-restore-session-state',
                ]
                if not sys.platform.startswith('win'):
                    chromium_args.append('--no-sandbox')
                context_options = {
                    'user_agent': user_agent,
                    'viewport': viewport,
                    'locale': fingerprint['locale'],
                    'headless': False,  # ALWAYS VISIBLE - headless mode removed completely
                    'ignore_default_args': ['--enable-automation'],  # Remove automation flag
                    'args': chromium_args,
                    'screen': screen,
                }
                if fingerprint.get('timezone'):
                    context_options['timezone_id'] = fingerprint['timezone']
                # else: omit timezone_id — Playwright uses the system
                # timezone (no proxy, or proxy geo unknown).
                if geo_coords:
                    # G2: grant + fill — behaves as GoLogin "Allow"
                    # with proxy-filled coordinates. Playwright has no
                    # real "Prompt" state (ungranted prompts auto-deny
                    # in automation), so no real prompt is claimed.
                    context_options['geolocation'] = geo_coords
                    context_options['permissions'] = ['geolocation']
                context_options.update({
                    'is_mobile': profile.is_mobile,
                    'has_touch': profile.has_touch,
                    'device_scale_factor': profile.device_scale_factor,
                })
                if window_bounds and viewport_width and viewport_height:
                    window_x = max(0, int(window_bounds.get('x', 0)))
                    window_y = max(0, int(window_bounds.get('y', 0)))
                    context_options['args'].extend([
                        f'--window-position={window_x},{window_y}',
                        f'--window-size={viewport_width},{viewport_height}',
                    ])
                if proxy_config:
                    context_options['proxy'] = proxy_config
                    # Force WebRTC (STUN) through the proxy so the real
                    # IP is never exposed by WebRTC while the proxy IP
                    # is used for the connection (whoer.net leak).
                    chromium_args.append('--force-webrtc-ip-handling-policy=disable_non_proxied_udp')
                else:
                    # Force a direct connection: without this, Chromium
                    # inherits the OS system proxy (e.g. a stale
                    # 127.0.0.1:8080 left by another tool), which fails
                    # with ERR_PROXY_CONNECTION_FAILED even though the
                    # bot configured no proxy at all.
                    chromium_args.append('--no-proxy-server')
                    self.log_manager.log('No proxy configured, using direct connection')
            
            # Pin the launch to the resolved executable (auto-detected
            # Orbita, or the Playwright-managed build — see the
            # resolution above). There is no fallback to the system
            # Chrome: if the resolved build is missing, this profile
            # aborts (raised here so the H3 cleanup below removes the
            # temp profile dir) and the Downloads section / start prompt
            # offers the download.
            context_options['executable_path'] = str(executable_path)
            self.log_manager.log(f'Launching {engine_display} from: {executable_path}')

            # Try to create persistent context with proxy
            try:
                context = await playwright_browser.launch_persistent_context(
                    user_data_dir=str(user_data_dir),
                    **context_options
                )
                # Store the temp directory path for cleanup
                context._temp_profile_dir = user_data_dir
                self.active_contexts.append(context)
                context._humanex_engine = engine_lower
                # Log the launched browser's real version so the user can
                # verify from the log which browser actually launched
                # (auto-detected Orbita / Playwright Chromium) and which
                # version — e.g. Orbita 157.
                # context.browser is the Browser object for this
                # persistent context; .version is the launched binary's
                # own version (e.g. 158.0.0.0). This runs on EVERY launch
                # path — normal, High CPC, multi-tab and RPA all funnel
                # through create_context.
                try:
                    _launched_browser = context.browser
                    _launched_version = _launched_browser.version if _launched_browser is not None else None
                except Exception:
                    _launched_version = None
                if _launched_version:
                    self.log_manager.log(f'✓ Launched {engine_display} version {_launched_version} from: {executable_path}')
                else:
                    self.log_manager.log(f'✓ Launched {engine_display} (version unavailable) from: {executable_path}')
            except Exception as proxy_error:
                # Check if error is proxy-related
                error_str = str(proxy_error).lower()
                proxy_error_indicators = [
                    'proxy', 'econnrefused', 'etimedout', 'enotfound',
                    'connection refused', 'timeout', 'unreachable'
                ]
                is_proxy_error = any(indicator in error_str for indicator in proxy_error_indicators)
                
                if is_proxy_error and proxy_config:
                    # H1: proxy failure must NEVER silently fall back to a
                    # direct connection — that would leak the real IP while
                    # the fingerprint was generated for the proxy geo.
                    # Mark the proxy failed and abort this profile instead.
                    # Round 26 (G7): log the masked proxy label + the
                    # error TYPE, never the raw exception - the raw
                    # string can embed the proxy server address, and the
                    # codebase policy is to never log raw proxy strings.
                    self.log_manager.log(
                        f'✗ Proxy connection failed '
                        f'({type(proxy_error).__name__}): '
                        f'{self.proxy_manager.mask_proxy_for_logging(proxy_config)}',
                        'ERROR'
                    )
                    self.log_manager.log(f'✗ Proxy server: {proxy_config.get("server", "unknown")}', 'ERROR')
                    self.proxy_manager.mark_proxy_failed(proxy_config)
                    self.log_manager.log('✗ Profile aborted: proxy failed, no direct-connection fallback', 'ERROR')
                # Re-raise (proxy or not) — the outer handler logs it,
                # cleans up the temp profile dir (H3) and returns None.
                raise
            
            # Inject navigator properties via init script
            # navigator.platform must agree with the UA ACTUALLY used:
            # deriving it from the profile key reported 'Linux armv8l'
            # under a Windows UA — the whoer.net 'Win10.0 / Linux Why?'
            # mismatch. navigator.userAgentData.platform is overridden
            # too (Chromium otherwise reports the real OS, disagreeing
            # with an android/tablet profile UA in the other direction).
            # The WebRTC guard runs first: the launch flag alone cannot
            # stop host-candidate leaks through an HTTP proxy that does
            # not relay UDP/STUN.
            _platform_pair = _platform_from_user_agent(user_agent)
            if _platform_pair is None:
                _platform_pair = (
                    ('Win32', 'Windows') if profile.key == 'desktop'
                    else ('Linux armv8l', 'Android')
                )
            _platform_js, _ua_data_platform_js = _platform_pair
            # Round 21 (S2): client-hints brands must agree with the UA
            # actually used. Chromium reports userAgentData.brands /
            # fullVersionList from the LAUNCHED binary (130/151) while
            # the UA header claims the picked UA's major (156–158) — a
            # whoer.net mismatch. Override the JS-visible brands from
            # the picked UA (Chromium engines only; Firefox has no
            # brands). JS-level only: the HTTP Sec-CH-UA headers still
            # come from the binary — the R18 pin upgrade is the real fix
            # for those. Skipped when no Chrome major can be read.
            _brands_js = ''
            _brands_hint_js = ''
            _chrome_major = _chrome_major_from_user_agent(user_agent)
            if engine_lower != 'firefox' and _chrome_major is not None:
                _chrome_full_match = re.search(r'Chrome/([\d.]+)', user_agent or '')
                _chrome_full_version = _chrome_full_match.group(1) if _chrome_full_match else f'{_chrome_major}.0.0.0'
                _brands_json = json.dumps([
                    {'brand': 'Chromium', 'version': str(_chrome_major)},
                    {'brand': 'Google Chrome', 'version': str(_chrome_major)},
                    {'brand': 'Not-A.Brand', 'version': '99'},
                ])
                _full_list_json = json.dumps([
                    {'brand': 'Chromium', 'version': _chrome_full_version},
                    {'brand': 'Google Chrome', 'version': _chrome_full_version},
                    {'brand': 'Not-A.Brand', 'version': '99.0.0.0'},
                ])
                _brands_js = (
                    "\n                        Object.defineProperty(navigator.userAgentData, 'brands', {\n"
                    f"                            get: () => {_brands_json}\n"
                    "                        });\n"
                    f"                        var _fpBrands = {_brands_json};\n"
                    f"                        var _fpFullVersionList = {_full_list_json};\n"
                )
                _brands_hint_js = (
                    "\n                                if (hints && hints.indexOf('brands') !== -1) {\n"
                    "                                    data.brands = _fpBrands;\n"
                    "                                }\n"
                    "                                if (hints && hints.indexOf('fullVersionList') !== -1) {\n"
                    "                                    data.fullVersionList = _fpFullVersionList;\n"
                    "                                }"
                )
            await context.add_init_script(
                WEBRTC_GUARD_JS
                + f"""
                Object.defineProperty(navigator, 'hardwareConcurrency', {{
                    get: () => {fingerprint['hardware_concurrency']}
                }});
                Object.defineProperty(navigator, 'webdriver', {{
                    get: () => undefined
                }});
                Object.defineProperty(navigator, 'platform', {{
                    get: () => '{_platform_js}'
                }});
                try {{
                    if (navigator.userAgentData) {{
                        Object.defineProperty(navigator.userAgentData, 'platform', {{
                            get: () => '{_ua_data_platform_js}'
                        }});
                        {_brands_js}var _origGetHighEntropyValues = navigator.userAgentData.getHighEntropyValues.bind(navigator.userAgentData);
                        navigator.userAgentData.getHighEntropyValues = function (hints) {{
                            return _origGetHighEntropyValues(hints).then(function (data) {{
                                if (hints && hints.indexOf('platform') !== -1) {{
                                    data.platform = '{_ua_data_platform_js}';
                                }}{_brands_hint_js}
                                return data;
                            }});
                        }};
                    }}
                }} catch (e) {{ /* userAgentData not available on this engine */ }}
            """
                # Round 11: GoLogin-style fingerprint protections
                # (canvas/WebGL/audio/client-rects noise, WebGL metadata
                # mask, media devices 1/1/1, deviceMemory, plugins,
                # languages) — same single injection point, appended
                # after the platform block.
                + _fingerprint_guard_js(fingerprint)
            )
            self.log_manager.log(
                f'Platform override (from UA): navigator.platform={_platform_js}, '
                f'userAgentData.platform={_ua_data_platform_js}'
            )
            self.log_manager.log(
                '✓ WebRTC JS guard injected (relay-only ICE, host/srflx candidates blocked)'
            )
            # Round 11: one line per profile so the user can verify on
            # whoer.net what was actually applied. Short GPU name only
            # (vendor + short GPU name, not the full ANGLE string) —
            # derived from the fingerprint renderer itself, since the
            # GPU now varies with the picked UA device (M5).
            _webgl_match = re.search(
                r'ANGLE \([^,]+, ([^,]+),',
                fingerprint.get('webgl_renderer') or '',
            )
            _webgl_short = (
                _webgl_match.group(1) if _webgl_match
                else 'generic (GPU override omitted)'
            )
            self.log_manager.log(
                f"✓ Fingerprint protections: canvas noise, WebGL mask ({_webgl_short}), audio noise, "
                f"client-rects noise, media devices 1/1/1, deviceMemory {fingerprint.get('device_memory')}, "
                f"plugins spoof, languages {fingerprint.get('locale')}"
            )
            
            # Store proxy location for later use (e.g., displaying in browser)
            context._proxy_location = proxy_location
            context._proxy_config = proxy_config  # Store for proxy-retry tracking
            
            # Inject imported cookies if available.
            # The shared list (AppGUI.imported_cookies, updated in place
            # on import/clear/cache-load) is what the worker passed to
            # this manager at Start — so an import applies to EVERY
            # browser created after it, in all modes. One malformed or
            # rejected cookie must not fail the whole injection.
            if self.imported_cookies:
                valid_cookies = []
                dropped_cookies = 0
                for cookie in self.imported_cookies:
                    if (
                        isinstance(cookie, dict)
                        and cookie.get('name')
                        and cookie.get('value')
                        and (cookie.get('domain') or cookie.get('url'))
                    ):
                        valid_cookies.append(cookie)
                    else:
                        dropped_cookies += 1
                if dropped_cookies:
                    self.log_manager.log(
                        f'⚠ Dropped {dropped_cookies} invalid imported cookie(s) (missing name/value/domain)',
                        'WARNING',
                    )
                if valid_cookies:
                    injected, failed = await self._inject_cookies(context, valid_cookies)
                    domains = _cookie_domains(valid_cookies)
                    domain_text = ', '.join(domains[:8])
                    if len(domains) > 8:
                        domain_text += f', +{len(domains) - 8} more'
                    self.log_manager.log(
                        f'✓ Injected {injected}/{len(valid_cookies)} imported cookies '
                        f'into {engine} browser ({profile.key}) — {len(domains)} domain(s): {domain_text}'
                    )
                    if failed:
                        self.log_manager.log(
                            f'⚠ {failed} imported cookie(s) were rejected by the browser',
                            'WARNING',
                        )
                else:
                    self.log_manager.log('⚠ No valid imported cookies to inject', 'WARNING')
            
            self.log_manager.log('✓ Browser persistent context created successfully')
            self.log_manager.log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
            return context
            
        except Exception as e:
            # H3: a failed creation must not leak its temp profile dir —
            # close any half-created context, then remove the directory.
            if context is not None:
                try:
                    await context.close()
                except Exception as close_error:
                    # B6: any close failure (not just Playwright errors)
                    # must still fall through to remove_context + the
                    # temp-dir removal below, and create_context must
                    # return None instead of propagating the crash.
                    self.log_manager.log(f'⚠ Half-created context close failed: {close_error}', 'DEBUG')
                # Round 20 (S5): the context was already appended to
                # active_contexts at launch — a half-created context
                # closed here must come off the list, or the first-wave
                # count check keeps counting a dead window.
                self.remove_context(context)
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            # Remember the real reason: execute_single_profile only
            # logs "Failed to create browser context" — without this
            # the slot loop (and the user) never sees WHY.
            self._last_context_error = e
            if self._is_driver_dead_error(e):
                # The Node driver process died under this launch
                # (e.g. the provider reset a TLS handshake and the
                # driver's socket error is unhandled). Retrying the
                # launch on the dead driver can never succeed — the
                # slot loop would just burn its same-proxy retries
                # with backoff 2s/4s/8s. Restart the driver now so
                # the slot's retry runs on a live driver.
                await self.restart_playwright()
            self.log_manager.log(f'Context creation error: {e}', 'ERROR')
            self.log_manager.log('This may be due to:', 'ERROR')
            self.log_manager.log('  - Invalid proxy configuration', 'ERROR')
            self.log_manager.log('  - Network connectivity issues', 'ERROR')
            self.log_manager.log('  - Managed Chromium or Firefox component is unavailable', 'ERROR')
            self.log_manager.log('  - Browser crash or resource exhaustion', 'ERROR')
            return None
    
    def _detect_chrome_major(self, exe_path: Path) -> Optional[int]:
        """Best-effort Chrome major of a Chromium-based executable.

        Runs `<exe> --version` (short timeout) and takes the first
        integer: 'Chromium 158.0.0.0' -> 158, Orbita '157.1.0-3' -> 157.
        Cached per path; None when the probe fails (caller proceeds
        unfiltered). Never raises. Synchronous — call via
        asyncio.to_thread so the worker loop is not blocked.
        """
        key = str(exe_path)
        if key in self._exe_major_cache:
            return self._exe_major_cache[key]
        major: Optional[int] = None
        try:
            import re as _re
            import subprocess as _subprocess
            result = _subprocess.run(
                [str(exe_path), '--version'],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(_subprocess, 'CREATE_NO_WINDOW', 0),
            )
            output = (result.stdout or '') + ' ' + (result.stderr or '')
            match = _re.search(r'(\d+)', output)
            if result.returncode == 0 and match:
                major = int(match.group(1))
        except Exception:
            major = None
        self._exe_major_cache[key] = major
        return major

    
    async def close(self):
        """Close all browser contexts and cleanup.

        B6 (full sweep): a single context that fails (or hangs) to
        close must not abort the shutdown — every context is closed
        independently, and playwright.stop() always runs (finally),
        so one stuck browser no longer leaves the others open with
        the Playwright driver process still running.
        """
        # B6: per-context handlers catch CancelledError / Exception, so
        # no Playwright-specific import is needed here anymore.
        try:
            # Close all active persistent contexts and cleanup temp profiles
            for context in list(self.active_contexts):
                try:
                    # Get temp directory before closing
                    temp_dir = getattr(context, '_temp_profile_dir', None)
                    await context.close()
                    # Clean up temp profile directory after closing
                    if temp_dir and temp_dir.exists():
                        try:
                            shutil.rmtree(temp_dir, ignore_errors=True)
                            self.log_manager.log(f'✓ Cleaned up profile: {temp_dir}')
                        except Exception as cleanup_error:
                            self.log_manager.log(f'⚠ Profile cleanup warning: {cleanup_error}', 'WARNING')
                except asyncio.CancelledError:
                    # B6: the 5 s wait_for in _shutdown_cleanly cancels a
                    # hung close — log it and keep closing the rest
                    # instead of abandoning the shutdown.
                    self.log_manager.log('⚠ Context close cancelled (timed out) — continuing with remaining contexts', 'WARNING')
                except Exception as close_error:
                    self.log_manager.log(f'⚠ Context close failed: {close_error}', 'WARNING')
            self.active_contexts.clear()

            # Close single context if exists (backward compatibility)
            if self.context:
                try:
                    await self.context.close()
                except asyncio.CancelledError:
                    self.log_manager.log('⚠ Single context close cancelled (timed out)', 'WARNING')
                except Exception as close_error:
                    self.log_manager.log(f'⚠ Single context close failed: {close_error}', 'WARNING')

            # Close browser if exists (old architecture, shouldn't exist with persistent context)
            if self.browser:
                try:
                    await self.browser.close()
                except asyncio.CancelledError:
                    self.log_manager.log('⚠ Browser close cancelled (timed out)', 'WARNING')
                except Exception as close_error:
                    self.log_manager.log(f'⚠ Browser close failed: {close_error}', 'WARNING')

        except asyncio.CancelledError:
            # Shutdown itself was cancelled — Playwright is still
            # stopped in the finally below, then the cancellation
            # propagates to the caller as it should.
            self.log_manager.log('Browser close cancelled — stopping Playwright before exiting', 'WARNING')
            raise
        except Exception as e:
            self.log_manager.log(f'Browser close error: {e}', 'ERROR')
        finally:
            # B6: Playwright must always be stopped, even when a
            # context close raised — otherwise the driver process is
            # left running. Shielded so a pending cancellation cannot
            # cut the stop short.
            if self.playwright:
                try:
                    await asyncio.shield(self.playwright.stop())
                except asyncio.CancelledError:
                    self.log_manager.log('⚠ Playwright stop cancelled', 'WARNING')
                except Exception as stop_error:
                    self.log_manager.log(f'⚠ Playwright stop failed: {stop_error}', 'WARNING')

            # Lifecycle §2: a stopped driver must never be kept — the
            # reference and the started flag are cleared so a later
            # initialize() (next run, or a driver restart) starts a
            # fresh driver instead of reusing a dead one. The legacy
            # single browser/context references are cleared too: they
            # were just closed above.
            self.playwright = None
            self.browser = None
            self.context = None
            self._playwright_started = False

            self.log_manager.log('Browser closed')
    
    async def force_close_all(self):
        """Forcefully and immediately close all active browser contexts without waiting."""
        # M5: specific Playwright exceptions (not silent `except: pass`)
        # for close operations, logged at WARNING.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.log_manager.log('Force closing all browsers immediately...')
            
            # Create tasks to close all contexts concurrently (don't wait for each)
            close_tasks = []
            # B7: (close task, temp dir) pairs — a profile dir is only
            # removed once its own close task actually finished, so a
            # still-dying browser never has its dir deleted from
            # under it.
            task_temp_dirs = []
            for context in self.active_contexts:
                try:
                    # Get temp directory before closing
                    temp_dir = getattr(context, '_temp_profile_dir', None)
                    # Close each context without waiting
                    task = asyncio.create_task(context.close())
                    close_tasks.append(task)
                    task_temp_dirs.append((task, temp_dir))
                except (PlaywrightError, PlaywrightTimeoutError) as close_error:
                    self.log_manager.log(f'⚠ Force-close task creation failed: {close_error}', 'WARNING')

            # Wait for all closures with a very short timeout
            if close_tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*close_tasks, return_exceptions=True),
                        timeout=2.0  # 2 second max wait
                    )
                except asyncio.TimeoutError:
                    # Force kill if they don't close in time
                    self.log_manager.log('Force killing browsers that did not close in time', 'WARNING')
                    for task in close_tasks:
                        if not task.done():
                            task.cancel()
                    # B7: a cancelled task is not a finished close —
                    # give the cancellations a bounded moment (~1 s)
                    # to land before any profile dir is removed or
                    # Playwright is stopped out from under them.
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*close_tasks, return_exceptions=True),
                            timeout=1.0,
                        )
                    except asyncio.TimeoutError:
                        self.log_manager.log(
                            'Some browsers still closing after cancel — '
                            'their profile dirs are left for the next startup cleanup',
                            'WARNING',
                        )

            # Clean up temp profile directories — only for contexts
            # whose close task actually finished. A task that is still
            # running (or was cancelled mid-close) keeps its dir: on
            # Windows a live Chrome holds those files, so deleting
            # them now would silently fail and leak the dir anyway.
            for task, temp_dir in task_temp_dirs:
                if not temp_dir or not temp_dir.exists():
                    continue
                if not task.done() or task.cancelled():
                    self.log_manager.log(
                        f'⚠ Skipping profile cleanup, browser still closing: {temp_dir}',
                        'WARNING',
                    )
                    continue
                try:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                except Exception:
                    pass
            
            self.active_contexts.clear()
            
            # Close single context if exists
            if self.context:
                try:
                    await asyncio.wait_for(self.context.close(), timeout=1.0)
                except (PlaywrightError, PlaywrightTimeoutError, asyncio.TimeoutError) as close_error:
                    self.log_manager.log(f'⚠ Single context force-close failed: {close_error}', 'WARNING')
            
            # Close browser if exists
            if self.browser:
                try:
                    await asyncio.wait_for(self.browser.close(), timeout=1.0)
                except (PlaywrightError, PlaywrightTimeoutError, asyncio.TimeoutError) as close_error:
                    self.log_manager.log(f'⚠ Browser force-close failed: {close_error}', 'WARNING')
            
            # Stop playwright
            if self.playwright:
                try:
                    await asyncio.wait_for(self.playwright.stop(), timeout=1.0)
                except (PlaywrightError, PlaywrightTimeoutError, asyncio.TimeoutError) as close_error:
                    self.log_manager.log(f'⚠ Playwright stop failed: {close_error}', 'WARNING')

            # Lifecycle §2: same stale-reference clear as close() — a
            # stopped driver must never be reused by a later initialize().
            self.playwright = None
            self.browser = None
            self.context = None
            self._playwright_started = False

            self.log_manager.log('All browsers forcefully closed')
            
        except Exception as e:
            self.log_manager.log(f'Force close error: {e}', 'ERROR')


    @staticmethod
    @staticmethod
    def _orphan_browser_where_filter() -> str:
        """PowerShell Where-Object filter matching ONLY the bot's own browsers.

        Two independent signals — either one matches:
        1. The command line contains the bot's profiles root. Every bot
           context gets a fresh temp dir under app_data_path("profiles"),
           passed as --user-data-dir (Chromium/Orbita) or -profile
           (Firefox), so every bot browser carries it.
        2. The executable path is under the bot's app-data folder. Bot
           browsers run from the bot-managed builds
           (playwright-browsers/ and orbita-browser/ under
           %APPDATA%\\HumanexBot). The user's own Chrome runs from
           Program Files and can never match this.
        Signal 2 matters because Get-CimInstance returns a null
        CommandLine for elevated/other-user processes: an orphan
        Chromium launched by an elevated bot run was invisible to the
        old command-line-only matcher, so it was never killed and sat
        next to the GUI at every startup looking like Chrome had just
        opened. Neither signal can match the user's personal Chrome.
        The script using this filter must define $root (profiles root)
        and $dataRoot (app-data root) first.
        """
        return (
            "Where-Object { "
            "($_.CommandLine -and $_.CommandLine.IndexOf($root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) "
            "-or ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($dataRoot, [System.StringComparison]::OrdinalIgnoreCase)) "
            "}"
        )

    @staticmethod
    def close_orphaned_browsers_detailed() -> Dict[str, object]:
        """Close bot-profile browsers left behind by a previous run.

        Same targets as close_orphaned_browsers(), but returns the full
        result so the caller can log it honestly instead of guessing:
        {"killed": int, "uninspectable": int, "error": str}.
        "uninspectable" counts chrome.exe/firefox.exe processes whose
        command line AND executable path could both not be read — they
        are left alone (never kill a process that cannot be identified
        as the bot's). "error" is "" on success, else a short reason
        (PowerShell failed, output unparsable, ...). Never raises.
        """
        profiles_root = str(app_data_path("profiles"))
        app_data_root = str(app_data_path())
        if sys.platform.startswith("win"):
            where_filter = BrowserManager._orphan_browser_where_filter()
            script = (
                "$root = '" + profiles_root.replace("'", "''") + "'; "
                "$dataRoot = '" + app_data_root.replace("'", "''") + "'; "
                "$all = Get-CimInstance Win32_Process -Filter "
                "\"Name='chrome.exe' OR Name='firefox.exe'\"; "
                "$uninspectable = @($all | Where-Object { -not $_.CommandLine -and -not $_.ExecutablePath }).Count; "
                "$procs = $all | " + where_filter + "; "
                "$procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                "-ErrorAction SilentlyContinue }; "
                "\"killed=$(@($procs).Count) uninspectable=$uninspectable\""
            )
            try:
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                    capture_output=True, text=True, timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {"killed": 0, "uninspectable": 0, "error": f"powershell failed: {exc}"}
            if result.returncode != 0:
                detail = (result.stderr or "").strip().splitlines()
                return {
                    "killed": 0,
                    "uninspectable": 0,
                    "error": "powershell exit %d: %s" % (
                        result.returncode,
                        detail[-1][:200] if detail else "no stderr",
                    ),
                }
            killed_match = re.search(r"killed=(\d+)", result.stdout or "")
            uninspectable_match = re.search(r"uninspectable=(\d+)", result.stdout or "")
            if killed_match is None or uninspectable_match is None:
                return {
                    "killed": 0,
                    "uninspectable": 0,
                    "error": "unparsable powershell output: %s" % ((result.stdout or "").strip()[:200]),
                }
            return {
                "killed": int(killed_match.group(1)),
                "uninspectable": int(uninspectable_match.group(1)),
                "error": "",
            }
        try:
            subprocess.run(
                ["pkill", "-f", profiles_root],
                capture_output=True, text=True, timeout=20,
            )
            return {"killed": 0, "uninspectable": 0, "error": ""}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"killed": 0, "uninspectable": 0, "error": f"pkill failed: {exc}"}

    @staticmethod
    def close_orphaned_browsers() -> int:
        """Close Chromium/Firefox processes left behind by a previous run.

        Only targets browser processes whose command line references the
        app's own temp-profile directory (profiles/profile_*) or whose
        executable lives under the bot's own app-data folder, so the
        user's own Chrome/Firefox is never touched. Best effort — never
        raises; returns how many processes were stopped (0 when the
        count is unknown, e.g. on POSIX where pkill reports none).
        Called at startup (before the GUI appears) and at run start
        (leftovers from a crash or a terminated thread) and after a
        forced thread terminate. See close_orphaned_browsers_detailed()
        for the full result (including failures and uninspectable
        processes); main() uses that one so the startup log proves
        what happened.
        """
        try:
            return int(BrowserManager.close_orphaned_browsers_detailed()["killed"])
        except Exception:
            return 0

    @staticmethod
    async def wait_for_orphans_gone(timeout: float = 3.0) -> int:
        """Wait until browsers killed by close_orphaned_browsers() have actually exited.

        Stop-Process is fire-and-forget: the kill is issued and the
        call returns while the window is still dying (~0.5–2 s).
        Launching the pool immediately shows TWO windows (dying
        orphan + new one) until the orphan finishes dying. Poll for
        matching processes (same bot-browser match as the killer)
        until none remain or the timeout elapses, then return how many
        are still present (0 = all gone). Never raises.
        """
        profiles_root = str(app_data_path("profiles"))
        app_data_root = str(app_data_path())
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            remaining = 0
            try:
                if sys.platform.startswith("win"):
                    script = (
                        "$root = '" + profiles_root.replace("'", "''") + "'; "
                        "$dataRoot = '" + app_data_root.replace("'", "''") + "'; "
                        "$procs = Get-CimInstance Win32_Process -Filter "
                        "\"Name='chrome.exe' OR Name='firefox.exe'\" | "
                        + BrowserManager._orphan_browser_where_filter() + "; "
                        "@($procs).Count"
                    )
                    # Sweep B7: blocking PowerShell inside async def
                    # stalls the worker loop (Stop cannot be scheduled
                    # while it runs) — run it in a thread.
                    result = await asyncio.to_thread(
                        subprocess.run,
                        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                        capture_output=True, text=True, timeout=10,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    remaining = int((result.stdout or "0").strip().split()[-1])
                else:
                    result = await asyncio.to_thread(
                        subprocess.run,
                        ["pgrep", "-f", profiles_root],
                        capture_output=True, text=True, timeout=10,
                    )
                    remaining = len([line for line in (result.stdout or "").splitlines() if line.strip()])
            except (OSError, ValueError, subprocess.SubprocessError):
                return 0
            if remaining <= 0:
                return 0
            if time.monotonic() >= deadline:
                return remaining
            await asyncio.sleep(0.25)

    @staticmethod
    def wait_for_orphans_gone_sync(timeout: float = 3.0) -> int:
        """Synchronous version of wait_for_orphans_gone, for main().

        main() runs before any event loop exists, so it cannot await
        the async wait. Runs it via asyncio.run() instead (a fresh
        loop; the Qt event loop has not started yet). Polls the same
        profiles-root match until no orphan browser remains or the
        timeout elapses, then returns how many are still present
        (0 = all gone). Never raises.
        """
        try:
            return asyncio.run(BrowserManager.wait_for_orphans_gone(timeout))
        except Exception:
            return 0


# ============================================================================
# AUTOMATION WORKER (Background Thread)
# ============================================================================

class AutomationWorker(QObject):
    """Background worker for automation tasks."""

    log_signal = Signal(str)
    # Sweep B14: the run outcome travels with the finish signal
    # ('clean' | 'stopped' | 'error', message) so a crashed run no
    # longer shows the same "● Ready" as a clean finish.
    finished_signal = Signal(str, str)
    # Sweep L4: (done, total) progress. Total is the proxy count when
    # proxies bound the run, else 0 (indeterminate). Signal + emission
    # only — no UI consumes it yet and none is invented here.
    progress_signal = Signal(int, int)

    # H8: never random-click elements whose href/text matches these, and
    # never click anything that navigates off-domain.
    RANDOM_CLICK_DENYLIST = (
        'logout', 'delete', 'checkout', 'payment', 'account', 'cart',
        'signout', 'sign-out', 'remove', 'unsubscribe', 'login',
        'signin', 'sign-in', 'register', 'purchase', 'buy now', 'order',
    )
    
    def __init__(self, config: Dict[str, Any], log_manager: LogManager, lifecycle=None):
        super().__init__()
        self.config = config
        self.log_manager = log_manager
        self.running = False
        self._run_error = None
        # Centralized lifecycle manager (stability §1/§2); defaults to
        # the process-wide singleton. AppGUI passes its own reference.
        self.lifecycle = lifecycle if lifecycle is not None else APP_LIFECYCLE
        self.browser_manager = BrowserManager(log_manager, self.lifecycle)
        # Per-slot in-flight launch guard (stability §2): slot numbers
        # with a context launch currently in progress. A retry racing
        # the original launch for the same slot is refused instead of
        # opening a second window for that slot (see
        # _create_context_for_slot).
        self._launch_in_flight: set = set()
        # Pass imported useragents and cookies to browser manager
        self.browser_manager.imported_useragents = config.get('imported_useragents', [])
        self.browser_manager.imported_cookies = config.get('imported_cookies', [])
        self.active_tasks = []     # Track all active async tasks for immediate cancellation
        # Sweep B1: set by stop() when the worker thread/loop does not
        # exist yet; run_automation() checks it before setting running.
        self._stop_requested = False
        self._slot_contexts: Dict[int, Tuple[Any, str]] = {}  # Round 20 (S2): slot_num -> (live context, device) for re-tiling
        self.active_pages = []     # Track open pages for stop cleanup
        # D1 (spec §6): the three cleanup sites in
        # execute_single_profile / execute_high_cpc_mode /
        # run_rpa_concurrent call self.active_browsers.remove(context)
        # and self.active_contexts.remove(context) — but neither list
        # was ever created on the worker, so every profile cleanup
        # raised AttributeError inside a finally (not ValueError, so
        # the except did not catch it). The lines after it in the
        # finally never ran: browser_manager.remove_context() was
        # skipped (the manager's live-window count leaked upward
        # forever), _slot_contexts was never popped (stale live-slot
        # entries), and the temp profile dir was never deleted. These
        # are aliases of the manager's single live list, so the
        # removes actually drop the context and the later
        # remove_context() call stays a safe no-op (it swallows
        # ValueError); nothing else in the file assigns them.
        self.active_browsers = self.browser_manager.active_contexts
        self.active_contexts = self.browser_manager.active_contexts
        # D1 (spec §6): explicit per-slot concurrency state. Slot
        # numbers are 1-based and stable across respawns; each slot
        # task only ever writes its own number, so no two slots can
        # claim the same browser. The lock exists because stop()
        # marks slots 'stopping' from the GUI thread while the pool
        # mutates the same dict on the worker loop thread. States:
        # 'idle' | 'launching' | 'active' | 'failed' | 'stopping'.
        self._slot_states: Dict[int, str] = {}
        self._slot_state_lock = threading.Lock()
        # D1 (spec §7): per-slot (proxy server, failure class, count)
        # for the identical-failure rule — after N identical failures
        # on one proxy the slot rotates instead of retrying it.
        # Keyed by slot number; cleared at pool start/end.
        self._slot_same_proxy_failure: Dict[int, Tuple[str, str, int]] = {}
        # B9: listener registration is keyed by the context object
        # itself (WeakKeyDictionary — the entry vanishes when the
        # context is GC'd), NEVER by id(context): CPython reuses ids
        # after GC, so a new context could look already-registered and
        # silently get no zoom listeners. The id() set below is only
        # a fallback for a context that cannot be weak-referenced.
        self._zoom_listener_contexts = weakref.WeakKeyDictionary()
        self._zoom_listener_context_ids = set()
        self._zoom_page_tasks = {}
        self._zoom_page_listener_ids = set()
        # M4: per-page-UUID -> owning context (a weakref, or the id()
        # fallback), so a context close can purge exactly that
        # context's zoom tasks/listeners.
        self._zoom_page_context_ids = {}
        self._event_loop = None  # H9: worker event loop, set in run()
        # Sweep B4: per-visit outcome flags MUST be per-slot dicts
        # keyed by slot/profile number — single shared booleans let
        # concurrent slots corrupt each other's results (unsolved
        # CAPTCHA read as solved, wrong proxy rotated). Same names as
        # the FIX-PLAN shared contract; worker-part2 converts the
        # read/write sites in L7000-9827.
        self._captcha_unsolved_by_slot: Dict[int, bool] = {}  # H6: CAPTCHA detected but not solved
        self._visit_proxy_failed_by_slot: Dict[int, bool] = {}  # B1: visit died on a proxy error
        self._search_open_failed_by_slot: Dict[int, bool] = {}  # search engine never opened (about:blank bug)
        self._search_via_search_by_slot: Dict[int, bool] = {}  # S1: target reached from search results
        self._slot_exit_reason: Dict[int, str] = {}  # B2: slot_num -> 'failures' | 'proxies' | 'stopped' | 'failed' (F3: RPA terminal failure stop)
        # R19 A: last profile error per slot, so the slot loop can tell
        # a user-closed browser (TargetClosedError) from a real failure.
        # execute_single_profile resets it to None at the start of every
        # profile and stores the exception it swallows; per-slot keys
        # avoid cross-slot races between concurrent slots.
        self._last_profile_error_by_slot: Dict[int, Optional[Exception]] = {}
        # Driver-crash recovery (per-run): endpoints whose HTTPS-proxy
        # trial killed the Playwright driver (the provider resets TLS
        # handshakes to the proxy port) — never try HTTPS against them
        # again this run; retrying would kill the fresh driver the
        # same way. Keyed by host:port.
        self._https_crash_endpoints: set = set()
        # Consecutive driver-death streak per slot: a driver that dies
        # twice in a row on the SAME proxy means the proxy itself is
        # triggering it — rotate instead of retrying forever.
        self._driver_dead_streak_by_slot: Dict[int, int] = {}
        # Orbita W3 — per-slot Orbita profile (W2 shape) for the
        # per-profile proxy assignment. Slot numbers are 1-based and
        # stable across respawns (same keying as the other per-slot
        # dicts). Empty until W2/W5 register profiles: with no entry
        # a slot runs on the shared pool exactly as before. Set by
        # the GUI/task layer before Start; read by
        # run_browser_instance via run_normal_mode.
        self._slot_profiles: Dict[int, Optional[Dict[str, Any]]] = {}

    def set_slot_profile(self, slot_num: int, profile: Optional[Dict[str, Any]]) -> None:
        """Register the Orbita profile a slot runs as (W3/W2).

        profile is a W2 profile dict (or None to clear the slot back
        to the shared pool). Only the profile's 'proxy' is read by
        the proxy path; the dict is stored as given.
        """
        try:
            slot = int(slot_num)
        except (TypeError, ValueError):
            return
        if profile is None:
            self._slot_profiles.pop(slot, None)
        else:
            self._slot_profiles[slot] = profile

    def clear_slot_profiles(self) -> None:
        """Drop every slot->profile registration (fresh run)."""
        self._slot_profiles.clear()
    
    def emit_log(self, message: str, level: str = 'INFO'):
        """Emit log to GUI."""
        log_entry = self.log_manager.log(message, level)
        self.log_signal.emit(log_entry)

    @staticmethod
    def _is_proxy_error(error: Exception) -> bool:
        """True when an exception is a proxy/connection failure."""
        text = str(error).lower()
        return 'proxy' in text or 'net::err' in text

    @staticmethod
    def _proxy_failure_reason(detail: str) -> str:
        """Human-readable reason for a failed proxy check.

        Distinguishes the failure kinds a user can act on: unreachable
        (refused / reset), auth rejected, timeout (slow exit-node
        allocation on a rotating proxy), unresolvable host, TLS
        failure. The raw detail is never logged here — it may contain
        a proxy URL with credentials — only this classified reason.
        """
        # Playwright reports net errors with underscores
        # (ERR_CONNECTION_REFUSED, ERR_NAME_NOT_RESOLVED) — flatten
        # them so the phrases below match either spelling.
        text = (detail or '').lower().replace('_', ' ')
        if not text:
            return 'no error detail returned by the probe'
        if 'connection closed while reading from the driver' in text:
            # The Playwright driver process died mid-check — the proxy
            # was never actually tested, so do not blame it.
            return 'not tested — the Playwright driver died during the check'
        if '407' in text or 'unauthorized' in text or 'proxy auth' in text or 'authentication required' in text:
            return 'proxy authentication failed — check username/password'
        if 'econnrefused' in text or 'connection refused' in text:
            return 'connection refused — no server listening at that address'
        if 'econnreset' in text or 'connection reset' in text or 'socket hang up' in text or 'econnaborted' in text:
            return 'connection reset — the proxy closed the connection'
        if 'etimedout' in text or 'timeout' in text or 'timed out' in text:
            return 'connection timed out — the proxy did not answer in time (rotating proxies can be slow to allocate an exit IP)'
        if 'enotfound' in text or 'getaddrinfo' in text or 'name resolution' in text or 'name not resolved' in text or 'dns' in text:
            return 'proxy host could not be resolved'
        if 'ssl' in text or 'tls' in text or 'certificate' in text:
            return 'TLS handshake failed with the proxy'
        if 'socks' in text:
            return 'SOCKS handshake failed with the proxy'
        if 'proxy' in text or 'err_proxy' in text:
            return 'proxy connection failed'
        return (detail[:100] if detail else 'unknown error')

    def _mark_visit_proxy_failed(self, context, slot_num: Optional[int] = None) -> None:
        """Record that the current visit died on a proxy error.

        Marks the proxy failed in the manager and flags the visit, so
        the visit layer raises a proxy error instead of returning False
        (which would make the slot retry the SAME dead proxy).
        Sweep B4: the flag is per-slot — a shared boolean let one
        slot consume another slot's proxy failure.
        """
        proxy_config = getattr(context, '_proxy_config', None)
        if proxy_config:
            self.browser_manager.proxy_manager.mark_proxy_failed(proxy_config)
        slot = self._resolve_slot_num(slot_num, context=context)
        self._visit_proxy_failed_by_slot[slot] = True

    def _slot_num_for_context(self, context) -> int:
        """Map a live browser context back to its slot number.

        Sweep B4: the per-slot flag dicts are keyed by slot/profile
        number; a context not in the live-slot map resolves to 0
        (unknown slot) instead of raising.
        """
        if context is None:
            return 0
        for slot_num, (live_context, _device) in self._slot_contexts.items():
            if live_context is context:
                return slot_num
        return 0

    def _resolve_slot_num(self, slot_num: Optional[int], context=None, page=None) -> int:
        """Resolve the per-slot flag key: an explicit number wins,
        else the live-context map, else 0 (unknown slot)."""
        if slot_num is not None:
            return slot_num
        ctx = context
        if ctx is None and page is not None:
            ctx = getattr(page, 'context', None)
        return self._slot_num_for_context(ctx)

    def _emit_progress(self, done: int) -> None:
        """Emit progress_signal (done, total).

        Sweep L4: the total is a real visit total only when proxies
        bound the run (proxy count); with proxies disabled the run is
        unbounded, so total is 0 (indeterminate). No UI consumes this
        yet — signal + emission only, no UI invented.
        """
        total = 0
        pm = getattr(getattr(self, 'browser_manager', None), 'proxy_manager', None)
        if pm is not None and getattr(pm, 'proxy_enabled', False):
            try:
                total = int(pm.get_proxy_count() or 0)
            except (AttributeError, TypeError, ValueError):
                total = 0
        try:
            self.progress_signal.emit(int(done), total)
        except Exception:
            pass

    # Pre-flight probe tuning (proxy section): a rotating residential
    # proxy can take seconds to allocate an exit node, so one 8 s
    # attempt is not enough to call it dead. 15 s per attempt, up to
    # 3 attempts on timeout-class failures only (other failures —
    # refused, auth, DNS — still fail fast). Worst case per scheme
    # trial is 45 s, inside the 300 s overall pre-flight cap.
    _PROBE_TIMEOUT_MS = 15000
    _PROBE_TIMEOUT_ATTEMPTS = 3

    async def _probe_proxy(self, proxy_config: Dict[str, str], url: str = 'https://example.com', attempts: Optional[int] = None):
        """Test ONE proxy config through Playwright (no browser window).

        Lightweight API request (GET url, 15 s timeout, up to
        `attempts` attempts on timeout-class failures — default
        _PROBE_TIMEOUT_ATTEMPTS) using the exact config the browsers
        would use (server + auth — username/password ARE sent, so an
        auth-required proxy is tested as authenticated, never as
        anonymous).
        Returns (ok, detail): ok is True only for HTTP < 400.
        Shared by _validate_proxies and _detect_proxy_scheme so both
        probe with the identical mechanism.
        """
        request_context = None
        try:
            request_context = await self.browser_manager.playwright.request.new_context(proxy=proxy_config)
            # R19 D (extended): retry on a timeout-class failure only —
            # a slow rotating proxy should not be dropped on one
            # attempt. Other failures (connection refused, auth, DNS)
            # fail fast. ONE exception: a transient "connection
            # closed / reset" gets a single extra attempt — a rotating
            # provider closing excess simultaneous connections (or a
            # slow exit-node handover) must not kill an entry that
            # would answer on the next try.
            max_attempts = attempts if attempts is not None else self._PROBE_TIMEOUT_ATTEMPTS
            last_error = ''
            closed_retried = False
            driver_restarted = False
            for attempt in range(1, max_attempts + 2):
                try:
                    response = await request_context.get(url, timeout=self._PROBE_TIMEOUT_MS)
                    return response.status < 400, '' if response.status < 400 else f'HTTP {response.status}'
                except Exception as exc:
                    last_error = str(exc)
                    _msg = last_error.lower()
                    if self.browser_manager._is_driver_dead_error(exc):
                        # The Node driver process died under this probe
                        # (e.g. the provider reset a TLS handshake and
                        # the driver's socket error is unhandled).
                        # Every later Playwright call fails until the
                        # driver is restarted — retrying on the dead
                        # driver is what produced the ~20x
                        # "socket.send() raised exception" spam and
                        # the all-proxies-failed pre-flight. Restart
                        # once and retry the probe on the fresh driver.
                        if driver_restarted:
                            return False, last_error
                        driver_restarted = True
                        _server = proxy_config.get('server', '')
                        _scheme = _server.split('://', 1)[0].lower() if '://' in _server else ''
                        _endpoint = _server.split('://', 1)[-1]
                        if _scheme == 'https':
                            # The TLS handshake is TO the proxy itself
                            # — this provider resets it, which is what
                            # killed the driver. Retrying HTTPS would
                            # kill the fresh driver the same way, so
                            # remember the endpoint and let the caller
                            # move on to SOCKS5/SOCKS4 instead. The
                            # driver is restarted anyway: the next
                            # scheme trial needs a live one.
                            self._https_crash_endpoints.add(_endpoint)
                            await self.browser_manager.restart_playwright()
                            return False, last_error
                        if not await self.browser_manager.restart_playwright():
                            return False, last_error
                        # The old request context belongs to the dead
                        # driver — rebuild it on the fresh one, then
                        # retry the probe once.
                        try:
                            if request_context is not None:
                                await request_context.dispose()
                        except Exception:
                            pass
                        request_context = await self.browser_manager.playwright.request.new_context(proxy=proxy_config)
                        continue
                    if 'timeout' in _msg or 'timed out' in _msg:
                        if attempt < max_attempts:
                            continue
                        return False, last_error
                    if not closed_retried and ('connection closed' in _msg or 'closed while reading' in _msg or 'connection reset' in _msg):
                        closed_retried = True
                        continue
                    return False, last_error
            return False, last_error
        except Exception as exc:
            return False, str(exc)
        finally:
            if request_context is not None:
                try:
                    await request_context.dispose()
                except Exception:
                    pass

    async def _detect_proxy_scheme(self, proxy_config: Dict[str, str]) -> Tuple[Optional[str], Dict[str, str]]:
        """Auto-detect the scheme of a scheme-less proxy (HTTP, then HTTPS, then SOCKS5, then SOCKS4).

        Tries each candidate scheme with the same probe _validate_proxies
        uses (Playwright API request + GET https://example.com, 15 s
        per attempt, up to 3 attempts on timeout, auth included — the
        configured username/password ARE sent on every trial, so an
        auth-required rotating proxy is tested as authenticated).
        The first scheme that answers wins: the proxy's server is
        rewritten to 'scheme://host:port' and the 'detected_scheme'
        marker is removed. Returns (scheme, failures): scheme is the
        detected scheme, or None when none of the four schemes
        answered (the proxy is dead — the caller drops it; never
        silently assign a type to make it work). failures maps each
        tried scheme to its classified failure reason, so the caller
        can log WHY each scheme failed instead of a bare "none
        answered" — a timeout, an auth rejection and a refused
        connection need different fixes.

        A successful probe is the proof, regardless of scheme: if no
        scheme answers on the first probe target, every scheme is
        retried once against a second target (https://www.google.com)
        before giving up — a proxy that blocks example.com but works
        everywhere else must not be rejected by type detection.

        Explicit-scheme proxies are never passed here — the user stated
        the type, so it is respected as written. HTTPS is tried AFTER
        HTTP, so it cannot mis-detect a plain HTTP proxy: an HTTP proxy
        answers the http trial first and https is never reached. (The
        old docstring claimed the opposite — that probing https would
        mis-detect HTTP proxies as dead. That is wrong as written:
        only a proxy that fails http is ever tried as https, and a
        genuine TLS proxy is exactly what the https trial finds.) An
        HTTP proxy already handles https sites via CONNECT, which the
        GET https://example.com probe proves — https detection only
        finds proxies that genuinely speak TLS on the proxy port; it
        cannot turn an HTTP proxy into an HTTPS proxy.
        """
        server = proxy_config.get('server', '')
        if server.startswith('['):
            bracket_end = server.find(']')
            host = server[:bracket_end + 1]
            port = server[bracket_end + 2:]
        else:
            host, _, port = server.rpartition(':')
        auth = {key: proxy_config[key] for key in ('username', 'password') if key in proxy_config}
        failures: Dict[str, str] = {}
        # Every proxy type Playwright/Chromium can speak. SOCKS4 is
        # tried last (it carries no password auth); a scheme is only
        # accepted when the probe through it actually succeeds, so an
        # unsupported scheme can never be mis-detected.
        for target_index, target in enumerate(('https://example.com', 'https://www.google.com')):
            # The fallback target is about a blocked first target, not
            # slowness — the first pass already retried timeouts, so
            # one attempt per scheme is enough there. Worst case per
            # endpoint: 4 schemes x 3 attempts x 15 s + 4 x 1 x 15 s.
            target_attempts = self._PROBE_TIMEOUT_ATTEMPTS if target_index == 0 else 1
            for scheme in ('http', 'https', 'socks5', 'socks4'):
                if scheme == 'https' and f"{host}:{port}" in self._https_crash_endpoints:
                    # An earlier HTTPS trial against this endpoint
                    # killed the Playwright driver (the provider
                    # resets TLS handshakes to the proxy port) —
                    # never try it again this run.
                    failures[scheme] = 'HTTPS trial crashed the Playwright driver before — skipped'
                    continue
                trial = {'server': f"{scheme}://{host}:{port}", **auth}
                ok, detail = await self._probe_proxy(trial, url=target, attempts=target_attempts)
                if ok:
                    proxy_config['server'] = trial['server']
                    proxy_config.pop('detected_scheme', None)
                    masked = self.browser_manager.proxy_manager.mask_proxy_for_logging(proxy_config)
                    self.emit_log(f'ℹ️ Auto-detected type {scheme.upper()} for {masked}')
                    return scheme, failures
                failures[scheme] = self._proxy_failure_reason(detail)
            # All four schemes failed on this target — retry the whole
            # set against the second target before declaring the proxy
            # dead (first target may be blocked by the provider).
        return None, failures

    async def _validate_proxies(self) -> bool:
        """Pre-flight check: test every loaded proxy THROUGH Playwright before any visit.

        A dead proxy must never reach the visit loop: it would only show
        the browser's ERR_PROXY_CONNECTION_FAILED page. Each proxy is
        tested concurrently with a short timeout via a lightweight
        Playwright API request (no browser window), using the exact
        proxy config the browsers will use (server + auth, all types).
        Dead proxies are dropped from the queue with a clear log naming
        the proxy; if none survive, the run is aborted (False) and no
        browser is opened. Scheme-less proxies sharing one endpoint
        are scheme-detected once per endpoint (not once per pasted
        line), and identical outcomes are logged once with an entry
        count instead of one line per pasted line.
        """
        proxy_manager = self.browser_manager.proxy_manager
        if not proxy_manager.proxy_enabled:
            return True
        proxies = list(proxy_manager.proxy_list)
        if not proxies:
            self.emit_log('✗ Cannot start: proxy enabled but no proxies loaded — add proxies to the Proxy List or disable Proxy.', 'ERROR')
            return False
        if not self.browser_manager.playwright:
            self.emit_log('✗ Cannot validate proxies: Playwright is not initialised.', 'ERROR')
            return False

        # Auto-detect the type of scheme-less proxies (HTTP first, then
        # HTTPS, then SOCKS5, then SOCKS4) — every pasted line runs without a manual
        # type choice. Explicit-scheme proxies are used as written and
        # never probed here (their mislabel fallback is in _check below).
        # M7: bound the probe gathers — a 500-line proxy list used
        # to fire 500 parallel sockets. One semaphore, both gathers.
        probe_sem = asyncio.Semaphore(15)

        async def _bounded(coro):
            async with probe_sem:
                return await coro

        unknown = [p for p in proxies if p.get('detected_scheme') == 'unknown']
        # Rotating-proxy fix: many pasted lines share ONE endpoint
        # (same host:port, different session usernames). The scheme
        # depends only on the endpoint, so detect it ONCE per unique
        # server and apply the result to every entry sharing it —
        # probing the same endpoint 10x concurrently only invites
        # the provider to throttle the probes. The representative
        # entry carries that endpoint's auth; a per-credential auth
        # failure is still caught by the regular check below.
        unknown_by_server: Dict[str, List[Dict[str, str]]] = {}
        for proxy_config in unknown:
            unknown_by_server.setdefault(proxy_config.get('server', ''), []).append(proxy_config)
        # Detected scheme per unique server, plus the per-scheme
        # failure reasons when detection fails (for the log below).
        detected_scheme_by_server: Dict[str, Optional[str]] = {}
        detect_failures_by_server: Dict[str, Dict[str, str]] = {}
        if unknown_by_server:
            # Sweep B7: overall timeout — scheme detection alone is up
            # to 4 schemes x 3 attempts x 15 s on the first target
            # plus 1 attempt per scheme on the fallback target, per
            # unique endpoint (240 s worst case, inside the 300 s cap).

            async def _detect_one(server: str, representative: Dict[str, str]):
                scheme, failures = await self._detect_proxy_scheme(representative)
                detected_scheme_by_server[server] = scheme
                detect_failures_by_server[server] = failures
                return scheme

            try:
                await asyncio.wait_for(
                    asyncio.gather(*[_bounded(_detect_one(server, entries[0])) for server, entries in unknown_by_server.items()]),
                    timeout=300,
                )
            except asyncio.TimeoutError:
                self.emit_log('✗ Proxy pre-flight timed out during proxy-type detection (300 s) — aborting run; check the proxies.', 'ERROR')
                return False
            # Apply the per-endpoint result to every entry sharing it.
            for server, entries in unknown_by_server.items():
                scheme = detected_scheme_by_server.get(server)
                if scheme is not None:
                    for proxy_config in entries:
                        proxy_config['server'] = f"{scheme}://{server}"
                        proxy_config.pop('detected_scheme', None)
        # A proxy whose type could not be detected (none of HTTP, HTTPS,
        # SOCKS5 or SOCKS4 answered on either probe target) is dead —
        # drop it here with a clear log naming WHY each scheme failed.
        # The regular check below needs
        # a scheme to test with, so it cannot handle scheme-less
        # configs. One log line per unique endpoint, not one per
        # pasted line: entries sharing an endpoint share the failure.
        detected_dead = []
        for server, entries in unknown_by_server.items():
            if detected_scheme_by_server.get(server) is not None:
                continue
            failures = detect_failures_by_server.get(server, {})
            reasons = '; '.join(f'{scheme}: {reason}' for scheme, reason in failures.items()) or 'no probe detail returned'
            masked = proxy_manager.mask_proxy_for_logging(entries[0])
            entry_note = f' (×{len(entries)} entries)' if len(entries) > 1 else ''
            self.emit_log(
                f'✗ Proxy FAILED: {masked}{entry_note} — could not detect proxy type '
                f'(none of HTTP, HTTPS, SOCKS5 or SOCKS4 answered: {reasons}). '
                'Check the proxy (is anything listening on it? are the credentials right?).',
                'ERROR',
            )
            for proxy_config in entries:
                proxy_manager.mark_proxy_failed(proxy_config)
                # Orbita W3: a proxy whose type could not be detected
                # was still TESTED (four schemes, two targets) — its
                # health is recorded, not left 'Unknown'. The combined
                # failure reasons are classified phrases only.
                proxy_manager.record_proxy_health(
                    proxy_config,
                    ProxyManager.classify_proxy_status(
                        False, '; '.join(failures.values())),
                    reasons)
                detected_dead.append(proxy_config)
        proxies = [p for p in proxies if p.get('detected_scheme') != 'unknown']
        if not proxies:
            self.emit_log('✗ Cannot start: every configured proxy failed the pre-flight check. No visits started — fix the proxies or disable Proxy.', 'ERROR')
            return False

        async def _check(proxy_config):
            ok, detail = await self._probe_proxy(proxy_config)
            if ok:
                return proxy_config, ok, detail
            # R19 D: an explicit scheme that does not answer may be a
            # mislabel (e.g. written as http:// but actually a TLS
            # proxy). Try the other schemes before dropping it and
            # log the correction; the corrected scheme is written back
            # into the config, so the run uses it.
            server = proxy_config.get('server', '')
            written_scheme, sep, rest = server.partition('://')
            if not sep:
                return proxy_config, ok, detail
            auth = {key: proxy_config[key] for key in ('username', 'password') if key in proxy_config}
            for scheme in ('http', 'https', 'socks5', 'socks4'):
                if scheme == written_scheme:
                    continue
                if scheme == 'https' and rest in self._https_crash_endpoints:
                    # This endpoint's HTTPS trial already killed the
                    # Playwright driver once — never try it again.
                    continue
                trial = {'server': f"{scheme}://{rest}", **auth}
                trial_ok, _trial_detail = await self._probe_proxy(trial)
                if trial_ok:
                    proxy_config['server'] = trial['server']
                    masked = proxy_manager.mask_proxy_for_logging(proxy_config)
                    self.emit_log(
                        f'ℹ️ Proxy {masked} written as {written_scheme.upper()}, '
                        f'actually answers as {scheme.upper()} — using {scheme.upper()}',
                        'WARNING',
                    )
                    return proxy_config, True, ''
            return proxy_config, ok, detail

        # Sequential per-endpoint check: entries sharing one endpoint
        # (same host:port, different session usernames — the rotating
        # case) are checked ONE AT A TIME. The old code fired all of
        # them concurrently (semaphore 15); the provider closed the
        # excess simultaneous connections ("Connection closed while
        # reading from the driver") and EVERY entry failed within a
        # second — even though the same proxies pass an external
        # checker that tests them one at a time (6 of 9 working).
        # Different endpoints may still be checked concurrently (up
        # to 3 at a time); only entries sharing an endpoint serialize.
        # Grouping is by host:port (scheme stripped), so entries for
        # the same endpoint in different schemes serialize too.
        check_by_endpoint: Dict[str, List[Dict[str, str]]] = {}
        for proxy_config in proxies:
            server = proxy_config.get('server', '')
            endpoint = server.split('://', 1)[-1] if '://' in server else server
            check_by_endpoint.setdefault(endpoint, []).append(proxy_config)

        async def _check_group(entries):
            group_results = []
            for proxy_config in entries:
                group_results.append(await _check(proxy_config))
            return group_results

        check_sem = asyncio.Semaphore(3)

        async def _bounded_group(entries):
            async with check_sem:
                return await _check_group(entries)

        # Sweep B7: overall timeout — the per-proxy probes run
        # sequentially per endpoint, but a wedged probe must not hold
        # pre-flight (and ignore Stop) indefinitely. 300 s matches
        # the detection cap: a slow proxy's retries (15 s x 3
        # attempts, plus the mislabel fallback) must fit inside it.
        # Trade-off, stated plainly: a long single-endpoint list of
        # black-holed (timeout) entries is slower sequentially than
        # concurrently — but concurrency is exactly what made every
        # entry fail, so sequential is the only check the provider
        # accepts; working entries answer in ~0.3 s and refused
        # ones fail at once.
        try:
            grouped = await asyncio.wait_for(
                asyncio.gather(*[_bounded_group(entries) for entries in check_by_endpoint.values()]),
                timeout=300,
            )
            results = [item for group in grouped for item in group]
        except asyncio.TimeoutError:
            self.emit_log('✗ Proxy pre-flight timed out while testing proxies (300 s) — aborting run; check the proxies.', 'ERROR')
            return False
        working = []
        dead = []
        # Summarize: identical outcomes collapse to one log line each
        # (10 copies of one rotating endpoint must not print 10
        # identical ERROR lines). mark_proxy_failed still runs per
        # entry — only the logging is grouped.
        ok_groups: Dict[Tuple[str, str], int] = {}
        dead_groups: Dict[Tuple[str, str], int] = {}
        for proxy_config, ok, detail in results:
            masked = proxy_manager.mask_proxy_for_logging(proxy_config)
            # Orbita W3: every probed proxy gets its health recorded
            # (status + classified reason only — never raw detail),
            # so the GUI health display and the re-check show the
            # pre-flight outcome instead of 'Unknown'.
            reason = '' if ok else self._proxy_failure_reason(detail)
            proxy_manager.record_proxy_health(
                proxy_config,
                ProxyManager.classify_proxy_status(ok, detail), reason)
            if ok:
                working.append(proxy_config)
                scheme = proxy_config['server'].split('://', 1)[0].upper()
                ok_groups[(masked, scheme)] = ok_groups.get((masked, scheme), 0) + 1
            else:
                dead.append(proxy_config)
                dead_groups[(masked, reason)] = dead_groups.get((masked, reason), 0) + 1
                if not self.browser_manager._is_driver_dead_error(detail):
                    # A driver-dead entry was never tested — the proxy
                    # did nothing wrong, so do not mark it failed.
                    proxy_manager.mark_proxy_failed(proxy_config)
        for (masked, scheme), count in ok_groups.items():
            entry_note = f' (×{count} entries)' if count > 1 else ''
            self.emit_log(f'✓ Proxy OK: {masked} ({scheme}){entry_note}')
        for (masked, reason), count in dead_groups.items():
            entry_note = f' (×{count} entries)' if count > 1 else ''
            self.emit_log(
                f'✗ Proxy FAILED: {masked}{entry_note} — {reason}. '
                'Check the proxy (is anything listening on it?).',
                'ERROR',
            )
        if dead or detected_dead:
            proxy_manager.proxy_list = working
            proxy_manager.initialize_queue()
        if not working:
            # A dead driver makes every probe fail with the same
            # "Connection closed" detail — that is a driver problem,
            # not a proxy problem. Say so plainly instead of blaming
            # the proxies (the old message did exactly that).
            _driver_dead = any(
                self.browser_manager._is_driver_dead_error(detail)
                for _cfg, _ok, detail in results
            )
            if _driver_dead:
                self.emit_log('✗ Cannot start: the Playwright driver died during the pre-flight check and could not be restarted — the proxies were not tested. Restart the bot and try again.', 'ERROR')
            else:
                self.emit_log('✗ Cannot start: every configured proxy failed the pre-flight check. No visits started — fix the proxies or disable Proxy.', 'ERROR')
            return False
        if dead or detected_dead:
            self.emit_log(f'⚠ Starting with {len(working)} working prox(y/ies); {len(dead) + len(detected_dead)} dead prox(y/ies) removed from the queue.', 'WARNING')
        return True

    # ==================================================================
    # ORBITA W3 — proxy health re-check (periodic / on-demand)
    # ==================================================================

    async def recheck_proxies(self, proxy_configs: List[Dict[str, str]]) -> List[Tuple[str, str]]:
        """Re-check a list of proxies WITHOUT changing the pool.

        Unlike _validate_proxies this is NON-destructive: dead
        proxies are reported, never dropped from proxy_list and
        never marked failed — a re-check must not end a run's pool
        because one probe was slow. Each entry is probed with the
        same _probe_proxy (GET the existing neutral test endpoint)
        after scheme detection for scheme-less entries (once per
        endpoint, like pre-flight); the explicit-scheme mislabel
        fallback is NOT applied here — a re-check reports health,
        it does not rewrite configs. Results are recorded in
        ProxyManager.proxy_health and logged once per entry as
        masked-proxy + status (never raw detail). Entries sharing
        one endpoint are probed sequentially (same rotating-provider
        reason as pre-flight); different endpoints run up to 3 at a
        time. Returns [(masked_proxy, status), ...] in input order.
        Callers: the GUI "Check proxy health" button (pool) and
        recheck_assigned_proxies (per-profile), plus W5's task loop
        for the periodic re-check.
        """
        proxy_manager = self.browser_manager.proxy_manager
        if not self.browser_manager.playwright:
            self.emit_log('✗ Cannot re-check proxies: Playwright is not initialised.', 'ERROR')
            return []
        configs = [p for p in (proxy_configs or []) if isinstance(p, dict)]
        if not configs:
            return []

        # Scheme detection once per unique scheme-less server.
        unknown_by_server: Dict[str, List[Dict[str, str]]] = {}
        for proxy_config in configs:
            if proxy_config.get('detected_scheme') == 'unknown':
                unknown_by_server.setdefault(
                    proxy_config.get('server', ''), []).append(proxy_config)
        if unknown_by_server:
            async def _detect_one(entries):
                scheme, _failures = await self._detect_proxy_scheme(entries[0])
                if scheme is not None:
                    for proxy_config in entries:
                        proxy_config['server'] = (
                            f"{scheme}://{proxy_config.get('server', '')}")
                        proxy_config.pop('detected_scheme', None)
            try:
                await asyncio.wait_for(
                    asyncio.gather(*[_detect_one(entries)
                                     for entries in unknown_by_server.values()]),
                    timeout=300,
                )
            except asyncio.TimeoutError:
                self.emit_log('✗ Proxy health re-check timed out during proxy-type detection (300 s).', 'ERROR')
                return []

        check_by_endpoint: Dict[str, List[Dict[str, str]]] = {}
        for proxy_config in configs:
            server = proxy_config.get('server', '')
            endpoint = server.split('://', 1)[-1] if '://' in server else server
            check_by_endpoint.setdefault(endpoint, []).append(proxy_config)

        async def _probe_one(proxy_config):
            ok, detail = await self._probe_proxy(proxy_config)
            reason = '' if ok else self._proxy_failure_reason(detail)
            status = ProxyManager.classify_proxy_status(ok, detail)
            proxy_manager.record_proxy_health(proxy_config, status, reason)
            masked = proxy_manager.mask_proxy_for_logging(proxy_config)
            return proxy_manager.proxy_identity(proxy_config), masked, status, reason

        async def _probe_group(entries):
            group = []
            for proxy_config in entries:
                group.append(await _probe_one(proxy_config))
            return group

        check_sem = asyncio.Semaphore(3)

        async def _bounded_group(entries):
            async with check_sem:
                return await _probe_group(entries)

        try:
            grouped = await asyncio.wait_for(
                asyncio.gather(*[_bounded_group(entries)
                                 for entries in check_by_endpoint.values()]),
                timeout=300,
            )
        except asyncio.TimeoutError:
            self.emit_log('✗ Proxy health re-check timed out while testing proxies (300 s).', 'ERROR')
            return []
        results = [item for group in grouped for item in group]
        for _identity, masked, status, reason in results:
            if status == 'Connected':
                self.emit_log(f'✓ Proxy health: {masked} — Connected')
            else:
                self.emit_log(
                    f'✗ Proxy health: {masked} — {status}'
                    + (f' ({reason})' if reason else ''), 'ERROR')
        # Preserve input order (grouping above reorders by endpoint).
        # Keyed by identity, not by masked label: two entries can
        # share a masked label (same endpoint, different session
        # credentials) but never an identity.
        by_identity = {identity: (masked, status)
                       for identity, masked, status, _r in results}
        ordered = []
        for proxy_config in configs:
            identity = proxy_manager.proxy_identity(proxy_config)
            masked, status = by_identity.get(
                identity,
                (proxy_manager.mask_proxy_for_logging(proxy_config),
                 'Unknown'))
            ordered.append((masked, status))
        return ordered

    async def recheck_pool_proxies(self) -> List[Tuple[str, str]]:
        """Re-check every proxy currently in the pool (non-destructive)."""
        proxy_manager = self.browser_manager.proxy_manager
        return await self.recheck_proxies(list(proxy_manager.proxy_list))

    async def recheck_assigned_proxies(self, profiles) -> List[Tuple[str, str]]:
        """Re-check the assigned proxy of each given profile.

        profiles is a list of W2 profile dicts. A profile with no
        assignment is skipped; an INVALID assignment is reported as
        ('<profile name>', 'Invalid Proxy') and logged as an ERROR
        with the reason — never silently skipped, never probed (an
        invalid config has nothing to probe). Returns
        [(profile_name_or_masked_proxy, status), ...].
        """
        proxy_manager = self.browser_manager.proxy_manager
        profiles = profiles or []
        assigned: List[Dict[str, str]] = []
        outcome: List[Tuple[str, str]] = []
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            name = str(profile.get('name') or 'unnamed profile')
            assigned_proxy, error = ProxyManager.resolve_profile_proxy(profile)
            if error is not None:
                proxy_manager.last_profile_proxy_error = error
                self.emit_log(
                    f'✗ Proxy health: profile {name} — Invalid Proxy '
                    f'({error})', 'ERROR')
                outcome.append((name, 'Invalid Proxy'))
            elif assigned_proxy is not None:
                assigned.append(assigned_proxy)
        if assigned:
            probed = await self.recheck_proxies(assigned)
            outcome.extend(probed)
        return outcome

    def get_profile_proxy_status(self, profile) -> str:
        """Current health status of a profile's assigned proxy.

        'Invalid Proxy' when the assignment itself is invalid
        (never silently treated as healthy), 'Unknown' when the
        assignment is valid but was never probed, else the last
        recorded status. Pure — no probing, no logging.
        """
        assigned, error = ProxyManager.resolve_profile_proxy(profile)
        if error is not None:
            return 'Invalid Proxy'
        if assigned is None:
            return 'Unknown'
        return self.browser_manager.proxy_manager.get_proxy_health(
            assigned).get('status', 'Unknown')

    # D1 (spec §6/§7): the replacement cap below now applies in ALL
    # modes, not only with proxies disabled (the old R18 rule respawned
    # WITHOUT a cap while proxies remained). That was safe for the
    # normal case — an in-loop slot cycles the proxy list itself and
    # only exits on proxy exhaustion / Stop — so a slot that exits
    # with reason 'failures' while proxies remain is a task-level
    # crash (an exception escaping the slot coroutine), and an
    # uncapped respawn of a deterministically crashing slot is an
    # infinite loop. 100 respawns per slot still bounds that crash
    # while leaving proxy-cycling behaviour untouched (those slots
    # never exit the coroutine, so they never consume a replacement).
    MAX_SLOT_REPLACEMENTS = 100

    # D1 (spec §7): slot/browser retry policy. Same-proxy retries are
    # capped (default 3, GUI spinbox 'Max retries per proxy', config
    # key max_same_proxy_retries, 0 = never retry the same proxy);
    # consecutive failures stop a slot (default 5, config key
    # max_consecutive_failures); backoff is exponential with a hard
    # maximum delay cap (2s doubling: 2, 4, 8, 16, capped at 30s).
    MAX_SAME_PROXY_RETRIES = 3
    MAX_CONSECUTIVE_FAILURES = 5
    SLOT_BACKOFF_BASE_S = 2
    SLOT_BACKOFF_MAX_S = 30
    # D1 (spec §6): a slot that dies faster than this after spawning
    # is a rapid/crash failure — its replacement is delayed by the
    # backoff below, which also gives the previous browser time to
    # finish shutting down. How long a respawn waits, at most, for a
    # dead slot's previous context to close before it may launch.
    SLOT_RAPID_FAILURE_S = 5.0
    SLOT_SHUTDOWN_WAIT_S = 5.0

    @staticmethod
    def _slot_backoff_seconds(failures: int) -> int:
        """Exponential backoff for one slot (spec §7): 2s doubling,
        capped at SLOT_BACKOFF_MAX_S, so a fast-failing slot can never
        spin up browsers in a tight loop. 0 failures = no backoff."""
        if failures <= 0:
            return 0
        return min(
            AutomationWorker.SLOT_BACKOFF_MAX_S,
            AutomationWorker.SLOT_BACKOFF_BASE_S * (2 ** (failures - 1)),
        )

    def _max_same_proxy_retries(self) -> int:
        """Configured max same-proxy retries per slot (default 3)."""
        try:
            value = int(self.config.get(
                'max_same_proxy_retries', self.MAX_SAME_PROXY_RETRIES))
        except (TypeError, ValueError):
            value = self.MAX_SAME_PROXY_RETRIES
        return max(0, min(10, value))

    def _max_consecutive_failures(self) -> int:
        """Configured consecutive-failure threshold per slot (default 5)."""
        try:
            value = int(self.config.get(
                'max_consecutive_failures', self.MAX_CONSECUTIVE_FAILURES))
        except (TypeError, ValueError):
            value = self.MAX_CONSECUTIVE_FAILURES
        return max(1, min(20, value))

    def _classify_slot_failure(self, error: Optional[Exception]) -> str:
        """Short, safe reason for one slot failure (spec §7: a clear
        failure reason logged per attempt).

        Driver death is checked first, via #183's
        BrowserManager._is_driver_dead_error: it is neither a proxy
        failure nor a profile failure, and the slot branches on it
        before anything else. Proxy-class errors use the shared probe
        classifier (fixed phrases only — the raw detail is never
        logged, it may contain a proxy URL with credentials). That is
        safe here: when _is_proxy_error is True the text contains
        'proxy' or 'net::err', so the classifier always hits a
        fixed-phrase branch and its raw-detail fallback is
        unreachable. Anything else gets a coarse class, never the raw
        exception text.
        """
        if error is None:
            return 'no error recorded'
        if _is_closed_target_error(error):
            return 'browser closed by user'
        if self.browser_manager._is_driver_dead_error(error):
            return 'Playwright driver died'
        if AutomationWorker._is_proxy_error(error):
            return AutomationWorker._proxy_failure_reason(str(error))
        return 'browser/profile error (' + type(error).__name__ + ')'

    def _note_same_proxy_failure(
        self, slot_num: int, proxy_server: str, reason_class: str,
    ) -> bool:
        """Record one failure of (proxy, reason) for a slot.

        Returns True when the SAME proxy has now failed with the SAME
        reason more than max_same_proxy_retries times in a row — the
        caller must rotate to the next proxy instead of retrying this
        one (spec §7: skip permanently unavailable proxies). A
        different proxy or a different reason restarts the count. The
        server string is kept in memory only and never logged.
        """
        key = (proxy_server or '', reason_class or '')
        prev_server, prev_reason, count = self._slot_same_proxy_failure.get(
            slot_num, ('', '', 0))
        count = count + 1 if (prev_server, prev_reason) == key else 1
        self._slot_same_proxy_failure[slot_num] = (key[0], key[1], count)
        return count > self._max_same_proxy_retries()

    def _reset_same_proxy_failure(self, slot_num: int) -> None:
        """Forget a slot's identical-failure count (fresh proxy, success)."""
        self._slot_same_proxy_failure.pop(slot_num, None)

    def _same_proxy_retry_allowed(
        self, slot_num: int, proxy_server: str, reason_class: str,
    ) -> bool:
        """True when this slot may retry the SAME proxy once more
        (spec §7): allowed only below the configured retry cap and
        only while the identical-failure threshold has not been hit.
        Call exactly once per failure — it records the failure."""
        if self._max_same_proxy_retries() <= 0:
            return False
        return not self._note_same_proxy_failure(
            slot_num, proxy_server, reason_class)

    def _set_slot_state(self, slot_num: int, state: str) -> None:
        """Record one slot's concurrency state (spec §6). Lock-guarded:
        stop() writes from the GUI thread while the pool writes from
        the worker loop thread."""
        try:
            with self._slot_state_lock:
                self._slot_states[int(slot_num)] = state
        except (TypeError, ValueError):
            pass

    def _mark_all_slots_stopping(self) -> None:
        """Mark every known slot 'stopping' (called by stop())."""
        try:
            with self._slot_state_lock:
                slot_nums = list(self._slot_states)
            for slot_num in slot_nums:
                self._set_slot_state(slot_num, 'stopping')
        except Exception:
            pass

    def _slot_counts(self, requested: int) -> Dict[str, int]:
        """Accurate slot counts (spec §6): requested vs live states."""
        try:
            with self._slot_state_lock:
                states = list(self._slot_states.values())
        except Exception:
            states = []
        counts = {
            'requested': int(requested), 'active': 0, 'launching': 0,
            'failed': 0, 'stopping': 0, 'idle': 0,
        }
        for state in states:
            if state in counts:
                counts[state] += 1
        return counts

    def _emit_slot_status(self, requested: int) -> None:
        """Log the live slot counts (spec §6 example)."""
        counts = self._slot_counts(requested)
        self.emit_log(
            f"📊 Slots — Requested: {counts['requested']} | "
            f"Active: {counts['active']} | "
            f"Launching: {counts['launching']} | "
            f"Failed: {counts['failed']} | "
            f"Stopping: {counts['stopping']}"
        )

    async def _await_slot_shutdown(self, slot_num: int) -> bool:
        """Wait for a dead slot's previous browser to finish shutting
        down before a replacement may launch (spec §6: never launch a
        replacement while the previous instance is still shutting
        down).

        The slot's live context is registered in _slot_contexts by
        both modes and popped by their finally blocks only after the
        close returns — so an entry still present after the slot task
        ended means the previous instance has not shut down yet. Its
        close is awaited here, bounded by SLOT_SHUTDOWN_WAIT_S.
        Returns True when the slot is clear to respawn. False only
        when the close is still running after the wait (shutdown did
        not complete — the pool skips that respawn round rather than
        opening a second browser for the slot). Any other close error
        means the context is already dead/closed, so the slot is
        clear; a leftover window is swept by the run-end force-close
        and orphan sweep. The stale entry is popped either way so it
        can never block a later respawn.
        """
        entry = self._slot_contexts.get(slot_num)
        if entry is None:
            return True
        context = entry[0]
        try:
            await asyncio.wait_for(
                context.close(), timeout=self.SLOT_SHUTDOWN_WAIT_S)
        except asyncio.TimeoutError:
            self.emit_log(
                f'[Browser {slot_num}] Previous browser is still '
                f'shutting down after {self.SLOT_SHUTDOWN_WAIT_S:.0f}s — '
                'replacement skipped this round (no second browser '
                'for this slot)',
                'WARNING',
            )
            return False
        except Exception as exc:
            self.emit_log(
                f'[Browser {slot_num}] Previous browser close did not '
                f'confirm cleanly ({type(exc).__name__}) — treating the '
                'slot as shut down; any leftover window is swept at '
                'run end',
                'DEBUG',
            )
        finally:
            self._slot_contexts.pop(slot_num, None)
        return True

    # Sweep B8: overall budget for one search visit (seconds).
    SEARCH_VISIT_TIMEOUT_S = 300

    async def _create_context_for_slot(self, slot_num, **kwargs):
        """Launch one browser context for a slot, guarded against duplicates.

        Stability §2: a slot must never have two context launches in
        flight at once — a retry racing the original launch used to
        open two windows for one slot. The guard is per-slot, so
        concurrent slots still launch in parallel, and a sequential
        retry after a failed launch is unaffected (the guard is
        released in the finally). Returns None on a duplicate launch
        request, exactly like a failed launch, so callers handle it
        with their existing ``if not context`` path.
        """
        if slot_num in self._launch_in_flight:
            self.emit_log(
                f'[Browser {slot_num}] Launch already in progress — '
                'ignoring duplicate launch request',
                'WARNING',
            )
            return None
        self._launch_in_flight.add(slot_num)
        try:
            return await self.browser_manager.create_context(**kwargs)
        finally:
            self._launch_in_flight.discard(slot_num)

    async def _run_slot_pool(self, make_slot, num_concurrent: int) -> None:
        """Run exactly N browser slots, respawning failed ones.

        ``make_slot(slot_num)`` returns the coroutine for one slot
        (slot numbers are 1-based and stable across respawns). A slot
        that dies on repeated failures is respawned so the open count
        stays at N when recovery is possible — but replacements are
        CAPPED at MAX_SLOT_REPLACEMENTS per slot in every mode (D1,
        spec §6: no unlimited replacement browsers). That is safe
        because an in-loop slot cycles the proxy list itself and only
        exits on proxy exhaustion / Stop; a slot that exits with
        reason 'failures' while proxies remain is a task-level crash,
        and an uncapped respawn of a deterministically crashing slot
        is an infinite loop. A replacement is also never launched
        while the previous instance is still shutting down (the pool
        awaits the dead slot's context close first), and a slot that
        dies within SLOT_RAPID_FAILURE_S of spawning waits out a
        backoff before its replacement launches, so a crashing slot
        cannot spin. A slot that stops because proxies ran out is NOT
        respawned (there is nothing to run with), and a slot that
        stops because the user pressed Stop is not respawned either.
        A slot that reports reason 'failed' (F3: an RPA slot that
        stopped on repeated failures of the same script) is likewise
        terminal — respawning it would only re-run the same failing
        script. Each slot owns exactly one browser at a time (per-slot
        state: idle / launching / active / failed / stopping), so the
        live count can never exceed the requested number. After the
        first wave opens, the REAL open-window count is logged against
        the requested number — never silently under or over.
        """
        try:
            requested = max(1, int(num_concurrent))
        except (TypeError, ValueError):
            requested = 1
        tasks: dict = {}
        replacements: dict = {}
        # D1 (spec §6): spawn time per slot, for the rapid-failure
        # backoff; rapid-death count per slot, sizing that backoff.
        spawned_at: dict = {}
        rapid_failures: dict = {}
        # D1 (spec §6): a fresh run starts with fresh slot state —
        # stale states / identical-failure counts from a previous run
        # must never leak into this one.
        with self._slot_state_lock:
            self._slot_states.clear()
        self._slot_same_proxy_failure.clear()

        def _spawn(slot_num: int) -> None:
            # D1 (spec §6): creating the task must never take down
            # the pool (and with it every other slot) — a slot that
            # cannot even be created is marked failed and logged.
            try:
                task = asyncio.create_task(make_slot(slot_num))
            except Exception as exc:
                self._set_slot_state(slot_num, 'failed')
                self.emit_log(
                    f'[Browser {slot_num}] Slot could not be created: {exc}',
                    'ERROR',
                )
                return
            tasks[task] = slot_num
            spawned_at[slot_num] = time.monotonic()
            self._set_slot_state(slot_num, 'launching')
            self.active_tasks.append(task)

        for slot_num in range(1, requested + 1):
            _spawn(slot_num)
        self.emit_log(f'✓ Created {len(tasks)} browser slots (requested {requested})')
        self.emit_log(f'Requested QA browser slots: {requested}')
        self._emit_progress(0)  # Sweep L4: progress starts at 0/total

        # Let the first wave open (interruptible so an instant Stop is
        # not delayed), then report the REAL open-window count.
        for _ in range(10):
            if not self.running:
                break
            # Sweep L2: break as soon as the first wave is fully open
            # instead of always waiting the full 5 s.
            if len(self.browser_manager.active_contexts) >= requested:
                break
            await asyncio.sleep(0.5)
        opened = len(self.browser_manager.active_contexts)
        if opened != requested and self.running:
            # Round 20 (S6): staggered launches with slow proxy
            # geolocation (up to ~10 s per slot) can legitimately still
            # be starting at 5 s — re-check once after a further 5 s
            # instead of false-alarming on the one-shot count.
            for _ in range(10):
                if not self.running:
                    break
                # Sweep L2: same early break on the re-check.
                if len(self.browser_manager.active_contexts) >= requested:
                    break
                await asyncio.sleep(0.5)
            opened = len(self.browser_manager.active_contexts)
        if opened == requested:
            self.emit_log(f'📊 Browsers open: {opened}/{requested} (requested {requested})')
        else:
            self.emit_log(
                f'⚠ Browsers open: {opened}/{requested} requested — some slots are still '
                'starting or failed to open; see the slot logs above.',
                'WARNING',
            )
        self.emit_log(f'Active browser slots: {opened}')
        self._emit_slot_status(requested)

        # Round 20 (S6): periodic live-count audit, piggybacked on the
        # wait loop (no new thread/timer) — logs only, never respawns.
        last_audit = time.monotonic()
        while tasks and self.running:
            done, _pending = await asyncio.wait(
                set(tasks), return_when=asyncio.FIRST_COMPLETED, timeout=30
            )
            if time.monotonic() - last_audit >= 30:
                last_audit = time.monotonic()
                self.emit_log(
                    f'📊 Browsers open: {len(self.browser_manager.active_contexts)}/{requested}'
                )
                self._emit_slot_status(requested)
            for task in done:
                slot_num = tasks.pop(task)
                try:
                    self.active_tasks.remove(task)
                except ValueError:
                    pass
                try:
                    task_exc = task.exception()
                except asyncio.CancelledError:
                    task_exc = None
                if task_exc is not None:
                    self.emit_log(f'[Browser {slot_num}] Slot task ended with error: {task_exc}', 'ERROR')
                    self._set_slot_state(slot_num, 'failed')
                if not self.running:
                    self._set_slot_state(slot_num, 'stopping')
                    continue
                reason = self._slot_exit_reason.pop(slot_num, 'failures')
                # D1 (spec §6): the replacement cap applies in ALL
                # modes now (see MAX_SLOT_REPLACEMENTS) — a slot that
                # exits with 'failures' while proxies remain is a
                # task-level crash, and only the cap bounds it.
                capped_ok = replacements.get(slot_num, 0) < self.MAX_SLOT_REPLACEMENTS
                if reason == 'failures' and capped_ok:
                    # D1 (spec §6): never launch a replacement while
                    # the previous instance is still shutting down —
                    # the gate awaits the dead slot's context close
                    # (bounded); a skipped round parks the slot
                    # instead of opening a second browser for it.
                    if not await self._await_slot_shutdown(slot_num):
                        self._set_slot_state(slot_num, 'failed')
                        continue
                    # D1 (spec §6): a slot that died almost as soon
                    # as it spawned is crashing, not working — delay
                    # its replacement by the backoff (interruptible
                    # by Stop) instead of respawning in a tight loop.
                    lifetime = time.monotonic() - spawned_at.get(
                        slot_num, time.monotonic())
                    if lifetime < self.SLOT_RAPID_FAILURE_S:
                        rapid_failures[slot_num] = rapid_failures.get(slot_num, 0) + 1
                        respawn_backoff = self._slot_backoff_seconds(
                            rapid_failures[slot_num])
                        self.emit_log(
                            f'[Browser {slot_num}] Slot died after '
                            f'{lifetime:.1f}s — delaying replacement '
                            f'{respawn_backoff}s (rapid failure '
                            f'{rapid_failures[slot_num]})…',
                            'WARNING',
                        )
                        _deadline = time.monotonic() + respawn_backoff
                        while self.running and time.monotonic() < _deadline:
                            await asyncio.sleep(
                                min(0.25, _deadline - time.monotonic()))
                        if not self.running:
                            self._set_slot_state(slot_num, 'stopping')
                            continue
                    else:
                        rapid_failures[slot_num] = 0
                    replacements[slot_num] = replacements.get(slot_num, 0) + 1
                    self.emit_log(
                        f'[Browser {slot_num}] ⟳ Respawning slot after repeated failures '
                        f'(replacement {replacements[slot_num]}/{self.MAX_SLOT_REPLACEMENTS})…'
                    )
                    _spawn(slot_num)
                    self.emit_log(f'Threads: {len(tasks)}/{requested} maintained')
                elif reason == 'failures':
                    self.emit_log(
                        f'[Browser {slot_num}] ⛔ Slot stopped permanently after repeated failures — '
                        f'running with fewer than {requested} browsers.',
                        'ERROR',
                    )
                    self._set_slot_state(slot_num, 'failed')
                    # Round 20 (S2): the survivors keep their old cells
                    # unless re-tiled — close the hole they leave behind.
                    # D1 (spec §6): a re-tile failure must never take
                    # down the pool (and every surviving slot with it).
                    try:
                        await self.retile_live_windows()
                    except Exception as exc:
                        self.emit_log(
                            f'[Browser {slot_num}] Re-tile after slot exit failed '
                            f'(other slots unaffected): {exc}',
                            'WARNING',
                        )
                elif reason == 'failed':
                    # F3: an RPA slot that stopped on repeated failures
                    # of the same script — respawning would only re-run
                    # that script. Terminal, like 'proxies' (re-tile
                    # the hole it leaves), never respawned.
                    self.emit_log(
                        f'[Browser {slot_num}] ⛔ Slot stopped permanently after repeated failures — '
                        'the script keeps failing; fix the script and Start again.',
                        'ERROR',
                    )
                    self._set_slot_state(slot_num, 'failed')
                    try:
                        await self.retile_live_windows()
                    except Exception as exc:
                        self.emit_log(
                            f'[Browser {slot_num}] Re-tile after slot exit failed '
                            f'(other slots unaffected): {exc}',
                            'WARNING',
                        )
                elif reason == 'proxies':
                    # Round 20 (S2): proxy exhaustion also leaves a hole
                    # (the run is effectively over, but the windows left
                    # on screen should still follow the live count).
                    self._set_slot_state(slot_num, 'idle')
                    try:
                        await self.retile_live_windows()
                    except Exception as exc:
                        self.emit_log(
                            f'[Browser {slot_num}] Re-tile after slot exit failed '
                            f'(other slots unaffected): {exc}',
                            'WARNING',
                        )
                elif reason == 'quit':
                    # H1: quitBrowser ended the run — the slot is done,
                    # not failed; no respawn, no re-tile.
                    self._set_slot_state(slot_num, 'idle')
                # 'stopped': no respawn, no re-tile (the run is ending).
                self._emit_slot_status(requested)
        if tasks:
            # Sweep B12: never wait unboundedly for the slowest slot —
            # cap the drain at 10 s, then cancel-and-abandon so
            # finished_signal is not delayed until a slot ends naturally.
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
            except asyncio.TimeoutError:
                still = [t for t in tasks if not t.done()]
                for task in still:
                    task.cancel()
                    self._set_slot_state(tasks[task], 'stopping')
                self.emit_log(
                    f'⚠ Slot pool: {len(still)} slot(s) still running after 10 s — abandoning them so the run can finish',
                    'WARNING',
                )
        # Round 20 (S2): the run is over — drop the re-tile map so no
        # stale (closed) context is ever re-tiled by a later run.
        self._slot_contexts.clear()
        # D1 (spec §6): final slot counts for the run, then drop the
        # per-slot identical-failure counts (the final slot states
        # stay readable until the next run resets them).
        self._emit_slot_status(requested)
        self._slot_same_proxy_failure.clear()

    def _get_concurrent_worker_count(self) -> int:
        """Resolve configured concurrent worker count safely."""
        raw_count = self.config.get('number_of_browsers', self.config.get('concurrent', 1))
        try:
            worker_count = int(raw_count)
        except (TypeError, ValueError):
            worker_count = 1
        return max(1, worker_count)

    def _is_smart_tiling_enabled(self) -> bool:
        """Check whether smart compact tiling is enabled.

        Reads `enable_smart_tiling` first and falls back to legacy
        `auto_grid_layout` for backward compatibility.
        """
        return bool(
            self.config.get(
                'enable_smart_tiling',
                self.config.get('auto_grid_layout', ENABLE_SMART_TILING_DEFAULT),
            )
        )

    def _get_grid_window_bounds(
        self, worker_index: int, worker_count: int, device: Optional[str] = None,
        devices: Optional[list] = None,
    ) -> Dict[str, int]:
        """Window bounds for a worker slot — grid cell or genuine device size.

        Grid View ON: the per-device grid cell from
        _get_window_bounds_for_worker (phone tall, tablet/desktop wide).
        Grid View OFF: the device's genuine window size, fit-scaled to
        the screen and cascaded (+40 px per worker) so windows never
        sit exactly on top of each other. Never None anymore: the OS
        window is always sized explicitly (Round 13) — the old
        "launch at default size" path left every window at Chromium's
        ~800x600 fresh-profile default, so mobile, tablet and desktop
        all looked square.
        """
        if self._is_smart_tiling_enabled():
            return self._get_window_bounds_for_worker(
                worker_index, worker_count, device, devices=devices
            )
        try:
            width, height = device_window_size(device or 'desktop')
        except (ValueError, TypeError, AttributeError):
            width, height = 1366, 768
        screen_width, screen_height = self._get_screen_dimensions()
        margin = self._get_grid_margin()
        fit = min(
            1.0,
            (screen_width - 2 * margin) / max(1, width),
            (screen_height - 2 * margin) / max(1, height),
        )
        width = max(MIN_COMPACT_WINDOW_DIMENSION, int(width * fit))
        height = max(MIN_COMPACT_WINDOW_DIMENSION, int(height * fit))
        # Round 20 (S3): two-dimensional cascade — the old `% 8` wrap
        # put workers 9+ exactly on top of workers 1+ (same x AND y).
        try:
            slot_index = max(0, int(worker_index) - 1)
        except (TypeError, ValueError):
            slot_index = 0
        slot_x = slot_index % 8
        slot_y = slot_index // 8
        max_y = max(margin, screen_height - height - margin)
        rows_that_fit = max(1, (max_y - margin) // 40 + 1)
        if slot_index >= 8 * rows_that_fit:
            # B8: once every cascade row clamps to max_y, further
            # workers land exactly on top of earlier ones (the bug S3
            # fixed, returning through the clamp). Above that threshold
            # fall back to the grid packer, which tiles distinct cells
            # at any count (B2 re-fit keeps them on-screen).
            return self._get_window_bounds_for_worker(
                worker_index, worker_count, device, devices=devices
            )
        x = min(margin + 40 * slot_x, max(margin, screen_width - width - margin))
        y = min(margin + 40 * slot_y, max(margin, screen_height - height - margin))
        return {
            'x': x,
            'y': y,
            'width': width,
            'height': height,
            'row': slot_y,
            'col': slot_x,
            'rows': 1,
            'cols': 1,
        }

    def _get_compact_window_dimensions(self) -> Tuple[int, int]:
        """Resolve compact browser window dimensions with safe minimums."""
        raw_width = self.config.get('compact_window_width', COMPACT_WINDOW_WIDTH_DEFAULT)
        raw_height = self.config.get('compact_window_height', COMPACT_WINDOW_HEIGHT_DEFAULT)
        try:
            width = int(raw_width)
        except (TypeError, ValueError):
            width = COMPACT_WINDOW_WIDTH_DEFAULT
        try:
            height = int(raw_height)
        except (TypeError, ValueError):
            height = COMPACT_WINDOW_HEIGHT_DEFAULT
        return (
            max(MIN_COMPACT_WINDOW_DIMENSION, width),
            max(MIN_COMPACT_WINDOW_DIMENSION, height),
        )

    def _get_window_spacing(self) -> int:
        """Resolve spacing between compact windows."""
        raw_spacing = self.config.get('window_spacing', WINDOW_SPACING_DEFAULT)
        try:
            spacing = int(raw_spacing)
        except (TypeError, ValueError):
            spacing = WINDOW_SPACING_DEFAULT
        return max(0, spacing)

    def _is_auto_zoom_enabled(self) -> bool:
        """Check whether automatic zoom-by-worker-count is enabled."""
        return bool(self.config.get('auto_zoom', AUTO_ZOOM_DEFAULT))

    def _get_screen_dimensions(self) -> Tuple[int, int]:
        """Get available screen dimensions for browser grid layout."""
        app = QApplication.instance()
        if app:
            screen = app.primaryScreen()
            if screen:
                geometry = screen.availableGeometry()
                width = max(1, geometry.width())
                height = max(1, geometry.height())
                return width, height
        return 1920, 1080

    def _get_grid_margin(self) -> int:
        """Resolve the outer margin (px) between the grid and screen edges."""
        raw_margin = self.config.get('grid_margin', GRID_MARGIN_DEFAULT)
        try:
            margin = int(raw_margin)
        except (TypeError, ValueError):
            margin = GRID_MARGIN_DEFAULT
        return max(0, margin)

    def _grid_devices_for_run(self, worker_count: int) -> list:
        """Device key per worker slot for grid packing.

        Rotates over the devices selected for this run (config
        'platforms', e.g. ['desktop', 'android', 'tablet']) so each
        column/row is sized for the devices actually in it. A worker
        whose launched device differs (multi-tab picks at random) still
        gets its own aspect, fit-scaled into its cell — never stretched
        and never overlapping.
        """
        count = max(1, worker_count)
        selected = self.config.get('platforms') or ['desktop']
        if isinstance(selected, str):
            selected = [selected]
        devices = []
        for key in selected:
            try:
                devices.append(get_device_profile(str(key)).key)
            except (ValueError, TypeError, AttributeError):
                continue
        if not devices:
            devices = ['desktop']
        return [devices[i % len(devices)] for i in range(count)]

    def _calculate_grid_layout(
        self, worker_count: int, devices: Optional[list] = None
    ) -> Tuple[int, int, list, list, float]:
        """Aspect-aware grid packing for per-device windows.

        Tries the balanced grid and a single row, each in the top
        GRID_AREA_HEIGHT_FRACTION of the screen and in the full-height
        area, and keeps the candidate with the least downscale (closest
        to 1.0 — windows never scale UP beyond their genuine device
        size). Column widths are the widest device in that column, row
        heights the tallest device in that row — so a phone cell stays
        tall and a desktop cell stays wide. Returns (cols, rows,
        col_widths, row_heights, scale) with widths/heights already
        scaled to fit the area. Windows never overlap: cells tile the
        area exactly — at very high counts the 120 px floor is
        re-fit below itself (B2) so the grid still fits the area.
        """
        count = max(1, worker_count)
        devices = list(devices) if devices else self._grid_devices_for_run(count)
        while len(devices) < count:
            devices.append(devices[-1] if devices else 'desktop')
        natural = []
        for d in devices:
            try:
                natural.append(device_window_size(d))
            except (ValueError, TypeError, AttributeError):
                natural.append((1366, 768))
        screen_width, screen_height = self._get_screen_dimensions()
        spacing = self._get_window_spacing()
        margin = self._get_grid_margin()
        area_width = max(1, screen_width - 2 * margin)

        def _pack(cols: int, rows: int, area_height: int):
            col_widths = [0] * cols
            row_heights = [0] * rows
            for idx, (w, h) in enumerate(natural):
                r, c = divmod(idx, cols)
                col_widths[c] = max(col_widths[c], w)
                row_heights[r] = max(row_heights[r], h)
            total_w = sum(col_widths) + (cols - 1) * spacing
            total_h = sum(row_heights) + (rows - 1) * spacing
            scale = min(1.0, area_width / max(1, total_w), area_height / max(1, total_h))
            return scale, col_widths, row_heights

        top_height = max(1, int(screen_height * GRID_AREA_HEIGHT_FRACTION))
        full_height = max(1, screen_height - 2 * margin)
        cols_bal = max(1, math.ceil(math.sqrt(count)))
        rows_bal = max(1, math.ceil(count / cols_bal))
        candidates = [
            (cols_bal, rows_bal, top_height),
            (count, 1, top_height),
            (cols_bal, rows_bal, full_height),
            (count, 1, full_height),
        ]
        best = None
        for cols, rows, area_height in candidates:
            scale, col_widths, row_heights = _pack(cols, rows, area_height)
            # Least downscale wins; on a tie prefer the top area (the
            # desktop stays visible below the grid), then the balanced
            # grid over the single row.
            key = (scale, 1 if area_height == top_height else 0, 1 if cols == cols_bal else 0)
            if best is None or key > best[0]:
                best = (key, cols, rows, col_widths, row_heights, scale, area_height)
        _key, cols, rows, col_widths, row_heights, scale, area_height = best
        if scale < 0.5:
            self.emit_log(
                f'⚠ Grid windows scaled to {scale:.2f} — {count} mixed-device '
                'windows do not fit the screen at readable size',
                'WARNING',
            )
        scaled_cols = [max(MIN_COMPACT_WINDOW_DIMENSION, int(w * scale)) for w in col_widths]
        scaled_rows = [max(MIN_COMPACT_WINDOW_DIMENSION, int(h * scale)) for h in row_heights]
        # B2: once the true scale drops low, the 120 px floor dominates
        # and the floored grid stops shrinking — at N ≈ 81 (9x9) the
        # total height already exceeds the screen, so bottom rows land
        # entirely off-screen. Re-fit below the floor so the grid still
        # fits its area, and warn that it is no longer readable size.
        total_w = sum(scaled_cols) + (cols - 1) * spacing
        total_h = sum(scaled_rows) + (rows - 1) * spacing
        if total_w > area_width or total_h > area_height:
            refit = min(area_width / max(1, total_w), area_height / max(1, total_h))
            scaled_cols = [max(1, int(w * refit)) for w in scaled_cols]
            scaled_rows = [max(1, int(h * refit)) for h in scaled_rows]
            self.emit_log(
                f'⚠ Grid of {count} windows cannot fit the screen at readable '
                f'size — cells shrunk below {MIN_COMPACT_WINDOW_DIMENSION} px '
                f'to {min(scaled_cols)}x{min(scaled_rows)} px to stay on-screen',
                'WARNING',
            )
        return cols, rows, scaled_cols, scaled_rows, scale

    def _get_window_bounds_for_worker(
        self, worker_index: int, worker_count: int, device: Optional[str] = None,
        devices: Optional[list] = None,
    ) -> Dict[str, int]:
        """Window bounds for a worker slot in an aspect-aware grid.

        Each worker keeps its own device's aspect (phone tall, tablet
        and desktop wide). Slots fill row by row, top-left to
        bottom-right, inside the margin-inset area; the grid is centred
        horizontally when narrower than the area. A worker whose actual
        device is wider/taller than its cell is fit-scaled into the
        cell (aspect kept, never overlapping). `devices` overrides the
        config rotation (B3: re-tiling passes the live slots' actual
        devices so a survivor is never packed into a wrong-size cell).
        """
        count = max(1, worker_count)
        devices = list(devices) if devices else self._grid_devices_for_run(count)
        cols, rows, col_widths, row_heights, scale = self._calculate_grid_layout(count, devices)
        spacing = self._get_window_spacing()
        margin = self._get_grid_margin()
        screen_width, screen_height = self._get_screen_dimensions()
        try:
            safe_worker_index = max(1, int(worker_index))
        except (TypeError, ValueError):
            safe_worker_index = 1
        slot_index = safe_worker_index - 1
        row = slot_index // cols
        col = slot_index % cols
        # This worker's own device size, scaled by the grid factor,
        # then fit-scaled into its cell if the actual device is bigger
        # than the cell (e.g. a desktop launched in a phone-sized slot).
        try:
            nat_w, nat_h = device_window_size(device or 'desktop')
        except (ValueError, TypeError, AttributeError):
            nat_w, nat_h = 1366, 768
        width = max(MIN_COMPACT_WINDOW_DIMENSION, int(nat_w * scale))
        height = max(MIN_COMPACT_WINDOW_DIMENSION, int(nat_h * scale))
        cell_w = col_widths[col]
        cell_h = row_heights[row]
        if width > cell_w:
            width = cell_w
            height = max(MIN_COMPACT_WINDOW_DIMENSION, int(width * nat_h / max(1, nat_w)))
        if height > cell_h:
            height = cell_h
            width = max(MIN_COMPACT_WINDOW_DIMENSION, int(height * nat_w / max(1, nat_h)))
        # Centre the grid horizontally; centre each window in its cell.
        grid_width = sum(col_widths) + (cols - 1) * spacing
        area_width = max(1, screen_width - 2 * margin)
        x_offset = margin + max(0, (area_width - grid_width) // 2)
        x = x_offset + sum(col_widths[:col]) + col * spacing + (cell_w - width) // 2
        y = margin + sum(row_heights[:row]) + row * spacing + (cell_h - height) // 2
        # B2: unlike the Grid-OFF branch, grid mode never clamped x/y —
        # at high N the bottom/right windows landed off-screen. Clamp
        # the top-left corner on-screen (the B2 re-fit normally keeps
        # the grid inside already; this is the backstop).
        x = max(margin, min(x, max(margin, screen_width - width - margin)))
        y = max(margin, min(y, max(margin, screen_height - height - margin)))
        return {
            'x': x,
            'y': y,
            'width': width,
            'height': height,
            'row': row,
            'col': col,
            'rows': rows,
            'cols': cols,
        }

    def _get_auto_zoom_factor(self, worker_count: int) -> float:
        """Return adaptive zoom factor based on active worker count."""
        count = max(1, worker_count)
        # Product requirement: 10 or more workers should use 30%.
        if count >= 10:
            return 0.30
        if count >= 8:
            return 0.40
        if count >= 6:
            return 0.50
        if count >= 4:
            return 0.67
        return 1.0

    async def apply_window_grid_layout_to_context(
        self,
        context: BrowserContext,
        worker_index: int,
        worker_count: Optional[int] = None,
        context_name: str = '',
        device: Optional[str] = None,
        force_position: bool = False,
        devices: Optional[list] = None,
    ):
        """Resize and position browser window to its per-device bounds.

        Uses the first existing page when present; creates one page only when
        the context has no pages yet. Windows never overlap — at high worker
        counts they shrink to fit the top portion of the screen.
        Grid View OFF: the launch args already sized Chromium/Orbita
        windows, so only the viewport is re-asserted here; Firefox takes
        no launch size, so it still gets the CDP resize (best-effort —
        its CDP call fails silently and is logged at DEBUG).
        """
        if not context:
            return

        resolved_count = worker_count if worker_count is not None else self._get_concurrent_worker_count()
        bounds = self._get_grid_window_bounds(worker_index, resolved_count, device, devices=devices)
        # B11: page acquisition used to sit outside the try below, so a
        # window closed between create_context and this call raised
        # TargetClosedError out of the launch path instead of failing
        # the profile cleanly. Acquire (and size) inside the try; a
        # closed context just skips the layout.
        try:
            page = context.pages[0] if context.pages else await context.new_page()
        except Exception as page_error:
            self.emit_log(f'Grid layout skipped (context closed): {page_error}', 'DEBUG')
            return

        try:
            await page.set_viewport_size({
                'width': bounds['width'],
                'height': bounds['height'],
            })
        except Exception as viewport_error:
            self.emit_log(f'Grid viewport apply skipped: {viewport_error}', 'DEBUG')

        # OS window: in grid mode every engine gets the CDP resize. With
        # Grid View OFF, Chromium/Orbita were already sized by the launch
        # args — only Firefox still needs this step. A re-tile
        # (force_position) moves the window in both modes.
        if not self._is_smart_tiling_enabled() and not force_position:
            if (getattr(context, '_humanex_engine', '') or '') != 'firefox':
                if context_name:
                    self.emit_log(
                        f'🧩 Window sized for {context_name}: '
                        f'{bounds["width"]}x{bounds["height"]} '
                        f'({device or "desktop"})'
                    )
                return

        try:
            # B4: every call used to open a fresh CDP session and never
            # detach it — one leaked session per launch and per re-tile
            # (plus one per zoom apply). Detach in a finally.
            cdp_session = await context.new_cdp_session(page)
            try:
                window_info = await cdp_session.send('Browser.getWindowForTarget')
                window_id = window_info.get('windowId')
                if window_id:
                    if sys.platform.startswith('win'):
                        try:
                            await cdp_session.send(
                                'Browser.setWindowBounds',
                                {
                                    'windowId': window_id,
                                    'bounds': {
                                        'windowState': 'maximized',
                                    },
                                },
                            )
                        except Exception as maximize_error:
                            self.emit_log(f'Grid pre-maximize skipped: {maximize_error}', 'DEBUG')
                    await cdp_session.send(
                        'Browser.setWindowBounds',
                        {
                            'windowId': window_id,
                            'bounds': {
                                'left': bounds['x'],
                                'top': bounds['y'],
                                'width': bounds['width'],
                                'height': bounds['height'],
                                'windowState': 'normal',
                            },
                        },
                    )
            finally:
                try:
                    await cdp_session.detach()
                except Exception:
                    pass
        except Exception as position_error:
            self.emit_log(f'Grid window position skipped: {position_error}', 'DEBUG')

        spacing = self._get_window_spacing()
        if context_name:
            if self._is_smart_tiling_enabled():
                self.emit_log(
                    f'🧩 Grid layout applied for {context_name}: '
                    f'row {bounds["row"]}, col {bounds["col"]} '
                    f'({bounds["cols"]}x{bounds["rows"]}), '
                    f'{bounds["width"]}x{bounds["height"]}, spacing {spacing}'
                )
            else:
                self.emit_log(
                    f'🧩 Window sized for {context_name}: '
                    f'{bounds["width"]}x{bounds["height"]} '
                    f'({device or "desktop"})'
                )

    async def retile_live_windows(self) -> None:
        """Re-tile surviving windows after a slot exits permanently (Round 20, S2).

        Recomputes the layout for the LIVE slots only (compacted to
        cells 0..M-1, each window keeping its own device's aspect) and
        moves each live window into its new cell. Called only on
        permanent slot exit — never on a transient respawn (the
        replacement re-uses its slot number and lands back in the same
        cell). Moving live windows mid-run is safe for automation (RPA
        clicks use element selectors, not screen coordinates) but
        visually jumpy — the user explicitly approved it (Round 20).
        Grid View OFF: re-asserts the cascade for the survivors.
        One corner case: a slot that is mid-relaunch when the re-tile
        runs is not in the live map yet, so it later lands in its
        original cell — the next permanent exit re-compacts.
        """
        live_slots = sorted(self._slot_contexts.keys())
        if not live_slots:
            return
        live_count = len(live_slots)
        # B3: pack for the SURVIVORS' actual devices, in compacted
        # order — re-deriving from the config rotation packed a
        # surviving tablet into a phone-sized cell after a desktop
        # died (same G1-class mismatch R18 §7a fixed at launch).
        live_devices = [self._slot_contexts[slot_num][1] for slot_num in live_slots]
        for compact_index, slot_num in enumerate(live_slots, start=1):
            context, device = self._slot_contexts[slot_num]
            try:
                await self.apply_window_grid_layout_to_context(
                    context,
                    compact_index,
                    live_count,
                    f'Browser {slot_num}',
                    device=device,
                    force_position=True,
                    devices=live_devices,
                )
            except Exception as retile_error:
                self.emit_log(f'🧩 Re-tile skipped for Browser {slot_num}: {retile_error}', 'DEBUG')
        self.emit_log(f'🧩 Re-tiled {live_count} live window(s) after a slot exited')

    def _should_apply_zoom(self) -> bool:
        """Zoom always applies: the "Zoom out level" combo IS the control.

        The "Automatic Chrome Zoom" checkbox was removed (Round 12) —
        there is no enable toggle anymore. 100% is effectively "no
        zoom-out" (factor 1.0). The worker-count auto-zoom override
        still wins when enabled (see _get_zoom_out_factor).
        """
        return True

    def _get_zoom_out_factor(self, worker_count: Optional[int] = None) -> float:
        """Return zoom factor for a context.

        Args:
            worker_count: Optional concurrent worker count override used for
                auto-zoom band selection.
        """
        if self._is_auto_zoom_enabled():
            resolved_count = worker_count if worker_count is not None else self._get_concurrent_worker_count()
            return self._get_auto_zoom_factor(resolved_count)

        raw_percent = self.config.get('zoom_out_percent', ZOOM_OUT_PERCENT_DEFAULT)
        try:
            percent = int(raw_percent)
        except (TypeError, ValueError):
            percent = ZOOM_OUT_PERCENT_DEFAULT
        percent = max(1, min(100, percent))
        return percent / 100.0

    async def apply_zoom_out_to_context(
        self,
        context: BrowserContext,
        context_name: str = '',
        worker_count: Optional[int] = None,
    ):
        """Apply real Chromium page zoom to every page in a context."""
        if not context or not self._should_apply_zoom():
            return

        zoom_factor = self._get_zoom_out_factor(worker_count)
        zoom_percent = max(1, int(zoom_factor * 100))
        zoom_label = context_name.replace('Browser ', 'THREAD ') if context_name else 'THREAD'
        engine = getattr(context, '_humanex_engine', 'chromium')
        # R18: Orbita is Chromium-based and supports CDP
        # setPageScaleFactor — the strict 'chromium' check skipped
        # zoom on every Orbita context. Firefox stays skipped (no CDP).
        if engine not in ('chromium', 'orbita'):
            self.emit_log(
                f'[{zoom_label}] Browser zoom requires Chromium or Orbita; '
                f'{engine.title()} context left unchanged.',
                'WARNING',
            )
            return

        async def _apply_zoom_to_page(open_page: Page, wait_for_load: bool = True):
            try:
                if wait_for_load:
                    await open_page.wait_for_load_state('domcontentloaded', timeout=15000)
                self.emit_log(f'[{zoom_label}] Target website loaded.')
                # B4: a fresh CDP session per navigation was never
                # detached — one leaked session per load/framenavigated
                # on every long-lived page. Detach in a finally.
                cdp_session = await context.new_cdp_session(open_page)
                try:
                    await cdp_session.send(
                        'Emulation.setPageScaleFactor',
                        {'pageScaleFactor': zoom_factor},
                    )
                finally:
                    try:
                        await cdp_session.detach()
                    except Exception:
                        pass
                self.emit_log(
                    f'[{zoom_label}] Browser zoom set to {zoom_percent}%.',
                )
            except asyncio.CancelledError:
                # B13: the scheduler cancels the previous zoom task on
                # every load/framenavigated, and Stop cancels them all
                # — a cancellation is not a zoom failure, so re-raise
                # instead of logging a spurious WARNING.
                raise
            except Exception as zoom_error:
                self.emit_log(
                    f'[{zoom_label}] Browser zoom failed: {zoom_error}',
                    'WARNING',
                )

        def _zoom_owner_ref(owner_context):
            # B9: a weak reference to the owning context for the
            # per-page map — never a bare id(), which CPython can
            # reuse for a different context after GC. Falls back to
            # id() only when the context cannot be weak-referenced.
            try:
                return weakref.ref(owner_context)
            except TypeError:
                return id(owner_context)

        def _zoom_owner_matches(stored, owner_context):
            # True when a stored owner (weakref or id fallback) is
            # this context. A dead weakref never matches anything.
            if isinstance(stored, int):
                return stored == id(owner_context)
            try:
                return stored() is owner_context
            except Exception:
                return False

        def _page_zoom_uuid(open_page: Page) -> str:
            # M4: key zoom state by a per-page UUID stored on the page
            # object — never by id(), which Python can reuse after GC.
            page_uuid = getattr(open_page, '_humanex_zoom_uuid', None)
            if not page_uuid:
                page_uuid = str(uuid.uuid4())
                open_page._humanex_zoom_uuid = page_uuid
            return page_uuid

        def _purge_page_zoom_state(page_uuid: str):
            task = self._zoom_page_tasks.pop(page_uuid, None)
            if task and not task.done():
                task.cancel()
            self._zoom_page_listener_ids.discard(page_uuid)
            self._zoom_page_context_ids.pop(page_uuid, None)

        def _schedule_page_zoom(open_page: Page, wait_for_load: bool = True):
            page_uuid = _page_zoom_uuid(open_page)
            previous_task = self._zoom_page_tasks.get(page_uuid)
            if previous_task and not previous_task.done():
                previous_task.cancel()
            task = asyncio.create_task(_apply_zoom_to_page(open_page, wait_for_load))
            self._zoom_page_tasks[page_uuid] = task
            self._zoom_page_context_ids[page_uuid] = _zoom_owner_ref(context)

            def _cleanup(done_task: asyncio.Task):
                if self._zoom_page_tasks.get(page_uuid) is done_task:
                    self._zoom_page_tasks.pop(page_uuid, None)
                if done_task.cancelled():
                    return
                try:
                    done_task.result()
                except Exception as zoom_exception:
                    self.emit_log(
                        f'[{zoom_label}] Browser zoom retry failed: {zoom_exception}',
                        'WARNING',
                    )

            task.add_done_callback(_cleanup)

        def _on_page_load(open_page: Page):
            _schedule_page_zoom(open_page)

        def _on_page_navigated(frame):
            if frame == frame.page.main_frame:
                _schedule_page_zoom(frame.page)

        def _on_page_close(open_page: Page):
            _purge_page_zoom_state(_page_zoom_uuid(open_page))

        def _attach_page_listeners(open_page: Page):
            page_uuid = _page_zoom_uuid(open_page)
            if page_uuid in self._zoom_page_listener_ids:
                return
            self._zoom_page_listener_ids.add(page_uuid)
            open_page.on('load', lambda page=open_page: _on_page_load(page))
            open_page.on('framenavigated', _on_page_navigated)
            open_page.on('close', lambda page=open_page: _on_page_close(page))

        for open_page in context.pages:
            _attach_page_listeners(open_page)
            if open_page.url and open_page.url != 'about:blank':
                await _apply_zoom_to_page(open_page)

        # B9: register by the context object itself (WeakKeyDictionary),
        # never by id(context) — a GC'd context's id can be reused by a
        # new context, which then looked already-registered and got no
        # listeners at all. The close handler takes its ids/refs as
        # default args so it does not itself hold the context alive.
        try:
            already_registered = context in self._zoom_listener_contexts
            weakref_ok = True
        except TypeError:
            already_registered = id(context) in self._zoom_listener_context_ids
            weakref_ok = False
        if not already_registered:
            if weakref_ok:
                self._zoom_listener_contexts[context] = True
            else:
                self._zoom_listener_context_ids.add(id(context))

            def _on_context_close(_owner_ref=_zoom_owner_ref(context), _owner_id=id(context)):
                # M4: purge every zoom task/listener owned by this context.
                if isinstance(_owner_ref, int):
                    self._zoom_listener_context_ids.discard(_owner_id)
                else:
                    owner = _owner_ref()
                    if owner is not None:
                        self._zoom_listener_contexts.pop(owner, None)
                for page_uuid in [
                    uuid_key for uuid_key, stored in list(self._zoom_page_context_ids.items())
                    if (stored == _owner_id if isinstance(stored, int)
                        else (stored() is not None and id(stored()) == _owner_id))
                ]:
                    _purge_page_zoom_state(page_uuid)

            def _on_new_page(new_page: Page):
                _attach_page_listeners(new_page)

            context.on('close', _on_context_close)
            context.on('page', _on_new_page)

        if context_name:
            self.emit_log(f'[{zoom_label}] Zoom out enabled ({zoom_percent}%).')
        else:
            self.emit_log(f'Zoom out enabled ({zoom_percent}%).')
    
    async def _stop_all(self):
        """Cancel every pending task on the worker loop, then close all
        browsers. Runs on the worker loop (scheduled by stop())."""
        # Sweep B5: cancel-then-gather in a loop until no pending tasks
        # remain (tasks created after the first snapshot — a slot
        # respawn, a zoom task, a close task spawned in a cancelled
        # task's finally — must be cancelled too), bounded by one
        # overall 10 s budget. A timeout is genuinely reported, never
        # swallowed: the old `except Exception: pass` hid it.
        deadline = time.monotonic() + 10
        try:
            while True:
                pending = [
                    task for task in asyncio.all_tasks()
                    if task is not asyncio.current_task() and not task.done()
                ]
                if not pending:
                    break
                for task in pending:
                    task.cancel()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.emit_log(
                        f'⚠ Stop timed out: {len(pending)} task(s) still cancelling after 10 s — proceeding to force-close',
                        'WARNING',
                    )
                    break
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    still = [t for t in pending if not t.done()]
                    self.emit_log(
                        f'⚠ Stop timed out: {len(still)} task(s) did not finish cancelling within 10 s — proceeding to force-close',
                        'WARNING',
                    )
                    break
        except Exception as exc:
            self.emit_log(f'Stop cancellation error: {exc}', 'WARNING')
        try:
            await self.browser_manager.force_close_all()
        except Exception:
            pass
        # Round 23: sweep up any bot-profile browsers the worker no
        # longer tracks (orphans from a previous run or a terminated
        # thread) — Stop must leave NO bot Chrome behind.
        # Bot-profile processes only; the user's own Chrome is never
        # matched. Waits until they are actually gone (max 3 s).
        try:
            orphaned = BrowserManager.close_orphaned_browsers()
            if orphaned:
                self.emit_log(f'✓ Closed {orphaned} leftover browser process(es)', 'WARNING')
                await BrowserManager.wait_for_orphans_gone()
        except Exception:
            pass

    def stop(self):
        """Stop the automation immediately and forcefully."""
        # Sweep B1: record the request FIRST — if the worker thread has
        # not started yet there is no event loop to schedule _stop_all
        # on, and run_automation() must see this flag instead of
        # unconditionally setting running=True.
        self._stop_requested = True
        self.running = False
        # D1 (spec §6): the slots are stopping now — record it at once
        # (lock-guarded: the pool writes the same dict from the worker
        # loop thread), so the slot counts stay accurate during Stop.
        # No browser may launch after this: every launch site
        # re-checks the running flag first.
        self._mark_all_slots_stopping()
        self.emit_log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
        self.emit_log('🛑 STOP REQUESTED - Immediately stopping all concurrent browsers')
        self.emit_log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
        
        # Cancel all active tasks immediately without waiting
        # Sweep B2: iterate a snapshot — _run_slot_pool mutates
        # active_tasks on the worker thread while stop() runs on the
        # GUI thread; iterating the live list can raise RuntimeError
        # ("list changed size during iteration") and abort Stop before
        # the force-close is even scheduled.
        cancelled_count = 0
        for task in list(self.active_tasks):
            if not task.done():
                task.cancel()
                cancelled_count += 1
        
        if cancelled_count > 0:
            self.emit_log(f'✓ Cancelled {cancelled_count} running task(s) immediately')
        
        # H9: actually close the browsers, not just cancel tasks — schedule
        # the async force-close on the worker event loop (stop() itself runs
        # on the GUI thread, so it cannot await it directly).
        loop = getattr(self, '_event_loop', None)
        if loop is not None and loop.is_running():
            # Schedule the full stop (cancel every pending task, then
            # force-close all browsers) on the worker loop. Nothing
            # relaunches after this: every launch site re-checks the
            # running flag before opening a browser.
            # Sweep B5: keep the future and report its exception via
            # a done-callback — a failed Stop must never be silent.
            stop_future = asyncio.run_coroutine_threadsafe(self._stop_all(), loop)
            def _on_stop_done(fut):
                try:
                    exc = fut.exception()
                except asyncio.CancelledError:
                    return
                except Exception:
                    return
                if exc is not None:
                    self.emit_log(f'✗ Stop failed: {exc}', 'ERROR')
            stop_future.add_done_callback(_on_stop_done)
            self.emit_log('✓ Force-close requested for all browsers')
        else:
            self.emit_log('⚠ No running worker event loop — browsers may stay open', 'WARNING')
            # Round 23: no loop means _stop_all() never runs, so sweep
            # the bot-profile leftovers directly (sync, best-effort).
            try:
                orphaned = BrowserManager.close_orphaned_browsers()
                if orphaned:
                    self.emit_log(f'✓ Closed {orphaned} leftover browser process(es)', 'WARNING')
            except Exception:
                pass
        
        self.emit_log('✓ Stop signal sent - browsers will close immediately')
    
    @staticmethod
    def generate_utm_url(base_url: str, source: str, medium: str, campaign: str, term: str = '', content: str = '') -> str:
        """Generate a URL with UTM parameters.
        
        Args:
            base_url: The target website URL
            source: UTM source (e.g., 'facebook', 'twitter')
            medium: UTM medium (e.g., 'social', 'paid_social', 'influencer')
            campaign: Campaign name
            term: Optional UTM term
            content: Optional UTM content
            
        Returns:
            Complete URL with UTM parameters
        """
        from urllib.parse import urlencode, urlparse, parse_qs, urlunparse
        
        # Parse the base URL
        parsed = urlparse(base_url)
        
        # Build UTM parameters
        utm_params = {
            'utm_source': source,
            'utm_medium': medium,
            'utm_campaign': campaign,
        }
        
        if term:
            utm_params['utm_term'] = term
        if content:
            utm_params['utm_content'] = content
        
        # Get existing query parameters - parse_qs returns lists for each key
        # L3: keep_blank_values=True preserves blank query values instead of
        # silently dropping them.
        existing_params = parse_qs(parsed.query, keep_blank_values=True)
        
        # Merge with UTM parameters (UTM params take precedence)
        # We need to convert to a list format for urlencode with doseq=True
        all_params = []
        
        # Add UTM parameters first
        for key, value in utm_params.items():
            all_params.append((key, value))
        
        # Add existing parameters (preserving multiple values for same key)
        for key, value_list in existing_params.items():
            if key not in utm_params:
                for value in value_list:
                    all_params.append((key, value))
        
        # Rebuild URL with UTM parameters
        # Using list of tuples allows urlencode to naturally handle multiple values for same key
        new_query = urlencode(all_params)
        new_url = urlunparse((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            new_query,
            parsed.fragment
        ))
        
        return new_url
    
    async def handle_referral_visit(self, page: Page, target_url: str, referral_sources: List[str], 
                                     utm_medium: str = 'social', utm_campaign: str = '', 
                                     utm_term: str = '', utm_content: str = '',
                                     slot_num: Optional[int] = None):
        """Handle referral visit - simulate traffic from social media referral URLs with UTM parameters.
        
        Creates realistic referral patterns using platform-specific referral URLs
        (e.g., Facebook's katana/lm subdomain, Twitter's t.co, etc.) and adds UTM tracking parameters.
        
        Args:
            page: Playwright Page object
            target_url: The target website URL
            referral_sources: List of referral sources to randomly select from
            utm_medium: UTM medium parameter (default: 'social')
            utm_campaign: UTM campaign name
            utm_term: Optional UTM term
            utm_content: Optional UTM content

        Returns:
            'referral' when the referrer was sent and verified,
            'direct' when the visit landed but the referrer was not
            sent (direct fallback — count as fallback, never as a
            referral success), 'failed' when nothing was visited.
            Navigation errors still raise (callers treat them as a
            failed visit).
        """
        # M8: validate inputs before launching. No target URL means there is
        # nothing to visit; no referral source falls back to a direct visit
        # with a warning instead of crashing on random.choice([]).
        if not target_url:
            self.emit_log('Referral visit aborted: target URL is empty', 'ERROR')
            return 'failed'
        if not referral_sources:
            self.emit_log('⚠ No referral sources configured — falling back to direct visit', 'WARNING')
            # Sweep B11: stop gate before the fallback navigation.
            if not self.running:
                return 'failed'
            await page.goto(target_url, wait_until='domcontentloaded', timeout=60000)
            await asyncio.sleep(random.uniform(3, 5))
            return 'direct'

        # Randomly select one referral source
        referrer = random.choice(referral_sources)
        
        # Get referrer URL from constants (now uses referral-style URLs)
        referrer_url = REFERRER_URLS.get(referrer, 'https://www.google.com/url')
        
        # Generate UTM-tracked URL if campaign is provided
        if utm_campaign:
            target_url_with_utm = self.generate_utm_url(
                target_url, 
                source=referrer,
                medium=utm_medium,
                campaign=utm_campaign,
                term=utm_term,
                content=utm_content
            )
            # Log which UTM parameters were added for debugging
            utm_info_parts = [f'source={referrer}', f'medium={utm_medium}', f'campaign={utm_campaign}']
            if utm_term:
                utm_info_parts.append(f'term={utm_term}')
            if utm_content:
                utm_info_parts.append(f'content={utm_content}')
            self.emit_log(f'[INFO] UTM parameters added: {", ".join(utm_info_parts)}')
        else:
            target_url_with_utm = target_url
        
        self.emit_log(f'[INFO] Referral source selected: {referrer.capitalize()}')
        self.emit_log(f'Using referral source pattern: {referrer}')
        
        try:
            # FIXED: Instead of visiting referrer URL directly (which causes redirects),
            # we navigate directly to target with referer header to simulate coming from that source
            # This avoids ERR_TOO_MANY_REDIRECTS from incomplete referrer URLs

            # F1/F2/F3: the referrer must actually be sent AND verified.
            # The old fallback dropped the referer and still logged a
            # referral success (the visit landed as direct traffic), and a
            # dead proxy burned a retry on the same proxy.
            referrer_sent = False
            self.emit_log(f'Navigating to target with {referrer.capitalize()} as referrer...')

            # Sweep B11: stop gate before the initial navigation.
            if not self.running:
                self.emit_log('Stop requested — aborting referral visit before navigation', 'INFO')
                return 'failed'

            # Navigate to target URL with referer header set and UTM parameters
            # This simulates clicking a link from the referral source without the redirect loop
            try:
                response = await page.goto(
                    target_url_with_utm,
                    wait_until='domcontentloaded',
                    timeout=60000,
                    referer=referrer_url
                )
            except Exception as nav_error:
                # F3: a dead proxy must abort at once — retrying on the
                # same proxy only burns time.
                if self._is_proxy_error(nav_error):
                    self._mark_visit_proxy_failed(page.context, slot_num=slot_num)
                    raise
                error_msg = str(nav_error)
                if 'ERR_TOO_MANY_REDIRECTS' in error_msg or 'net::ERR' in error_msg:
                    self.emit_log(f'⚠ Navigation error: {error_msg[:100]}... Retrying WITH the referrer header', 'WARNING')
                    # F1: retry WITH the referer — a fallback without it
                    # lands as direct traffic and must never be logged
                    # as a referral success.
                    # Sweep B11: stop gate before the retry navigation.
                    if not self.running:
                        self.emit_log('Stop requested — aborting referral visit before retry navigation', 'INFO')
                        return 'failed'
                    try:
                        response = await page.goto(
                            target_url_with_utm,
                            wait_until='domcontentloaded',
                            timeout=60000,
                            referer=referrer_url
                        )
                    except Exception as retry_error:
                        if self._is_proxy_error(retry_error):
                            self._mark_visit_proxy_failed(page.context, slot_num=slot_num)
                            raise
                        # Last resort: direct visit, logged honestly as
                        # direct — never as a referral success.
                        # Sweep B11: stop gate before the last-resort navigation.
                        if not self.running:
                            self.emit_log('Stop requested — aborting referral visit before last-resort navigation', 'INFO')
                            return 'failed'
                        # B12: the other two navigation paths check for
                        # HTTP-error / error-page landings and raise;
                        # this one did not, so a 404/500 or
                        # chrome-error:// landing was logged as a
                        # successful landing. Same checks here.
                        last_resort_response = await page.goto(target_url_with_utm, wait_until='domcontentloaded', timeout=60000)
                        if last_resort_response is not None and last_resort_response.status >= 400:
                            raise RuntimeError(f'Referral target returned HTTP {last_resort_response.status}')
                        if (page.url or '').startswith('chrome-error://'):
                            raise RuntimeError(f'Referral target landed on a browser error page ({page.url})')
                        self.emit_log('⚠ Referrer could not be sent — visit landed as direct traffic, not a referral', 'WARNING')
                    else:
                        if response is not None and response.status >= 400:
                            raise RuntimeError(f'Referral target returned HTTP {response.status}')
                        if (page.url or '').startswith('chrome-error://'):
                            raise RuntimeError(f'Referral target landed on a browser error page ({page.url})')
                        referrer_sent = True
                        self.emit_log('✓ Fallback navigation successful (referrer sent)')
                else:
                    raise
            else:
                if response is not None and response.status >= 400:
                    raise RuntimeError(f'Referral target returned HTTP {response.status}')
                if (page.url or '').startswith('chrome-error://'):
                    raise RuntimeError(f'Referral target landed on a browser error page ({page.url})')
                referrer_sent = True
                self.emit_log(f'✓ Successfully navigated to target with {referrer.capitalize()} referrer')

            # F2: verify the referrer was actually recorded by the browser.
            try:
                recorded_referrer = await page.evaluate('() => document.referrer')
            except Exception:
                recorded_referrer = None
            if referrer_sent:
                if recorded_referrer:
                    self.emit_log(f'Referrer sent: {recorded_referrer}')
                else:
                    self.emit_log('⚠ WARNING: no referrer recorded by the browser (document.referrer is empty)', 'WARNING')
                    referrer_sent = False

            # CRITICAL FIX: Add proper wait after navigation to prevent immediate close
            await asyncio.sleep(random.uniform(3, 5))

            # Handle consent popups after referral navigation
            self.emit_log('Checking for consent popups on referral target...')
            try:
                temp_consent_manager = ConsentManager(self.log_manager)
                await temp_consent_manager.handle_consents(page, max_retries=2)
            except Exception as consent_error:
                self.emit_log(f'Consent handling note: {consent_error}', 'DEBUG')

            if referrer_sent:
                self.emit_log(f'✓ Successfully landed on target site via {referrer.capitalize()} referral')
                return 'referral'
            self.emit_log('✓ Landed on target site (direct visit — referrer was not sent)')
            return 'direct'
            
        except Exception as e:
            self.emit_log(f'Error during referral visit: {e}', 'ERROR')
            raise
    
    async def detect_and_solve_captcha(self, page: Page, slot_num: Optional[int] = None) -> bool:
        """Detect a CAPTCHA and attempt only the visible checkbox click.

        There is no automated CAPTCHA solver here: this only clicks the
        visible reCAPTCHA checkbox when one is present, then re-checks.
        Returns True only when a CAPTCHA was detected and is no longer
        visible afterwards. Returns False both when no CAPTCHA is found
        and when a CAPTCHA is still present (unsolved) — in the latter
        case `self._captcha_unsolved_by_slot[slot]` is set so the
        caller can abort or pause the visit instead of proceeding as
        if it were solved.

        Args:
            page: The Playwright page object to check for CAPTCHA

        Returns:
            bool: True only if a CAPTCHA was detected and is now gone
        """
        # H6: reset per call; True means "detected but NOT solved".
        # Sweep B4: per-slot dict — concurrent slots must not share it.
        slot = self._resolve_slot_num(slot_num, page=page)
        self._captcha_unsolved_by_slot[slot] = False
        # M5: specific Playwright exceptions for the selector checks below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.emit_log('🔍 Checking for CAPTCHA...')
            
            # Check for common CAPTCHA indicators
            captcha_selectors = [
                'iframe[src*="recaptcha"]',
                'iframe[src*="captcha"]',
                '[id*="captcha"]',
                '[class*="captcha"]',
                '[id*="recaptcha"]',
                '[class*="recaptcha"]',
                'div.g-recaptcha',
                '#recaptcha',
                '.captcha-container'
            ]
            
            captcha_found = False
            for selector in captcha_selectors:
                try:
                    element = await page.query_selector(selector)
                    if element:
                        captcha_found = True
                        self.emit_log(f'⚠️ CAPTCHA detected with selector: {selector}')
                        break
                except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                    self.emit_log(f'CAPTCHA check selector {selector} skipped: {selector_error}', 'DEBUG')
                    continue
            
            if not captcha_found:
                # Check page content for CAPTCHA text
                try:
                    page_content = await page.content()
                    captcha_keywords = ['captcha', 'recaptcha', 'verify you are human', 'prove you are not a robot']
                    if any(keyword in page_content.lower() for keyword in captcha_keywords):
                        captcha_found = True
                        self.emit_log('⚠️ CAPTCHA detected in page content')
                except (PlaywrightError, PlaywrightTimeoutError) as content_error:
                    self.emit_log(f'CAPTCHA content check skipped: {content_error}', 'DEBUG')
            
            if captcha_found:
                self.emit_log('⚠️ CAPTCHA detected — attempting checkbox click only (no automated solving available)...')

                try:
                    # Try to find and click reCAPTCHA checkbox
                    try:
                        # Switch to reCAPTCHA iframe if present
                        recaptcha_frame = page.frame(url=lambda url: 'recaptcha' in url)
                        if recaptcha_frame:
                            checkbox = await recaptcha_frame.query_selector('.recaptcha-checkbox')
                            if checkbox:
                                await checkbox.click()
                                self.emit_log('✓ Clicked reCAPTCHA checkbox')
                                await asyncio.sleep(random.uniform(2, 3))

                                # Check if additional challenge appeared
                                challenge_frame = page.frame(url=lambda url: 'recaptcha' in url and 'bframe' in url)
                                if challenge_frame:
                                    self.emit_log('🧩 CAPTCHA image challenge present — cannot solve automatically', 'WARNING')
                    except Exception as e:
                        self.emit_log(f'Could not interact with CAPTCHA checkbox: {e}', 'WARNING')

                    # Wait briefly, then verify whether the CAPTCHA is gone
                    await asyncio.sleep(random.uniform(2, 4))
                    
                    # Verify if CAPTCHA was solved by checking if it's still present
                    still_present = False
                    # Sweep B9: re-check ALL 9 detection selectors, not
                    # just the first 3 — a CAPTCHA detected via
                    # [class*="recaptcha"], div.g-recaptcha, #recaptcha
                    # or .captcha-container used to be reported solved
                    # while still on the page.
                    for selector in captcha_selectors:
                        try:
                            element = await page.query_selector(selector)
                            if element and await element.is_visible():
                                still_present = True
                                break
                        except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                            self.emit_log(f'CAPTCHA re-check selector {selector} skipped: {selector_error}', 'DEBUG')
                            continue
                    
                    if not still_present:
                        self.emit_log('✅ CAPTCHA no longer visible after checkbox click')
                        return True
                    # H6: never report success when the challenge is still
                    # there — flag it unsolved so the caller aborts the visit.
                    self._captcha_unsolved_by_slot[slot] = True
                    self.emit_log('✗ CAPTCHA still present — NOT solved; visit must be aborted/paused', 'ERROR')
                    return False

                except Exception as e:
                    self.emit_log(f'Error processing CAPTCHA: {e}', 'WARNING')
                    self._captcha_unsolved_by_slot[slot] = True
                    return False
            
            return False
            
        except Exception as e:
            self.emit_log(f'Error in CAPTCHA detection: {e}', 'ERROR')
            return False
    
    async def _open_url_in_new_tab(self, context, url: str):
        """Open a URL directly in a new tab of the given (proxied) context.

        Returns the new Page, or None when the tab or the navigation
        fails. This is the primary way a search-result link is opened:
        a physical click on a SERP element is unreliable (another
        element can intercept pointer events and the click times out
        after 30 s), while direct navigation never depends on the
        element being clickable.
        """
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            new_page = await context.new_page()
        except (PlaywrightError, PlaywrightTimeoutError) as tab_error:
            self.emit_log(f'Could not open a new tab for {url[:80]}: {tab_error}', 'WARNING')
            return None
        try:
            await new_page.goto(url, wait_until='domcontentloaded', timeout=30000)
        except (PlaywrightError, PlaywrightTimeoutError) as nav_error:
            self.emit_log(f'Direct navigation failed for {url[:80]}: {nav_error}', 'WARNING')
            try:
                await new_page.close()
            except Exception:
                pass
            return None
        return new_page

    def _get_shared_consent_manager(self) -> 'ConsentManager':
        """One ConsentManager per worker run (consent M5).

        A fresh manager per page/visit resets handled_popups, so the
        same consent control could be re-clicked on every visit. The
        worker is created once per Start, so one instance per worker
        is one per run; every call site below reuses it.
        """
        manager = getattr(self, '_shared_consent_manager', None)
        if manager is None:
            manager = ConsentManager(self.log_manager)
            self._shared_consent_manager = manager
        return manager

    async def handle_search_visit(self, context: BrowserContext, target_domain: str, keyword: str, search_engine: str = 'Google',
                                  slot_num: Optional[int] = None):
        """Handle search visit - search on selected engine, find target domain, and click it.

        Sweep B8: the whole visit is capped by one overall timeout
        (SEARCH_VISIT_TIMEOUT_S); a visit that exceeds it is aborted
        and reported as a failed (never-opened) search visit instead
        of pinning the slot for minutes.
        """
        slot = self._resolve_slot_num(slot_num, context=context)
        try:
            return await asyncio.wait_for(
                self._handle_search_visit_impl(context, target_domain, keyword, search_engine, slot_num=slot),
                timeout=self.SEARCH_VISIT_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            self.emit_log(
                f'Search visit exceeded the {self.SEARCH_VISIT_TIMEOUT_S}s overall budget — aborting visit',
                'ERROR',
            )
            self._search_open_failed_by_slot[slot] = True
            return None

    async def _handle_search_visit_impl(self, context: BrowserContext, target_domain: str, keyword: str, search_engine: str = 'Google',
                                        slot_num: Optional[int] = None):
        """Handle search visit - search on selected engine, find target domain, and click it.
        
        New implementation with multi-engine support:
        1. Open selected search engine in a NEW tab/page (Google: direct
           /search?q= URL first; homepage typing is fallback only)
        2. Wait for search box with engine-specific selector
        3. Handle consent popups first
        4. Type keyword character by character (human-like)
        5. Wait for results properly
        6. Find and click target domain in top 10 results
        7. Start scrolling after click
        
        Args:
            context: Browser context
            target_domain: Full URL of target domain (https://example.com)
            keyword: Keyword to search for
            search_engine: Search engine to use (Google, Bing, Yahoo, DuckDuckGo, Yandex, Baidu)
        """
        from urllib.parse import urlparse, parse_qs, unquote, quote_plus
        # M5: specific Playwright exceptions for the waits/clicks below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        
        # Get search engine configuration
        if search_engine not in SEARCH_ENGINES:
            self.emit_log(f'Unknown search engine: {search_engine}, falling back to Google', 'WARNING')
            search_engine = 'Google'
        
        engine_config = SEARCH_ENGINES[search_engine]
        
        # Normalize target_domain to extract just the domain (remove protocol if present)
        if target_domain.startswith('http://') or target_domain.startswith('https://'):
            parsed = urlparse(target_domain)
            target_domain_clean = parsed.netloc if parsed.netloc else parsed.path.split('/')[0]
        else:
            target_domain_clean = target_domain.split('/')[0]  # Remove any path after domain

        def _is_domain_or_subdomain(hostname: Optional[str], domain: str) -> bool:
            """Return True when hostname exactly matches domain or its subdomain."""
            if not hostname:
                return False
            host = hostname.lower().strip('.')
            target = domain.lower().strip('.')
            return host == target or host.endswith(f'.{target}')

        def _resolve_result_url(href: Optional[str]) -> str:
            """Resolve direct and search-engine redirect result URLs.

            Each redirect is decoded exactly once, here. Bing's `u`
            parameter is `a1` + base64url-encoded URL (H5) — never
            unquote a base64 value or strip the prefix without decoding.
            """
            if not href:
                return ''

            parsed_href = urlparse(href)
            host = parsed_href.hostname or ''
            params = parse_qs(parsed_href.query)

            if (
                _is_domain_or_subdomain(host, 'google.com')
                and parsed_href.path.rstrip('/') == '/url'
            ) or href.startswith('/url'):
                candidate = (params.get('q') or params.get('url') or [''])[0]
                return unquote(candidate) if candidate else ''
            if (
                _is_domain_or_subdomain(host, 'bing.com')
                and '/ck/a' in parsed_href.path
            ):
                raw = (params.get('u') or [''])[0]
                if not raw:
                    return ''
                if raw.startswith('a1'):
                    encoded = raw[2:]
                    try:
                        padded = encoded + '=' * (-len(encoded) % 4)
                        return base64.urlsafe_b64decode(padded).decode('utf-8', 'replace')
                    except (ValueError, UnicodeDecodeError):
                        return unquote(encoded)
                return unquote(raw)
            if (
                _is_domain_or_subdomain(host, 'yahoo.com')
                and ('/cbclk' in parsed_href.path or 'RU=' in href)
            ):
                candidate = (params.get('RU') or [''])[0]
                return unquote(candidate) if candidate else ''

            return href if parsed_href.scheme in ('http', 'https') else ''
        
        async def _page_state() -> str:
            """One-line URL + title snapshot for failure logs (c)."""
            try:
                title = (await page.title() or '').strip()
            except Exception:
                title = '<unknown>'
            return f'URL: {page.url} | Title: {title}'

        async def _google_block_state() -> str:
            """Classify a Google page as usable, consent-resolved or blocked.

            Returns 'ok' (plain google.com page), 'consent' (a
            consent.google.com redirect was handled once and the page came
            back to google.com), or 'blocked' (still on consent.google.com
            or on sorry.google.com after one consent attempt). 'blocked'
            means the visit must be ABORTED — never reloaded in a loop:
            reloading a consent/sorry page just reloads the block page.
            """
            host = (urlparse(page.url).hostname or '').lower()
            if host == 'sorry.google.com':
                self.emit_log(
                    f'Google bot-block (sorry.google.com) — aborting visit, no reload. {await _page_state()}',
                    'ERROR',
                )
                return 'blocked'
            if host != 'consent.google.com':
                return 'ok'
            # Full-page consent redirect (not an in-page banner): handle it
            # ONCE via ConsentManager, then wait for the redirect back.
            self.emit_log(f'Google consent redirect detected. {await _page_state()}')
            try:
                block_consent_manager = ConsentManager(self.log_manager)
                await block_consent_manager.handle_consents(page, max_retries=1)
            except Exception as consent_error:
                self.emit_log(f'Consent-redirect handling error: {consent_error}', 'WARNING')
            for _ in range(10):
                # Sweep B8: stop gate inside the consent-redirect poll.
                if not self.running:
                    return 'blocked'
                await asyncio.sleep(1)
                host = (urlparse(page.url).hostname or '').lower()
                if host != 'consent.google.com':
                    break
            host = (urlparse(page.url).hostname or '').lower()
            if host in ('consent.google.com', 'sorry.google.com'):
                self.emit_log(
                    f'Still on Google consent/block page after one consent attempt — aborting visit, no reload. {await _page_state()}',
                    'ERROR',
                )
                return 'blocked'
            self.emit_log(f'Consent redirect resolved, back on {host}')
            return 'consent'

        async def _generic_block_state() -> bool:
            """True when the engine shows a block/CAPTCHA page.

            Applies to every engine INCLUDING Google (R19 H3): Google's
            "unusual traffic" interstitial is the same kind of block
            page — _google_block_state only knows consent.google.com
            and sorry.google.com, so it never catches it. Title-based
            markers (plus strong body phrases) so a results page for a
            keyword like 'robot' never trips it.
            """
            try:
                title = (await page.title() or '').lower()
            except Exception:
                title = ''
            for marker in ('captcha', '验证', 'unusual traffic',
                           'are you a robot', 'robot check',
                           'access denied', 'attention required',
                           'security check'):
                if marker in title:
                    return True
            try:
                body = (await page.inner_text('body') or '').lower()
            except Exception:
                body = ''
            return ('verify you are human' in body
                    or 'are you a robot' in body
                    or 'unusual traffic' in body)

        self.emit_log(f'[INFO] Search visit using {search_engine}')
        self.emit_log(f'[INFO] Keyword: "{keyword}" | Target: "{target_domain_clean}"')
        # Log which proxy (if any) this search visit uses, so a search
        # that fails on a proxy can be traced to it (B1 fix).
        _search_proxy = getattr(context, '_proxy_config', None)
        if _search_proxy:
            self.emit_log(f'[INFO] Search visit via proxy: {self.browser_manager.proxy_manager.mask_proxy_for_logging(_search_proxy)}')
        else:
            self.emit_log('[INFO] Search visit with a direct connection (no proxy)')
        
        # Sweep B4: per-slot flags — resolve this visit's slot once
        # (from the caller, or via the live-context map) and use it
        # for every flag read/write below.
        slot = self._resolve_slot_num(slot_num, context=context)

        async def _abort_if_stopped() -> bool:
            """True when Stop was pressed (search page already closed).

            Sweep B8 stop gate, shared by every retry/attempt below.
            """
            if self.running:
                return False
            self.emit_log('Stop requested — aborting search visit', 'INFO')
            self._search_open_failed_by_slot[slot] = True
            await page.close()
            return True

        # S1: reset the per-visit flags the caller reads — a stale True
        # from an earlier visit would mislabel this one.
        self._search_open_failed_by_slot[slot] = False
        self._search_via_search_by_slot[slot] = False

        # Create a NEW page/tab for search engine
        self.emit_log(f'Creating new tab for {search_engine}...')
        page = await context.new_page()
        
        try:
            # (a) Direct search-URL primary path: navigate straight to
            # the search-URL (results page), not the homepage. The
            # homepage is only a fallback — google.com often redirects
            # to consent.google.com or serves no search box to automated
            # browsers, which used to stall the visit in the search-box
            # wait below. Every engine with a search_url_template takes
            # this path (Google, Bing, Yahoo, DuckDuckGo, Yandex, Baidu).
            direct_search_url = None
            if engine_config.get('search_url_template') and keyword and keyword.strip():
                direct_search_url = engine_config['search_url_template'].format(
                    q=quote_plus(keyword.strip())
                )
            start_url = direct_search_url or engine_config['url']

            # Navigate to search engine with automatic retry (up to 3 attempts)
            # M6: domcontentloaded is the primary wait — networkidle never
            # settles on pages with long-polling/ads/analytics. The results
            # selector wait below confirms the page is usable.
            # LIVE BUG (3 Dec): a search engine that never loads through
            # the proxy used to sit on about:blank for 3 x 60 s while the
            # slot reopened a browser and did it again forever. Every
            # attempt now logs its REAL reason (timeout / proxy error /
            # other) with the (masked) proxy named, the open timeout is
            # 30 s, and 3 straight timeouts mark the proxy failed so the
            # slot rotates instead of retrying the same dead path.
            max_nav_retries = 3
            nav_success = False
            nav_timeout_count = 0
            _nav_proxy_label = (
                self.browser_manager.proxy_manager.mask_proxy_for_logging(_search_proxy)
                if _search_proxy else 'direct connection'
            )
            for nav_attempt in range(1, max_nav_retries + 1):
                # Sweep B8: stop gate before each open attempt.
                if await _abort_if_stopped():
                    return None
                self.emit_log(f'Opening {search_engine}... (attempt {nav_attempt}/{max_nav_retries})')
                try:
                    await page.goto(start_url, wait_until='domcontentloaded', timeout=30000)
                    nav_success = True
                except (PlaywrightError, PlaywrightTimeoutError) as nav_err:
                    if self._is_proxy_error(nav_err):
                        # A dead proxy never recovers by retrying: every
                        # retry just reloads the browser's
                        # ERR_PROXY_CONNECTION_FAILED page. Abort the visit
                        # at once and let the slot move to the next proxy.
                        self._mark_visit_proxy_failed(context, slot_num=slot)
                        self.emit_log(f'Proxy failed while opening {search_engine} via {_nav_proxy_label} — aborting visit, no retry. {nav_err} | {await _page_state()}', 'ERROR')
                        break
                    err_text = str(nav_err).lower()
                    if 'timeout' in err_text or 'timed out' in err_text:
                        nav_timeout_count += 1
                        reason = f'navigation timed out after 30 s (no response from {search_engine})'
                    else:
                        reason = f'navigation error: {nav_err}'
                    self.emit_log(f'Opening {search_engine} failed (attempt {nav_attempt}/{max_nav_retries}): {reason} via {_nav_proxy_label} | {await _page_state()}', 'WARNING')

                if nav_success:
                    break

                if nav_attempt < max_nav_retries:
                    self.emit_log(f'{search_engine} did not open, retrying in 3 s...')
                    await asyncio.sleep(3)

            if not nav_success:
                # Clear abort message naming the proxy: the visit FAILED
                # (it must never look like a success or a "target not
                # found"). Three straight timeouts mean the proxy path
                # itself is unusable — mark it failed so the slot moves
                # to the next proxy instead of reopening a browser on
                # about:blank and retrying the same dead path forever.
                # R19 H1: mark the proxy failed whenever ALL 3 nav
                # attempts fail with a proxy in use, regardless of the
                # error mix — not only when all three were timeouts.
                # A TargetClosedError/disconnect across 3 attempts
                # leaves the proxy unmarked under the old condition,
                # and the slot then retries the SAME proxy 3x, each
                # time a new browser sitting on about:blank.
                if _search_proxy:
                    self._mark_visit_proxy_failed(context, slot_num=slot)
                    _nav_reason = (
                        f'{max_nav_retries} consecutive navigation timeouts'
                        if nav_timeout_count >= max_nav_retries
                        else 'mixed navigation errors across all attempts'
                    )
                    self.emit_log(
                        f'✗ {search_engine} did not load via proxy {_nav_proxy_label} — '
                        f'{_nav_reason}. Check the proxy; '
                        'marking it failed so the next visit uses another proxy.',
                        'ERROR',
                    )
                else:
                    self.emit_log(
                        f'✗ {search_engine} did not load via {_nav_proxy_label} '
                        f'after {max_nav_retries} attempts — visit FAILED, no browser left on about:blank. '
                        f'{await _page_state()}',
                        'ERROR',
                    )
                self._search_open_failed_by_slot[slot] = True
                await page.close()
                return None

            # Wait for the page to fully stabilise after navigation
            await asyncio.sleep(random.uniform(3, 5))
            self.emit_log(f'✓ {search_engine} loaded successfully')

            # (a) Direct search-URL path, continued: the direct search
            # URL above should already show results. Check the Google
            # block state first (b), then look for results — if they
            # are there the whole homepage-typing flow below is skipped.
            direct_results_ready = False
            reload_used = False
            if search_engine == 'Google' and await _google_block_state() == 'blocked':
                # R19 H2: flag the failure (and rotate the proxy) so
                # the caller never mislabels it "target not found".
                self._search_open_failed_by_slot[slot] = True
                if _search_proxy:
                    self._mark_visit_proxy_failed(context, slot_num=slot)
                await page.close()
                return None
            # R19 H3 (early): catch a block/CAPTCHA interstitial —
            # Google's "unusual traffic" page above all — right after
            # the direct URL loads, before the results wait + homepage
            # fallback burn up to ~270 s on it. Yahoo/Bing keep
            # working through the same check; only a page that looks
            # blocked is aborted.
            if await _generic_block_state():
                self.emit_log(
                    f'{search_engine} is showing a block/CAPTCHA page — aborting visit, no retry. {await _page_state()}',
                    'ERROR',
                )
                self._search_open_failed_by_slot[slot] = True
                if _search_proxy:
                    self._mark_visit_proxy_failed(context, slot_num=slot)
                await page.close()
                return None
            # Sweep B8: stop gate before the direct-results wait.
            if await _abort_if_stopped():
                return None
            if direct_search_url:
                for selector in engine_config['results_selector']:
                    try:
                        await page.wait_for_selector(selector, state='visible', timeout=10000)
                        direct_results_ready = True
                        self.emit_log(f'✓ {search_engine} results loaded directly: {selector}')
                        break
                    except (PlaywrightError, PlaywrightTimeoutError):
                        continue
                if not direct_results_ready:
                    self.emit_log(
                        f'Direct {search_engine} search URL did not render results — falling back to homepage typing. {await _page_state()}',
                        'WARNING',
                    )
            
            if not direct_results_ready:
                # Sweep B8: stop gate before the homepage-typing fallback.
                if await _abort_if_stopped():
                    return None
                if direct_search_url:
                    # Fall back to the homepage-typing path.
                    try:
                        await page.goto(engine_config['url'], wait_until='domcontentloaded', timeout=60000)
                    except (PlaywrightError, PlaywrightTimeoutError) as fallback_nav_error:
                        # R19 H2: the homepage fallback died too — flag
                        # it and rotate the proxy (not only on a proxy
                        # error: any failed fallback nav means this
                        # proxy + engine combination is not opening).
                        self._search_open_failed_by_slot[slot] = True
                        if _search_proxy:
                            self._mark_visit_proxy_failed(context, slot_num=slot)
                        self.emit_log(f'Homepage fallback navigation failed: {fallback_nav_error} | {await _page_state()}', 'ERROR')
                        await page.close()
                        return None
                    await asyncio.sleep(random.uniform(2, 3))
                    if await _google_block_state() == 'blocked':
                        # R19 H2: flag the failure (and rotate the
                        # proxy) so the caller never mislabels it
                        # "target not found".
                        self._search_open_failed_by_slot[slot] = True
                        if _search_proxy:
                            self._mark_visit_proxy_failed(context, slot_num=slot)
                        await page.close()
                        return None
                # Handle consent popups first via the scoped ConsentManager
                # handler (M3) — never click the first button whose text
                # contains accept/agree; the manager uses visible, scoped
                # selectors and verifies the dialog closed.
                self.emit_log('Checking for consent dialogs...')
                try:
                    consent_handled = await self._get_shared_consent_manager().handle_consents(page, max_retries=2)
                    if consent_handled:
                        self.emit_log('✓ Consent dialog handled')
                        # Wait longer after consent for page to stabilize
                        await asyncio.sleep(random.uniform(3, 4))
                        # Wait for any navigation that might occur after consent
                        try:
                            await page.wait_for_load_state('domcontentloaded', timeout=10000)
                        except (PlaywrightError, PlaywrightTimeoutError):
                            await asyncio.sleep(2)
                    else:
                        self.emit_log('No consent dialog detected')
                except (PlaywrightError, PlaywrightTimeoutError) as consent_error:
                    self.emit_log(f'No consent needed or error: {consent_error}', 'INFO')
            
                # Wait for search box to appear - try multiple selectors with retries
                # S2: a block/CAPTCHA page (Google "unusual traffic",
                # Baidu, Yandex, Cloudflare) never shows a search box —
                # abort with a clear log instead of burning the
                # search-box retries + the one reload.
                # R19 H3: the generic block check now applies to Google
                # too — its "unusual traffic" interstitial was
                # explicitly skipped here, so it burned the search-box
                # retries + the one reload (up to ~270 s) before failing
                # unmarked. Yahoo/Bing behaviour is unchanged: they
                # already took this path.
                if await _generic_block_state():
                    self.emit_log(
                        f'{search_engine} is showing a block/CAPTCHA page — aborting visit, no retry. {await _page_state()}',
                        'ERROR',
                    )
                    # R19 H2: flag the failure (and rotate the proxy)
                    # so the caller never mislabels it "target not found".
                    self._search_open_failed_by_slot[slot] = True
                    if _search_proxy:
                        self._mark_visit_proxy_failed(context, slot_num=slot)
                    await page.close()
                    return None

                self.emit_log('Waiting for search box...')
                search_selector = None
                max_retries = 3
            
                for retry in range(max_retries):
                    # Sweep B8: stop gate before each search-box retry.
                    if await _abort_if_stopped():
                        return None
                    for selector in engine_config['search_box_selectors']:
                        try:
                            # Wait for selector and ensure it's visible
                            await page.wait_for_selector(selector, state='visible', timeout=15000)
                            # Double-check that element is actually interactable
                            element = await page.query_selector(selector)
                            if element:
                                is_visible = await element.is_visible()
                                if is_visible:
                                    search_selector = selector
                                    self.emit_log(f'✓ Found search box: {selector}')
                                    break
                        except Exception as e:
                            self.emit_log(f'Attempt {retry+1}: Selector {selector} not found: {e}', 'DEBUG')
                            continue
                
                    if search_selector:
                        break
                    
                    if retry < max_retries - 1:
                        self.emit_log(f'Search box not found, waiting and retrying... (attempt {retry+1}/{max_retries}) | {await _page_state()}')
                        await asyncio.sleep(3)
            
                if not search_selector:
                    self.emit_log(f'Could not find search box after {max_retries} attempts', 'ERROR')
                    self.emit_log(await _page_state(), 'ERROR')
                    # (c) Hard cap: at most ONE reload per visit. A reload on
                    # a consent/sorry page just reloads the block page, so
                    # re-check the block state first and abort instead.
                    if reload_used:
                        self.emit_log('Reload already used once this visit — aborting, no further reload.', 'ERROR')
                        # R19 H2: flag the failure (and rotate the
                        # proxy) so the caller never mislabels it
                        # "target not found".
                        self._search_open_failed_by_slot[slot] = True
                        if _search_proxy:
                            self._mark_visit_proxy_failed(context, slot_num=slot)
                        await page.close()
                        return None
                    if search_engine == 'Google' and await _google_block_state() == 'blocked':
                        # R19 H2: flag the failure (and rotate the
                        # proxy) so the caller never mislabels it
                        # "target not found".
                        self._search_open_failed_by_slot[slot] = True
                        if _search_proxy:
                            self._mark_visit_proxy_failed(context, slot_num=slot)
                        await page.close()
                        return None
                    # Sweep B8: stop gate before the one reload.
                    if await _abort_if_stopped():
                        return None
                    reload_used = True
                    self.emit_log('Attempting one final page reload...')
                    try:
                        await page.reload(wait_until='domcontentloaded', timeout=30000)
                        await asyncio.sleep(3)
                        # Try one more time
                        for selector in engine_config['search_box_selectors']:
                            try:
                                await page.wait_for_selector(selector, state='visible', timeout=10000)
                                search_selector = selector
                                self.emit_log(f'✓ Found search box after reload: {selector}')
                                break
                            except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                                self.emit_log(f'Search box selector {selector} not found after reload: {selector_error}', 'DEBUG')
                                continue
                    except (PlaywrightError, PlaywrightTimeoutError) as reload_error:
                        self.emit_log(f'Reload failed: {reload_error} | {await _page_state()}', 'ERROR')
                
                    # If still not found, close and return None
                    if not search_selector:
                        # R19 H2: flag the failure (and rotate the
                        # proxy) so the caller never mislabels it
                        # "target not found".
                        self._search_open_failed_by_slot[slot] = True
                        if _search_proxy:
                            self._mark_visit_proxy_failed(context, slot_num=slot)
                        await page.close()
                        return None
            
                # Type keyword like a human (character by character with random delay)
                self.emit_log(f'Typing search keyword: "{keyword}"...')
                await page.type(search_selector, keyword, delay=random.randint(80, 150))

                # Verify the keyword actually landed in the box: a
                # mistyped / swallowed value searches the wrong thing.
                # If the box is empty or wrong, clear and retype once.
                try:
                    typed_value = await page.input_value(search_selector)
                except (PlaywrightError, PlaywrightTimeoutError):
                    typed_value = ''
                if typed_value.strip() != keyword.strip():
                    self.emit_log(
                        f'Typed value mismatch ("{typed_value[:40]}" != "{keyword[:40]}") — retyping once',
                        'WARNING',
                    )
                    try:
                        await page.fill(search_selector, '')
                        await page.type(search_selector, keyword, delay=random.randint(80, 150))
                        typed_value = await page.input_value(search_selector)
                    except (PlaywrightError, PlaywrightTimeoutError) as retype_error:
                        self.emit_log(f'Retype failed: {retype_error}', 'WARNING')
                if typed_value.strip() != keyword.strip():
                    self.emit_log(
                        f'Keyword not in search box after retype ("{typed_value[:40]}") — submitting anyway',
                        'WARNING',
                    )

                # Press Enter to search
                self.emit_log('Pressing Enter to search...')
                await asyncio.sleep(random.uniform(0.5, 1.0))
                await page.press(search_selector, 'Enter')
            
                # Wait for navigation after pressing Enter
                # M6: domcontentloaded is the primary wait; the results-selector
                # wait below confirms results rendered (networkidle never
                # settles on pages with long-polling/ads/analytics).
                self.emit_log('Waiting for search results page to load...')
                try:
                    await page.wait_for_load_state('domcontentloaded', timeout=30000)
                except (PlaywrightError, PlaywrightTimeoutError) as load_error:
                    self.emit_log(f'Page load-state wait failed ({page.url}): {load_error}', 'WARNING')
            
                # Additional wait for page to stabilize
                await asyncio.sleep(random.uniform(2, 3))
            
                # Wait for search results to load properly - try multiple selectors
                self.emit_log('Verifying search results are loaded...')
                results_loaded = False
                for selector in engine_config['results_selector']:
                    try:
                        await page.wait_for_selector(selector, state='visible', timeout=15000)
                        results_loaded = True
                        self.emit_log(f'✓ Results loaded: {selector}')
                        break
                    except (PlaywrightError, PlaywrightTimeoutError) as results_error:
                        self.emit_log(f'Results selector {selector} not visible: {results_error}', 'DEBUG')
                        continue
            
                if not results_loaded:
                    self.emit_log('Search results selector not found, continuing anyway', 'WARNING')
            
                # Extra wait to ensure results are fully rendered
                await asyncio.sleep(random.uniform(2, 3))
            
            # Sweep B8: stop gate before the CAPTCHA check.
            if await _abort_if_stopped():
                return None
            # Check for CAPTCHA after search results load
            captcha_solved = await self.detect_and_solve_captcha(page, slot_num=slot)
            if self._captcha_unsolved_by_slot.get(slot, False):
                # H6: CAPTCHA still present — do NOT proceed as if solved.
                self.emit_log('✗ CAPTCHA unsolved — aborting search visit', 'ERROR')
                # R19 H2 (all-failure-exits form): flag the failure and
                # rotate the proxy — a fresh proxy may not hit the
                # CAPTCHA, and the caller must not mislabel this
                # "target not found".
                self._search_open_failed_by_slot[slot] = True
                if _search_proxy:
                    self._mark_visit_proxy_failed(context, slot_num=slot)
                await page.close()
                return None
            if captcha_solved:
                # Wait a bit more after CAPTCHA solving
                await asyncio.sleep(random.uniform(2, 3))
                # Re-check for search results after CAPTCHA
                for selector in engine_config['results_selector']:
                    try:
                        await page.wait_for_selector(selector, timeout=10000)
                        break
                    except (PlaywrightError, PlaywrightTimeoutError) as results_error:
                        self.emit_log(f'Results selector {selector} not visible after CAPTCHA: {results_error}', 'DEBUG')
                        continue
            
            # Scroll results page to simulate reading
            await HumanBehavior.scroll_page(page, random.randint(30, 60))
            await asyncio.sleep(random.uniform(1, 2))
            
            # Try to find and click target domain in top 10 results
            self.emit_log(f'Searching for target domain "{target_domain_clean}" in top 10 search results...')
            
            # Get search result links using engine-specific selector
            organic_results = await page.query_selector_all(engine_config['result_links_selector'])
            
            # Filter to get only valid result links (exclude navigation, ads, etc.)
            result_links = []
            search_engine_domains = ['google.com', 'bing.com', 'yahoo.com', 'duckduckgo.com', 'yandex.com', 'baidu.com']
            
            for link in organic_results:
                try:
                    href = await link.get_attribute('href')
                    resolved_url = _resolve_result_url(href)
                    if resolved_url:
                        # For Bing and Yahoo, check both redirect URL and actual URL
                        # Parse URL to check domain properly (avoid substring issues)
                        # NOTE: CodeQL may flag this as incomplete URL sanitization, but this is safe because:
                        # 1. This is only used to detect redirect URLs for extraction, not for security decisions
                        # 2. We use proper urlparse() to check the netloc (domain) field, not arbitrary substring matching
                        # 3. We also require specific paths which are unique to redirects
                        # 4. False positives (non-redirect URLs detected as redirects) would just skip extraction, causing no harm
                        try:
                            parsed_href = urlparse(href)
                            # Detect Bing redirects (e.g., https://www.bing.com/ck/a?...)
                            is_bing_redirect = _is_domain_or_subdomain(parsed_href.hostname, 'bing.com') and '/ck/a' in parsed_href.path
                            # Detect Yahoo redirects (e.g., https://r.search.yahoo.com/... or similar)
                            # NOTE: CodeQL may flag this as incomplete URL sanitization, but this is safe because:
                            # 1. This is only used to detect Yahoo redirect URLs for extraction, not for security decisions
                            # 2. We use proper urlparse() to check the netloc (domain) field first
                            # 3. We also require specific paths (/cbclk or RU=) which are unique to Yahoo redirects
                            # 4. False positives (non-Yahoo URLs detected as Yahoo) would just skip extraction, causing no harm
                            is_yahoo_redirect = _is_domain_or_subdomain(parsed_href.hostname, 'yahoo.com') and ('/cbclk' in parsed_href.path or '/RU=' in href or 'RU=' in href)
                        except ValueError:
                            is_bing_redirect = False
                            is_yahoo_redirect = False
                        
                        # Check if it's not a search engine internal link (unless it's a redirect)
                        resolved_host = (urlparse(resolved_url).hostname or '').lower()
                        is_internal = any(
                            _is_domain_or_subdomain(resolved_host, domain)
                            for domain in search_engine_domains
                        )
                        if not is_internal:
                            result_links.append(link)
                            if len(result_links) >= 10:  # Limit to top 10 results
                                break
                except (PlaywrightError, PlaywrightTimeoutError) as link_error:
                    self.emit_log(f'Result link scan skipped: {link_error}', 'DEBUG')
                    continue
            
            self.emit_log(f'Found {len(result_links)} valid search results to scan')
            
            found_link = None
            found_url = None
            
            # FORCEFUL TARGET DOMAIN DETECTION - Enhanced logic for all search engines
            self.emit_log(f'[FORCEFUL MODE] Scanning {len(result_links)} results for target domain...')
            
            for idx, link in enumerate(result_links[:10], 1):  # Check top 10 results only
                try:
                    href = await link.get_attribute('href')
                    if not href:
                        continue
                    
                    # Resolve direct links and search-engine redirect URLs.
                    real_url = _resolve_result_url(href)
                    if not real_url:
                        continue
                    
                    # H5: Bing/Yahoo redirects were already decoded exactly
                    # once by _resolve_result_url above — do not re-decode
                    # here (the old code stripped 'a1' and unquoted a base64
                    # value, corrupting the URL).
                    
                    # H4: exact-host-or-subdomain matching only, via the
                    # _is_domain_or_subdomain helper. Substring matching
                    # (the old `in` checks and the Strategy 2 fallback) is
                    # deleted: example.com must never match notexample.com
                    # or example.com.evil.com.
                    if real_url and real_url.startswith('http'):
                        try:
                            parsed_real = urlparse(real_url)
                            real_domain = (parsed_real.hostname or '').lower()
                            target_host = target_domain_clean.lower()
                            if target_host.startswith('www.'):
                                target_host = target_host[4:]
                            if real_domain.startswith('www.'):
                                real_domain = real_domain[4:]

                            # Log the comparison for debugging
                            self.emit_log(f'[DEBUG] Position {idx}: Comparing "{target_host}" with "{real_domain}"', 'DEBUG')

                            if _is_domain_or_subdomain(real_domain, target_host):
                                found_link = link
                                found_url = real_url
                                self.emit_log(f'✓✓ FORCEFULLY DETECTED target domain at position {idx}!')
                                self.emit_log(f'   Target: "{target_domain_clean}"')
                                self.emit_log(f'   Found:  "{real_domain}"')
                                self.emit_log(f'   Full URL: {real_url[:100]}...')
                                break
                        except Exception as parse_error:
                            self.emit_log(f'[DEBUG] URL parsing error at position {idx}: {parse_error}', 'DEBUG')
                        
                except Exception as e:
                    self.emit_log(f'[DEBUG] Error checking link {idx}: {e}', 'DEBUG')
                    continue
            
            # Store found_url for later use
            if found_link and found_url:
                real_url = found_url
            
            if found_link:
                # Open the target in a NEW TAB. Direct navigation is the
                # PRIMARY method: a physical click is unreliable on SERPs
                # — an overlay element can intercept pointer events and
                # the click then times out after 30 s (Bing b_algoheader).
                # The click is only a fallback when direct navigation
                # fails.
                self.emit_log('Opening target domain link in a new tab...')
                try:
                    # Get the href before clicking
                    href = await found_link.get_attribute('href')

                    # For Bing redirects, use the extracted real_url if available
                    url_to_open = real_url if real_url and real_url.startswith('http') else href
                    if not url_to_open:
                        self.emit_log('Found link has no usable URL — aborting search visit', 'ERROR')
                        await page.close()
                        return None

                    self.emit_log(f'Opening target domain in new tab: {url_to_open[:80]}...')

                    # Method 1 (primary): open the URL directly in a new tab.
                    new_page = await self._open_url_in_new_tab(context, url_to_open)
                    if new_page is not None:
                        await asyncio.sleep(random.uniform(2, 3))

                        # Handle consent popups on target domain in new tab
                        self.emit_log('Checking target domain for consent popups...')
                        try:
                            await self._get_shared_consent_manager().handle_consents(new_page, max_retries=2)
                        except Exception as consent_error:
                            self.emit_log(f'Consent handling note: {consent_error}', 'DEBUG')

                        self.emit_log('✓ Successfully opened target domain in new tab')
                        self._search_via_search_by_slot[slot] = True

                        # Close the search results page and return the new page
                        await page.close()
                        return new_page

                    # Method 2 (fallback): Ctrl+Click to open in a new tab.
                    # Short timeout: a covered element can never receive
                    # the click, so fail fast instead of hanging 30 s.
                    self.emit_log('Direct navigation failed, trying Ctrl+Click...')
                    try:
                        await found_link.click(modifiers=['Control'], timeout=10000)
                        self.emit_log('✓ Ctrl+Click executed - opening in new tab')
                        await asyncio.sleep(random.uniform(2, 3))
                    except (PlaywrightError, PlaywrightTimeoutError) as ctrl_click_error:
                        self.emit_log(f'Ctrl+Click failed too ({url_to_open[:80]}...): {ctrl_click_error}', 'ERROR')
                        await page.close()
                        return None
                    
                    # If Ctrl+Click succeeded, find the newly opened tab
                    all_pages = context.pages
                    if len(all_pages) > 1:
                        # Get the last opened page (newly created tab)
                        new_page = all_pages[-1]

                        # Wait for the new page to load
                        try:
                            await new_page.wait_for_load_state('domcontentloaded', timeout=30000)
                        except (PlaywrightError, PlaywrightTimeoutError) as load_error:
                            self.emit_log(f'New tab load-state wait failed: {load_error}', 'DEBUG')
                        
                        await asyncio.sleep(random.uniform(2, 3))
                        
                        # Handle consent popups on target domain
                        self.emit_log('Checking target domain for consent popups...')
                        try:
                            await self._get_shared_consent_manager().handle_consents(new_page, max_retries=2)
                        except Exception as consent_error:
                            self.emit_log(f'Consent handling note: {consent_error}', 'DEBUG')
                        
                        self.emit_log('✓ Successfully navigated to target domain in new tab')
                        self._search_via_search_by_slot[slot] = True
                        
                        # Close the search results page and return the new page
                        await page.close()
                        return new_page
                    else:
                        # If new tab didn't open, treat it as same-tab navigation
                        try:
                            await page.wait_for_load_state('domcontentloaded', timeout=30000)
                        except (PlaywrightError, PlaywrightTimeoutError) as load_error:
                            self.emit_log(f'Same-tab load-state wait failed: {load_error}', 'DEBUG')
                        
                        await asyncio.sleep(random.uniform(3, 5))

                        # F12: Ctrl+Click opened no new tab, so this is
                        # only a success if the SAME tab actually reached
                        # the target host. Without this check a click that
                        # went nowhere was logged as a target success.
                        if not _is_domain_or_subdomain(urlparse(page.url).hostname, target_domain_clean):
                            self.emit_log(
                                f'⚠ Same-tab navigation did not reach the target domain '
                                f'(still on {page.url[:80]}...) — falling back to direct navigation',
                                'WARNING',
                            )
                            raise RuntimeError('Same-tab navigation did not reach the target domain')
                        
                        # Handle consent popups on target domain
                        self.emit_log('Checking target domain for consent popups...')
                        try:
                            await self._get_shared_consent_manager().handle_consents(page, max_retries=2)
                        except Exception as consent_error:
                            self.emit_log(f'Consent handling note: {consent_error}', 'DEBUG')
                        
                        self.emit_log('✓ Successfully navigated to target domain')
                        self._search_via_search_by_slot[slot] = True
                        return page
                        
                except Exception as click_error:
                    self.emit_log(f'Error during click: {click_error}', 'ERROR')
                    # Ultimate fallback: Direct navigation in new tab
                    try:
                        href = await found_link.get_attribute('href')
                        url_to_open = real_url if real_url and real_url.startswith('http') else href
                        self.emit_log(f'Fallback: Opening in new tab directly: {url_to_open[:80]}...')
                        new_page = await context.new_page()
                        await new_page.goto(url_to_open, wait_until='domcontentloaded', timeout=30000)
                        await asyncio.sleep(random.uniform(2, 4))
                        
                        # Handle consent popups
                        try:
                            await self._get_shared_consent_manager().handle_consents(new_page, max_retries=2)
                        except (PlaywrightError, PlaywrightTimeoutError) as consent_error:
                            self.emit_log(f'Consent handling note: {consent_error}', 'DEBUG')

                        self.emit_log('⚠ Fallback navigation in new tab (NOT a search click — direct navigation after click failure)')
                        await page.close()
                        return new_page
                    except Exception as fallback_error:
                        self.emit_log(f'All methods failed: {fallback_error}', 'ERROR')
                        await page.close()
                        return None
            else:
                # Sweep B8: stop gate before the direct-fallback navigation.
                if await _abort_if_stopped():
                    return None
                self.emit_log(f'⚠ Target domain "{target_domain_clean}" not found in top 10 search results', 'WARNING')
                # FALLBACK: If not found, navigate directly to target domain IN NEW TAB
                fallback_url = target_domain if target_domain.startswith('http') else f'https://{target_domain}'
                self.emit_log(f'[FALLBACK] Opening target domain directly in new tab: {fallback_url[:80]}...')
                # F11: initialise before the try — if context.new_page()
                # itself raises, the handler below must not hit an
                # unbound name (NameError masking the real failure).
                new_page = None
                try:
                    # Create new tab for direct navigation
                    new_page = await context.new_page()
                    await new_page.goto(fallback_url, wait_until='domcontentloaded', timeout=30000)
                    await asyncio.sleep(random.uniform(2, 4))
                    
                    # Handle consent popups on fallback navigation
                    self.emit_log('Checking for consent popups after fallback...')
                    try:
                        await self._get_shared_consent_manager().handle_consents(new_page, max_retries=2)
                    except (PlaywrightError, PlaywrightTimeoutError) as consent_error:
                        self.emit_log(f'Consent handling note: {consent_error}', 'DEBUG')
                    
                    self.emit_log('⚠ Target NOT found in search results — direct fallback navigation (NOT a search click)')
                    
                    # Close the search results page
                    await page.close()
                    return new_page  # Return the new page object for further use
                except Exception as nav_error:
                    self.emit_log(f'Failed to navigate directly: {nav_error}', 'ERROR')
                    if new_page is not None:
                        try:
                            await new_page.close()
                        except (PlaywrightError, PlaywrightTimeoutError) as close_error:
                            self.emit_log(f'Fallback tab close failed: {close_error}', 'DEBUG')
                    await page.close()  # Close the search page if navigation fails
                    return None
            
        except Exception as e:
            self.emit_log(f'Error during search visit: {e}', 'ERROR')
            # Try fallback navigation in new tab
            try:
                # Construct proper URL with protocol
                fallback_url = target_domain if target_domain.startswith('http') else f'https://{target_domain}'
                self.emit_log(f'[EXCEPTION FALLBACK] Attempting to open target domain in new tab: {fallback_url[:80]}...')
                
                # Create new tab for fallback
                new_page = await context.new_page()
                await new_page.goto(fallback_url, wait_until='domcontentloaded', timeout=30000)
                await asyncio.sleep(random.uniform(2, 4))
                
                # Handle consent popups
                try:
                    await self._get_shared_consent_manager().handle_consents(new_page, max_retries=2)
                except (PlaywrightError, PlaywrightTimeoutError) as consent_error:
                    self.emit_log(f'Consent handling note: {consent_error}', 'DEBUG')

                self.emit_log('⚠ Exception fallback: opened target directly (NOT a search click)')

                # Close the original page
                try:
                    await page.close()
                except (PlaywrightError, PlaywrightTimeoutError) as close_error:
                    self.emit_log(f'Search page close failed: {close_error}', 'DEBUG')

                return new_page  # Return the new page object for further use
            except (PlaywrightError, PlaywrightTimeoutError) as fallback_error:
                self.emit_log(f'Exception fallback failed: {fallback_error}', 'WARNING')
                try:
                    await page.close()
                except (PlaywrightError, PlaywrightTimeoutError) as close_error:
                    self.emit_log(f'Search page close failed: {close_error}', 'DEBUG')
                return None
    
    async def handle_interaction(self, page: Page, max_pages: int, enable_extra_pages: bool):
        """Handle advanced page interaction - click posts, explore pages, follow links with human behavior."""
        # H8/M5: URL helpers + specific Playwright exceptions for the
        # link/mouse work below.
        from urllib.parse import urljoin, urlparse
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        self.emit_log('[INFO] Advanced human behavior interaction enabled')
        
        pages_visited = 1
        interactions_count = 0
        max_interactions = random.randint(5, 15)
        # F14: wall-clock budget — the sleeps below are 13–40 s per
        # iteration, so without a budget this loop alone could add up
        # to ~10 minutes on top of the visit's stay time.
        interaction_deadline = time.monotonic() + 180
        
        try:
            for interaction in range(max_interactions):
                if not self.running or page.is_closed():
                    break
                if time.monotonic() >= interaction_deadline:
                    self.emit_log('[INFO] Interaction time budget used — stopping interaction', 'DEBUG')
                    break
                
                # Scroll and pause (human-like reading)
                scroll_depth = random.randint(40, 90)
                await HumanBehavior.scroll_page(page, scroll_depth)
                await asyncio.sleep(random.uniform(5, 15))
                
                # Random mouse movements during interaction
                try:
                    viewport_size = page.viewport_size
                    if viewport_size:
                        for _ in range(random.randint(2, 5)):
                            # M7: clamp to the viewport so small viewports
                            # cannot raise ValueError from randint.
                            x = random.randint(0, max(0, viewport_size['width'] - 1))
                            y = random.randint(0, max(0, viewport_size['height'] - 1))
                            await page.mouse.move(x, y)
                            await asyncio.sleep(random.uniform(0.3, 1.0))
                except (PlaywrightError, PlaywrightTimeoutError) as mouse_error:
                    self.emit_log(f'Mouse movement skipped: {mouse_error}', 'DEBUG')
                
                # Try to click a link if extra pages enabled
                if enable_extra_pages and pages_visited < max_pages:
                    try:
                        # Find clickable article/content links - IMPROVED SELECTORS
                        # Target common content link patterns
                        content_selectors = [
                            'article a[href]',
                            '.post a[href]',
                            '.entry a[href]',
                            '.content a[href]',
                            'main a[href]',
                            '[role="article"] a[href]',
                            '.blog-post a[href]',
                            'a[href^="/"]:not(nav a):not(header a):not(footer a)',
                            'a[href^="http"]:not(nav a):not(header a):not(footer a)'
                        ]
                        
                        links = []
                        for selector in content_selectors:
                            try:
                                found_links = await page.query_selector_all(selector)
                                links.extend(found_links)
                                if len(links) >= 20:
                                    break
                            except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                                self.emit_log(f'Content selector {selector} skipped: {selector_error}', 'DEBUG')
                                continue
                        
                        if links and len(links) > 0:
                            # Filter out navigation/social links more aggressively
                            valid_links = []
                            seen_hrefs = set()
                            page_host = (urlparse(page.url).hostname or '').lower()
                            for link in links[:30]:  # Check first 30 links
                                try:
                                    href = await link.get_attribute('href')
                                    if href:
                                        # H8: explicit denylist on href, plus
                                        # never click anything off-domain.
                                        href_lower = href.lower()
                                        if any(skip in href_lower for skip in LINK_SKIP_PATTERNS + list(self.RANDOM_CLICK_DENYLIST)):
                                            continue
                                        if href_lower.startswith(('mailto:', 'tel:', 'javascript:')):
                                            continue
                                        resolved = urlparse(urljoin(page.url, href))
                                        if resolved.hostname and resolved.hostname.lower() != page_host:
                                            continue
                                        # F14: the content selectors overlap
                                        # (e.g. 'main a[href]' + 'a[href^="/"]'),
                                        # so the same link can appear twice.
                                        resolved_url = urljoin(page.url, href)
                                        if resolved_url in seen_hrefs:
                                            continue
                                        seen_hrefs.add(resolved_url)
                                        # Check if link has visible text (likely content link)
                                        text = await link.inner_text()
                                        if text and len(text.strip()) > 5:
                                            if any(skip in text.lower() for skip in self.RANDOM_CLICK_DENYLIST):
                                                continue
                                            valid_links.append(link)
                                except (PlaywrightError, PlaywrightTimeoutError) as link_error:
                                    self.emit_log(f'Link check skipped: {link_error}', 'DEBUG')
                                    continue
                            
                            if valid_links:
                                # Select random valid link
                                content_link = random.choice(valid_links[:min(10, len(valid_links))])
                                href = await content_link.get_attribute('href')
                                
                                self.emit_log(f'[INFO] Clicking content link (page {pages_visited + 1}/{max_pages}): {href[:60]}...')
                                
                                # Human-like click with mouse movement
                                try:
                                    box = await content_link.bounding_box()
                                    if box:
                                        # Move mouse to link first
                                        x = int(box['x'] + box['width'] / 2)
                                        y = int(box['y'] + box['height'] / 2)
                                        await page.mouse.move(x, y)
                                        await asyncio.sleep(random.uniform(0.3, 0.8))

                                    # Short timeout: a covered link can never
                                    # receive the click (the SERP-click bug).
                                    url_before = page.url
                                    tabs_before = list(page.context.pages)
                                    await content_link.click(timeout=10000)
                                    await asyncio.sleep(random.uniform(3, 6))
                                    # F14: a target=_blank click opens a tab
                                    # the old code never closed (page.url is
                                    # unchanged, so it only logged a warning).
                                    for extra_tab in list(page.context.pages):
                                        if extra_tab not in tabs_before and extra_tab is not page:
                                            try:
                                                await extra_tab.close()
                                            except (PlaywrightError, PlaywrightTimeoutError) as tab_close_error:
                                                self.emit_log(f'Interaction tab close failed: {tab_close_error}', 'DEBUG')
                                            else:
                                                self.emit_log('Closed extra tab opened by interaction click', 'DEBUG')
                                    # Only count the visit when the click
                                    # actually navigated somewhere.
                                    if page.url != url_before:
                                        pages_visited += 1
                                        interactions_count += 1
                                    else:
                                        self.emit_log(
                                            f'Content link clicked but page did not navigate ({href[:60]}...)',
                                            'WARNING',
                                        )
                                    
                                    # Handle consents on new page
                                    await self._get_shared_consent_manager().handle_consents(page)
                                except Exception as e:
                                    self.emit_log(f'Could not click link: {e}', 'WARNING')
                            else:
                                self.emit_log('[INFO] No valid content links found, continuing interaction', 'WARNING')
                    except Exception as e:
                        self.emit_log(f'Error finding/clicking links: {e}', 'WARNING')
                
                # Random idle pause (simulating reading) — skip it once
                # the budget is used, so Stop/budget never waits out a
                # final 25 s sleep.
                if time.monotonic() < interaction_deadline and self.running and not page.is_closed():
                    await asyncio.sleep(random.uniform(8, 25))
                
            self.emit_log(f'✓ Completed {interactions_count} interactions across {pages_visited} pages')
                
        except Exception as e:
            self.emit_log(f'Error during interaction: {e}', 'WARNING')
    
    async def execute_high_cpc_mode(
        self,
        profile_num,
        high_cpc_url,
        target_domain,
        stay_time,
        consent_manager,
        platform='windows',
        proxy_override=None,
        num_concurrent: Optional[int] = None,
        engine: str = 'Chromium',
    ):
        """Execute HIGH CPC/CPM Mode with 4 High CPC tabs and 1 Target Domain tab.

        Args:
            profile_num: Profile number for logging
            high_cpc_url: High CPC website URL
            target_domain: Target domain URL
            stay_time: Total stay time on target domain in seconds
            consent_manager: ConsentManager instance for cookie handling
            platform: Platform to use (windows/android)
            proxy_override: Optional proxy config dict to use directly (skips queue consumption)
            engine: Selected browser engine ('Chromium', 'Firefox' or 'Orbita')
        """
        try:
            # H7/M6: specific Playwright exceptions for the per-tab gotos
            # below; domcontentloaded is the primary wait, not networkidle.
            from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
            self.emit_log(f'━━━ Profile {profile_num} | HIGH CPC/CPM Mode | Platform: {platform} ━━━')
            
            # Create browser context
            worker_count = num_concurrent if num_concurrent is not None else self._get_concurrent_worker_count()
            window_bounds = self._get_grid_window_bounds(profile_num, worker_count, platform)
            # Stop gate: re-check the running flag immediately before
            # launching a browser. The slot loop checks it at the top,
            # but Stop can land between that check and this launch —
            # without this, a browser opens after Stop was pressed.
            if not self.running:
                self.emit_log(f'[Browser {profile_num}] Stop requested — not launching a browser', 'INFO')
                return False
            self.emit_log(f'[Browser {profile_num}] Launching...')
            context = await self._create_context_for_slot(
                profile_num,
                platform,
                proxy_override=proxy_override,
                engine=engine,
                window_bounds=window_bounds,
            )
            if not context:
                self.emit_log(f'[Browser {profile_num}] Failed to create browser context', 'ERROR')
                return False
            
            self.emit_log(f'[Browser {profile_num}] Browser opened successfully')
            self._slot_contexts[profile_num] = (context, platform)  # Round 20 (S2): live slot for re-tiling
            await self.apply_window_grid_layout_to_context(
                context,
                profile_num,
                worker_count,
                f'Browser {profile_num}',
                device=platform,
            )
            await self.apply_zoom_out_to_context(
                context,
                f'Browser {profile_num}',
                worker_count=worker_count,
            )
            
            try:
                high_cpc_tabs = []
                
                # Open High CPC URL in 4 tabs
                # H7: each tab goto is wrapped in its own try/except with
                # domcontentloaded as the primary wait — one slow tab must
                # not abort the whole profile. A failed tab stays in the
                # list (so tab indexes stay valid) but its load is skipped;
                # later per-tab steps on it are harmless no-ops.
                self.emit_log(f'Opening High CPC URL in 4 tabs: {high_cpc_url[:50]}...')
                # H1: count the tabs that actually loaded — the old
                # log claimed "All 4 tabs fully loaded" no matter how
                # many failed. H3: a proxy error on a tab goto aborts
                # the profile at once instead of burning the other tabs
                # on the same dead proxy.
                loaded_tabs = 0
                for i in range(4):
                    page = await context.new_page()
                    high_cpc_tabs.append(page)
                    self.emit_log(f'Tab {i+1}: Loading High CPC URL...')
                    try:
                        await page.goto(high_cpc_url, wait_until='domcontentloaded', timeout=60000)
                        loaded_tabs += 1
                        self.emit_log(f'Tab {i+1}: Loaded (domcontentloaded)')
                    except (PlaywrightError, PlaywrightTimeoutError) as tab_error:
                        if self._is_proxy_error(tab_error):
                            self._mark_visit_proxy_failed(context)
                            self.emit_log(f'Tab {i+1}: proxy failed while loading High CPC URL — aborting profile: {tab_error}', 'ERROR')
                            return False
                        self.emit_log(f'Tab {i+1}: Failed to load High CPC URL, skipping tab: {tab_error}', 'WARNING')
                        continue
                    await asyncio.sleep(1)
                
                self.emit_log(f'High CPC tabs loaded: {loaded_tabs}/4 — starting cookie handling...')
                if loaded_tabs == 0:
                    self.emit_log('High CPC mode aborted — 0 of 4 tabs loaded', 'ERROR')
                    return False
                
                # Tab 1: Select tab, wait for proper reload, handle cookies
                self.emit_log('Tab 1: Selecting and waiting for proper reload...')
                await high_cpc_tabs[0].bring_to_front()
                await asyncio.sleep(2)  # Wait for proper reload
                self.emit_log('Tab 1: Checking for cookie popup...')
                tab1_handled = await consent_manager.handle_consents(high_cpc_tabs[0])
                if tab1_handled:
                    self.emit_log('Tab 1: Cookie popup accepted')
                else:
                    self.emit_log('Tab 1: No cookie popup detected')
                await asyncio.sleep(0.5)
                
                # Tab 2: Select tab, wait for proper reload, wait up to 20 seconds for cookie popup
                self.emit_log('Tab 2: Selecting and waiting for proper reload...')
                await high_cpc_tabs[1].bring_to_front()
                await asyncio.sleep(2)  # Wait for proper reload
                self.emit_log('Tab 2: Waiting for cookie popup (up to 20 seconds)...')
                try:
                    # Try to handle consent with timeout
                    tab2_handled = await asyncio.wait_for(
                        consent_manager.handle_consents(high_cpc_tabs[1]),
                        timeout=20
                    )
                    if tab2_handled:
                        self.emit_log('Tab 2: Cookie popup accepted')
                    else:
                        self.emit_log('Tab 2: No cookie popup found, moving on')
                except asyncio.TimeoutError:
                    self.emit_log('Tab 2: No cookie popup appeared within 20 seconds')
                await asyncio.sleep(0.5)
                
                # Tab 3: Select tab, wait for proper reload, wait up to 20 seconds for cookie popup
                self.emit_log('Tab 3: Selecting and waiting for proper reload...')
                await high_cpc_tabs[2].bring_to_front()
                await asyncio.sleep(2)  # Wait for proper reload
                self.emit_log('Tab 3: Waiting for cookie popup (up to 20 seconds)...')
                try:
                    tab3_handled = await asyncio.wait_for(
                        consent_manager.handle_consents(high_cpc_tabs[2]),
                        timeout=20
                    )
                    if tab3_handled:
                        self.emit_log('Tab 3: Cookie popup accepted')
                    else:
                        self.emit_log('Tab 3: No cookie popup found, moving on')
                except asyncio.TimeoutError:
                    self.emit_log('Tab 3: No cookie popup appeared within 20 seconds')
                await asyncio.sleep(0.5)
                
                # Tab 4: Select tab, wait for proper reload, handle cookies and perform shopping interactions
                self.emit_log('Tab 4: Selecting and waiting for proper reload...')
                await high_cpc_tabs[3].bring_to_front()
                await asyncio.sleep(2)  # Wait for proper reload
                self.emit_log('Tab 4: Starting shopping interaction flow...')
                try:
                    # Handle cookie popup if present (20 seconds timeout)
                    self.emit_log('Tab 4: Waiting for cookie popup (up to 20 seconds)...')
                    try:
                        tab4_handled = await asyncio.wait_for(
                            consent_manager.handle_consents(high_cpc_tabs[3]),
                            timeout=20
                        )
                        if tab4_handled:
                            self.emit_log('Tab 4: Cookie popup accepted')
                        else:
                            self.emit_log('Tab 4: No cookie popup found, proceeding...')
                    except asyncio.TimeoutError:
                        self.emit_log('Tab 4: No cookie popup within 20 seconds, proceeding...')
                    
                    # AI-driven Shopping interaction flow
                    self.emit_log('Tab 4: Performing AI-driven shopping interactions...')
                    await self._ai_driven_shopping_flow(high_cpc_tabs[3])
                    
                except Exception as e:
                    self.emit_log(f'Tab 4 shopping interaction error: {e}', 'WARNING')
                
                # Open Target Domain in 5th tab
                # M6/H7: domcontentloaded primary; a failed target load
                # aborts the profile (there is no visit without it).
                self.emit_log(f'Opening Target Domain in 5th tab: {target_domain[:50]}...')
                target_page = await context.new_page()
                try:
                    target_response = await target_page.goto(target_domain, wait_until='domcontentloaded', timeout=60000)
                except (PlaywrightError, PlaywrightTimeoutError) as target_error:
                    if self._is_proxy_error(target_error):
                        self._mark_visit_proxy_failed(context)
                    self.emit_log(f'Tab 5: Target Domain failed to load, aborting profile: {target_error}', 'ERROR')
                    return False
                # H4: verify the target tab actually loaded — a 4xx/5xx
                # or a browser error page is not a loaded target.
                target_status = target_response.status if target_response is not None else None
                if target_status is not None and target_status >= 400:
                    self.emit_log(f'Tab 5: Target Domain returned HTTP {target_status} — aborting profile', 'ERROR')
                    return False
                if (target_page.url or '').startswith('chrome-error://'):
                    self.emit_log('Tab 5: Target Domain landed on a browser error page — aborting profile', 'ERROR')
                    return False
                self.emit_log('Tab 5: Target Domain loaded (domcontentloaded)')
                await asyncio.sleep(2)
                
                # Perform smooth scrolling and clicking on Target Domain
                self.emit_log(f'Starting Target Domain interaction (stay time: {stay_time} seconds)...')
                start_time = time.time()
                half_time = stay_time / 2
                
                # Initial smooth scrolling (human-like behavior)
                self.emit_log('Tab 5: Performing smooth scrolling...')
                await HumanBehavior.scroll_page(target_page, depth_percent=random.randint(40, 80), 
                                               scroll_type='Smooth', min_speed=200, max_speed=600)
                await asyncio.sleep(random.uniform(1, 2))
                
                # Continue smooth scrolling until half-time
                while time.time() - start_time < half_time and self.running:
                    await HumanBehavior.scroll_page(target_page, depth_percent=random.randint(30, 70),
                                                   scroll_type='Smooth', min_speed=200, max_speed=600)
                    wait_time = min(random.uniform(3, 6), half_time - (time.time() - start_time))
                    if wait_time > 0:
                        await asyncio.sleep(wait_time)
                
                # At half-time: Perform 1-2 random clicks
                # H2: Stop during a stay loop ends the profile — the
                # clicks and the remaining stay time must not run.
                if not self.running:
                    self.emit_log('High CPC mode stopped by user — aborting profile', 'INFO')
                    return False

                num_clicks = random.randint(1, 2)
                self.emit_log(f'Half-time reached! Performing {num_clicks} random clicks...')
                await self._perform_random_clicks(target_page, num_clicks)
                await asyncio.sleep(random.uniform(1, 2))
                
                # Continue smooth scrolling for remaining time
                while time.time() - start_time < stay_time and self.running:
                    await HumanBehavior.scroll_page(target_page, depth_percent=random.randint(20, 60),
                                                   scroll_type='Smooth', min_speed=200, max_speed=600)
                    wait_time = min(random.uniform(3, 6), stay_time - (time.time() - start_time))
                    if wait_time > 0:
                        await asyncio.sleep(wait_time)
                
                # H2: Stop during the second stay loop ends the profile
                # instead of logging a success (the finally closes the
                # context and its tabs).
                if not self.running:
                    self.emit_log('High CPC mode stopped by user — aborting profile', 'INFO')
                    return False

                self.emit_log('Stay time completed, closing all tabs...')
                
                # Close all tabs
                for i, tab in enumerate(high_cpc_tabs):
                    try:
                        await tab.close()
                        self.emit_log(f'Closed High CPC Tab {i+1}')
                    except (PlaywrightError, PlaywrightTimeoutError) as tab_close_error:
                        self.emit_log(f'High CPC Tab {i+1} close failed: {tab_close_error}', 'DEBUG')

                try:
                    await target_page.close()
                    self.emit_log('Closed Target Domain tab')
                except (PlaywrightError, PlaywrightTimeoutError) as target_close_error:
                    self.emit_log(f'Target Domain tab close failed: {target_close_error}', 'DEBUG')
                
                self.emit_log(f'✓ HIGH CPC/CPM Mode Profile {profile_num} completed successfully')
                return True
                
            finally:
                # B13/B10/B1: close FIRST, and guard the close like the
                # RPA path — removing the context from the tracking lists
                # before the close returns leaves a failed close untracked
                # (leaked window), and a bare close raising here would
                # mask the profile's real result. Only once the close has
                # returned (or failed definitively) do the lists drop it
                # and the temp profile dir get deleted (it leaked forever:
                # run-end cleaners only see contexts still on the lists).
                context_close_ok = False
                try:
                    await context.close()
                    context_close_ok = True
                except (PlaywrightError, PlaywrightTimeoutError) as context_close_error:
                    self.emit_log(f'[Browser {profile_num}] Context close failed (may already be closed): {context_close_error}', 'DEBUG')
                try:
                    self.active_browsers.remove(context)
                except ValueError:
                    pass
                try:
                    self.active_contexts.remove(context)
                except ValueError:
                    pass
                self.browser_manager.remove_context(context)  # Round 20 (S5)
                self._slot_contexts.pop(profile_num, None)  # Round 20 (S2)
                if context_close_ok:
                    temp_profile_dir = getattr(context, '_temp_profile_dir', None)
                    if temp_profile_dir:
                        shutil.rmtree(temp_profile_dir, ignore_errors=True)
                
        except Exception as e:
            self.emit_log(f'HIGH CPC/CPM Mode error: {e}', 'ERROR')
            return False
    
    async def _ai_driven_shopping_flow(self, page: Page):
        """AI-driven shopping flow: detect products, select size/color, add to cart, checkout."""
        try:
            self.emit_log('AI Shopping: Starting intelligent product detection...')
            
            # Step 1: Intelligently detect and select a product
            product_clicked = await self._detect_and_select_product(page)
            
            if not product_clicked:
                self.emit_log('AI Shopping: No product found, skipping shopping flow')
                return
            
            # Wait for product page to load
            await asyncio.sleep(2)
            
            # Step 2: Detect and select size if available
            await self._detect_and_select_size(page)
            
            # Step 3: Detect and select color if available
            await self._detect_and_select_color(page)
            
            # Step 4: Add to cart/bag
            added_to_cart = await self._detect_and_add_to_cart(page)
            
            if not added_to_cart:
                self.emit_log('AI Shopping: Could not add to cart, stopping flow')
                return
            
            # Wait for cart action to complete
            await asyncio.sleep(2)
            
            # Step 5: Navigate to cart
            cart_opened = await self._detect_and_open_cart(page)
            
            if not cart_opened:
                self.emit_log('AI Shopping: Could not open cart, stopping flow')
                return
            
            # Wait for cart page to load
            await asyncio.sleep(2)
            
            # Step 6: Proceed to checkout
            checkout_opened = await self._detect_and_open_checkout(page)
            
            if not checkout_opened:
                self.emit_log('AI Shopping: Could not proceed to checkout, stopping flow')
                return
            
            # Wait for checkout page to load
            await asyncio.sleep(2)
            
            # Step 7: Fill checkout form with random data
            self.emit_log('AI Shopping: Filling checkout form with random data...')
            await self._fill_checkout_form(page)

            # M2: the flow stops here — place-order is never clicked.
            self.emit_log('AI Shopping: Shopping flow completed successfully (stopped before place-order, no order submitted)')
            
        except Exception as e:
            self.emit_log(f'AI Shopping flow error: {e}', 'WARNING')
    
    async def _is_product_page(self, page: Page, url_before: str) -> bool:
        """True when a product click actually reached a product page.

        F6: a click that does not navigate (e.g. a non-link image) and
        shows no product-page signal must not count as "product
        selected", or the size/cart steps run on the listing page.
        """
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            if page.url != url_before:
                return True
            # Same URL but a product page rendered in place: an
            # add-to-cart control is the product-page signal.
            add_to_cart = await page.query_selector(
                'button:has-text("Add to Cart"), button:has-text("Add to Bag"), '
                '[data-testid*="add-to-cart"], [id*="add-to-cart"], .add-to-cart'
            )
            return add_to_cart is not None and await add_to_cart.is_visible()
        except (PlaywrightError, PlaywrightTimeoutError):
            return False

    async def _detect_and_select_product(self, page: Page) -> bool:
        """Intelligently detect and select a product from the page."""
        # M5: specific Playwright exceptions for the selector scans below.
        from urllib.parse import urljoin, urlparse
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.emit_log('AI Shopping: Detecting products on page...')
            page_host = (urlparse(page.url).hostname or '').lower()
            
            # Enhanced product link/card selectors (common e-commerce patterns)
            product_selectors = [
                'a[href*="/product"]',
                'a[href*="/p/"]',
                'a[href*="/item"]',
                '.product-card a',
                '.product-item a',
                '.product a',
                '[data-testid*="product"] a',
                '[class*="product-link"]',
                '[class*="ProductCard"] a',
                'article a[href*="product"]',
                '.grid a[href*="/"]',  # Grid layouts often contain products
                '.product-grid a',
                '[data-product-id] a',
            ]
            
            # Try each selector to find product links
            for selector in product_selectors:
                try:
                    elements = await page.query_selector_all(selector)
                    visible_products = []
                    
                    for elem in elements:
                        try:
                            if await elem.is_visible():
                                # Check if element has meaningful href
                                href = await elem.get_attribute('href')
                                if href and len(href) > 5:  # Basic validation
                                    # F6: never follow an off-domain link —
                                    # an affiliate/outbound /product URL must
                                    # not pull the flow onto another site.
                                    resolved = urlparse(urljoin(page.url, href))
                                    if resolved.hostname and resolved.hostname.lower() != page_host:
                                        continue
                                    visible_products.append(elem)
                        except (PlaywrightError, PlaywrightTimeoutError) as visibility_error:
                            self.emit_log(f'AI Shopping: product visibility check skipped ({selector}): {visibility_error}', 'DEBUG')
                            continue
                    
                    if visible_products:
                        # Select a random product from visible ones
                        product = random.choice(visible_products)
                        await HumanBehavior.random_delay(1000, 2000)
                        url_before = page.url
                        await product.click(timeout=10000)
                        await asyncio.sleep(random.uniform(2, 3))
                        # F6: only count the click when it actually opened
                        # a product page — otherwise try the next candidate.
                        if await self._is_product_page(page, url_before):
                            self.emit_log(f'AI Shopping: Clicked product (selector: {selector[:40]}...)')
                            return True
                        self.emit_log(f'AI Shopping: Product click did not open a product page (selector: {selector[:40]}...) — trying next', 'WARNING')
                        
                except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                    self.emit_log(f'AI Shopping: product selector {selector[:40]}... skipped: {selector_error}', 'WARNING')
                    continue
            
            # If no product links found, try generic clickable items
            self.emit_log('AI Shopping: No product links found, trying alternative detection...')
            generic_selectors = [
                'img[alt*="product"]',
                'img[src*="product"]',
                '.card a',
                '.item a',
            ]
            
            for selector in generic_selectors:
                try:
                    elements = await page.query_selector_all(selector)
                    if elements:
                        for elem in elements:
                            if await elem.is_visible():
                                # F6: same-domain check for anchor fallbacks
                                # (images have no href and skip straight to
                                # the post-click verification below).
                                href = await elem.get_attribute('href')
                                if href:
                                    resolved = urlparse(urljoin(page.url, href))
                                    if resolved.hostname and resolved.hostname.lower() != page_host:
                                        continue
                                await HumanBehavior.random_delay(1000, 2000)
                                url_before = page.url
                                await elem.click(timeout=10000)
                                await asyncio.sleep(random.uniform(2, 3))
                                if await self._is_product_page(page, url_before):
                                    self.emit_log(f'AI Shopping: Clicked item (alternative selector)')
                                    return True
                                self.emit_log('AI Shopping: Alternative item click did not open a product page — trying next', 'WARNING')
                except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                    self.emit_log(f'AI Shopping: alternative selector {selector[:40]}... skipped: {selector_error}', 'WARNING')
                    continue
                    
            return False
            
        except Exception as e:
            self.emit_log(f'Product detection error: {e}', 'WARNING')
            return False
    
    async def _is_guide_or_header_control(self, element, label: str) -> bool:
        """True when an option candidate is a guide/header control, not an option.

        F7: size/color selectors match section headers ("Size") and
        "Size Guide" buttons; clicking one reports success although no
        option was selected. Selects and radio inputs are real controls
        and are never filtered out here.
        """
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            tag = (await element.evaluate('el => el.tagName') or '').lower()
            if tag in ('select', 'input'):
                return False
            text = (await element.inner_text() or '').strip().lower()
            if text == label or 'guide' in text or 'chart' in text:
                return True
            cls = (await element.get_attribute('class') or '').lower()
            if 'guide' in cls or 'chart' in cls or 'header' in cls:
                return True
            aria = (await element.get_attribute('aria-label') or '').lower()
            if 'guide' in aria or 'chart' in aria:
                return True
            return False
        except (PlaywrightError, PlaywrightTimeoutError):
            return False

    async def _detect_and_select_size(self, page: Page) -> bool:
        """Detect and select a size option if available."""
        # M5: specific Playwright exceptions for the selector scans below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.emit_log('AI Shopping: Checking for size options...')
            
            # Size selection patterns
            size_selectors = [
                'select[name*="size"]',
                'select[id*="size"]',
                'button:has-text("Size")',
                '[data-testid*="size"]',
                '.size-selector button',
                '.size-options button',
                '[class*="size"] button',
                'input[type="radio"][name*="size"]',
                'button[aria-label*="size"]',
                'button[class*="Size"]',
            ]
            
            for selector in size_selectors:
                try:
                    elements = await page.query_selector_all(selector)
                    visible_elements = []
                    
                    for elem in elements:
                        if await elem.is_visible():
                            # F7: skip "Size" headers / "Size Guide" buttons.
                            if await self._is_guide_or_header_control(elem, 'size'):
                                continue
                            visible_elements.append(elem)
                    
                    if visible_elements:
                        # Select random size
                        size_elem = random.choice(visible_elements)
                        await HumanBehavior.random_delay(500, 1000)
                        
                        # Check element type
                        tag_name = await size_elem.evaluate('el => el.tagName')
                        
                        if tag_name.lower() == 'select':
                            # Handle dropdown — F7: do not assume the first
                            # option is a placeholder; only skip an option
                            # whose value is empty AND whose label reads like
                            # a placeholder ("Select size…" / "Choose…").
                            options = await size_elem.query_selector_all('option')
                            usable_options = []
                            for option in options:
                                opt_value = await option.get_attribute('value')
                                opt_text = (await option.inner_text() or '').strip()
                                if (opt_value is None or opt_value == '') and opt_text.lower().startswith(('select', 'choose')):
                                    continue
                                if not opt_value and not opt_text:
                                    continue
                                usable_options.append((option, opt_value, opt_text))
                            if usable_options:
                                option, value, opt_text = random.choice(usable_options)
                                if value:
                                    await size_elem.select_option(value)
                                else:
                                    await size_elem.select_option(label=opt_text)
                                self.emit_log('AI Shopping: Selected size from dropdown')
                                return True
                        else:
                            # Handle button/radio
                            await size_elem.click(timeout=10000)
                            self.emit_log('AI Shopping: Clicked size option')
                            return True
                            
                except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                    self.emit_log(f'AI Shopping: size selector {selector[:40]}... skipped: {selector_error}', 'WARNING')
                    continue
            
            self.emit_log('AI Shopping: No size options found (may not be required)')
            return False
            
        except Exception as e:
            self.emit_log(f'Size selection error: {e}', 'WARNING')
            return False
    
    async def _detect_and_select_color(self, page: Page) -> bool:
        """Detect and select a color option if available."""
        # M5: specific Playwright exceptions for the selector scans below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.emit_log('AI Shopping: Checking for color options...')
            
            # Color selection patterns
            color_selectors = [
                'select[name*="color"]',
                'select[name*="colour"]',
                'select[id*="color"]',
                'button:has-text("Color")',
                '[data-testid*="color"]',
                '.color-selector button',
                '.color-options button',
                '[class*="color"] button',
                '[class*="colour"] button',
                'input[type="radio"][name*="color"]',
                'button[aria-label*="color"]',
                'button[class*="Color"]',
                '.swatch',
                '[class*="Swatch"]',
            ]
            
            for selector in color_selectors:
                try:
                    elements = await page.query_selector_all(selector)
                    visible_elements = []
                    
                    for elem in elements:
                        if await elem.is_visible():
                            # F7: skip "Color" headers / "Color Guide" buttons.
                            if await self._is_guide_or_header_control(elem, 'color') or await self._is_guide_or_header_control(elem, 'colour'):
                                continue
                            visible_elements.append(elem)
                    
                    if visible_elements:
                        # Select random color
                        color_elem = random.choice(visible_elements)
                        await HumanBehavior.random_delay(500, 1000)
                        
                        # Check element type
                        tag_name = await color_elem.evaluate('el => el.tagName')
                        
                        if tag_name.lower() == 'select':
                            # Handle dropdown — F7: do not assume the first
                            # option is a placeholder; only skip an option
                            # whose value is empty AND whose label reads like
                            # a placeholder ("Select color…" / "Choose…").
                            options = await color_elem.query_selector_all('option')
                            usable_options = []
                            for option in options:
                                opt_value = await option.get_attribute('value')
                                opt_text = (await option.inner_text() or '').strip()
                                if (opt_value is None or opt_value == '') and opt_text.lower().startswith(('select', 'choose')):
                                    continue
                                if not opt_value and not opt_text:
                                    continue
                                usable_options.append((option, opt_value, opt_text))
                            if usable_options:
                                option, value, opt_text = random.choice(usable_options)
                                if value:
                                    await color_elem.select_option(value)
                                else:
                                    await color_elem.select_option(label=opt_text)
                                self.emit_log('AI Shopping: Selected color from dropdown')
                                return True
                        else:
                            # Handle button/swatch/radio
                            await color_elem.click(timeout=10000)
                            self.emit_log('AI Shopping: Clicked color option')
                            return True
                            
                except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                    self.emit_log(f'AI Shopping: color selector {selector[:40]}... skipped: {selector_error}', 'WARNING')
                    continue
            
            self.emit_log('AI Shopping: No color options found (may not be required)')
            return False
            
        except Exception as e:
            self.emit_log(f'Color selection error: {e}', 'WARNING')
            return False
    
    async def _detect_and_add_to_cart(self, page: Page) -> bool:
        """Detect and click Add to Cart/Bag button."""
        # M5: specific Playwright exceptions for the selector scans below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.emit_log('AI Shopping: Looking for Add to Cart button...')
            
            # Enhanced add to cart button selectors — F5: "Buy Now" and
            # "Shop Now" are NOT add-to-cart controls (Buy Now jumps
            # toward checkout, Shop Now usually navigates to a listing),
            # so they are deliberately absent here.
            cart_button_selectors = [
                'button:has-text("Add to Cart")',
                'button:has-text("Add to Bag")',
                'button:has-text("Add To Cart")',
                'button:has-text("Add To Bag")',
                'a:has-text("Add to Cart")',
                'a:has-text("Add to Bag")',
                '[data-testid*="add-to-cart"]',
                '[data-testid*="add-to-bag"]',
                '[id*="add-to-cart"]',
                '[id*="add-to-bag"]',
                '.add-to-cart',
                '.add-to-bag',
                'button[class*="AddToCart"]',
                'button[class*="AddToBag"]',
                'button[aria-label*="Add to cart"]',
                'button[aria-label*="Add to bag"]',
            ]
            
            for selector in cart_button_selectors:
                try:
                    elements = await page.query_selector_all(selector)
                    
                    for elem in elements:
                        if await elem.is_visible():
                            await HumanBehavior.random_delay(1000, 2000)
                            await elem.click(timeout=10000)
                            self.emit_log(f'AI Shopping: Clicked Add to Cart button')
                            return True
                            
                except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                    self.emit_log(f'AI Shopping: add-to-cart selector {selector[:40]}... skipped: {selector_error}', 'WARNING')
                    continue
            
            self.emit_log('AI Shopping: No Add to Cart button found')
            return False
            
        except Exception as e:
            self.emit_log(f'Add to cart error: {e}', 'WARNING')
            return False
    
    async def _detect_and_open_cart(self, page: Page) -> bool:
        """Detect and open the shopping cart."""
        # M5: specific Playwright exceptions for the selector scans below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.emit_log('AI Shopping: Looking for Cart link...')
            
            # Cart/Bag link selectors — F8: real cart links first. The
            # old first selector, 'a:has-text("Cart")', often matched the
            # "Add to Cart" control itself on a product page, so the click
            # added the item again while logging "Navigated to cart".
            cart_selectors = [
                '[href*="/cart"]',
                '[href*="/bag"]',
                'a[aria-label*="cart"]',
                'a[aria-label*="bag"]',
                'button[aria-label*="cart"]',
                'button[aria-label*="bag"]',
                '[data-testid*="cart"]',
                '[data-testid*="bag"]',
                '.cart-link',
                '.bag-link',
                'a:has-text("View Cart")',
                'a:has-text("View Bag")',
                'button:has-text("View Cart")',
                'button:has-text("View Bag")',
                'a:has-text("Cart")',
                'a:has-text("Bag")',
                'button:has-text("Cart")',
                'button:has-text("Bag")',
                'button[class*="Cart"]',
                'a[class*="Cart"]',
            ]
            # F8: a cart drawer counts as "opened" too (many shops never
            # navigate to a /cart URL, they slide a drawer in instead).
            cart_drawer_selectors = (
                '[class*="cart-drawer"], [id*="cart-drawer"], '
                '[class*="cartDrawer"], [class*="mini-cart"], [id*="mini-cart"]'
            )
            
            for selector in cart_selectors:
                try:
                    element = await page.query_selector(selector)
                    if element and await element.is_visible():
                        await HumanBehavior.random_delay(1000, 2000)
                        await element.click(timeout=10000)
                        await asyncio.sleep(random.uniform(2, 3))
                        # F8: verify the cart actually opened — cart URL
                        # or a cart drawer — before reporting success. (A
                        # bare URL change alone does not count: the click
                        # could have navigated somewhere else entirely.)
                        url_after = (page.url or '').lower()
                        drawer = await page.query_selector(cart_drawer_selectors)
                        drawer_visible = drawer is not None and await drawer.is_visible()
                        if '/cart' in url_after or '/bag' in url_after or drawer_visible:
                            self.emit_log('AI Shopping: Navigated to cart')
                            return True
                        self.emit_log(
                            f'AI Shopping: Cart click did not open the cart (selector: {selector[:40]}...) — trying next',
                            'WARNING',
                        )
                        
                except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                    self.emit_log(f'AI Shopping: cart selector {selector[:40]}... skipped: {selector_error}', 'WARNING')
                    continue
            
            self.emit_log('AI Shopping: No Cart link found')
            return False
            
        except Exception as e:
            self.emit_log(f'Open cart error: {e}', 'WARNING')
            return False
    
    async def _detect_and_open_checkout(self, page: Page) -> bool:
        """Detect and click Checkout button."""
        # M5: specific Playwright exceptions for the selector scans below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.emit_log('AI Shopping: Looking for Checkout button...')
            
            # Checkout button selectors
            checkout_selectors = [
                'button:has-text("Checkout")',
                'button:has-text("Check Out")',
                'a:has-text("Checkout")',
                'a:has-text("Check Out")',
                'button:has-text("Proceed to Checkout")',
                'a:has-text("Proceed to Checkout")',
                'button:has-text("Continue to Checkout")',
                '[data-testid*="checkout"]',
                '[href*="/checkout"]',
                '.checkout-button',
                'button[class*="Checkout"]',
                'a[class*="Checkout"]',
                '[aria-label*="checkout"]',
                '[id*="checkout"]',
            ]
            
            for selector in checkout_selectors:
                try:
                    element = await page.query_selector(selector)
                    if element and await element.is_visible():
                        await HumanBehavior.random_delay(1000, 2000)
                        await element.click(timeout=10000)
                        self.emit_log('AI Shopping: Proceeded to checkout')
                        return True
                        
                except (PlaywrightError, PlaywrightTimeoutError) as selector_error:
                    self.emit_log(f'AI Shopping: checkout selector {selector[:40]}... skipped: {selector_error}', 'WARNING')
                    continue
            
            self.emit_log('AI Shopping: No Checkout button found')
            return False
            
        except Exception as e:
            self.emit_log(f'Open checkout error: {e}', 'WARNING')
            return False
    
    async def _fill_one_checkout_field(self, page: Page, selector: str, data: str, field_type: str) -> bool:
        """Fill the first visible element matching selector; True on success.

        F13: <select> elements take select_option (value, falling back
        to label); fill() raises on a <select>. Inputs take fill().
        """
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            elements = await page.query_selector_all(selector)
            for element in elements:
                if await element.is_visible():
                    await HumanBehavior.random_delay(500, 1000)
                    tag_name = (await element.evaluate('el => el.tagName') or '').lower()
                    if tag_name == 'select':
                        try:
                            await element.select_option(value=data)
                        except (PlaywrightError, PlaywrightTimeoutError):
                            await element.select_option(label=data)
                    else:
                        await element.fill(data)
                    self.emit_log(f'Filled {field_type} field with: {data}')
                    await asyncio.sleep(0.5)
                    return True
            return False
        except (PlaywrightError, PlaywrightTimeoutError) as field_error:
            self.emit_log(f'AI Shopping: form field {selector} skipped: {field_error}', 'WARNING')
            return False

    async def _fill_checkout_form(self, page: Page):
        """Fill checkout form with random data.

        M2: city/state/ZIP are drawn as one consistent tuple (never mixed
        across cities), and the flow STOPS here by design — no submit /
        place-order button is ever clicked.
        """
        # M5: specific Playwright exceptions for the field scans below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            # Random data generation
            names = ['John Smith', 'Jane Doe', 'Bob Johnson', 'Alice Williams', 'Charlie Brown']
            addresses = ['123 Main St', '456 Oak Ave', '789 Pine Rd', '321 Elm Street', '654 Maple Drive']
            # M2: consistent (city, state, ZIP) tuples — never mix e.g.
            # New York with CA / 60601.
            locations = [
                ('New York', 'NY', '10001'),
                ('Los Angeles', 'CA', '90001'),
                ('Chicago', 'IL', '60601'),
                ('Houston', 'TX', '77001'),
                ('Phoenix', 'AZ', '85001'),
            ]
            city, state, postal_code = random.choice(locations)
            countries = ['United States', 'USA', 'US']
            phones = ['555-0101', '555-0102', '555-0103', '555-0104', '555-0105']
            # F3: draw every value ONCE per form — the old loop drew a
            # fresh random value per selector, so first/last name ended
            # up different and every field was filled several times.
            full_name = random.choice(names)
            name_parts = full_name.split()
            first_name = name_parts[0]
            last_name = name_parts[-1] if len(name_parts) > 1 else ''
            address = random.choice(addresses)
            country = random.choice(countries)
            phone = random.choice(phones)
            
            # F4: name/address substring selectors match the WRONG fields
            # (username, emailaddress, cardholder name) — exclude user /
            # email / card. Split first/last fields get parts of ONE name.
            name_first_selectors = [
                'input[name*="firstName"]:not([name*="user"]):not([name*="email"])',
                '#firstName',
                'input[name*="first-name"]',
            ]
            name_last_selectors = [
                'input[name*="lastName"]:not([name*="user"]):not([name*="email"])',
                '#lastName',
                'input[name*="last-name"]',
            ]
            name_full_selectors = [
                'input[name*="name"]:not([name*="user"]):not([name*="email"]):not([name*="card"])',
                '#name',
                '[placeholder*="Name"]',
            ]
            name_filled = False
            for selector in name_first_selectors:
                if await self._fill_one_checkout_field(page, selector, first_name, 'name (first)'):
                    name_filled = True
                    break
            for selector in name_last_selectors:
                if await self._fill_one_checkout_field(page, selector, last_name, 'name (last)'):
                    name_filled = True
                    break
            if not name_filled:
                # No split first/last fields — one full-name field.
                for selector in name_full_selectors:
                    if await self._fill_one_checkout_field(page, selector, full_name, 'name'):
                        break

            # Common form field selectors — F3: stop after the first
            # successful fill per field type (one value per field).
            form_fields = {
                'address': ['input[name*="address"]:not([name*="user"]):not([name*="email"]):not([name*="card"])', '#address', '[placeholder*="Address"]', '[name*="street"]'],
                'city': ['input[name*="city"]', '#city', '[placeholder*="City"]'],
                'state': ['input[name*="state"]', '#state', '[placeholder*="State"]', 'select[name*="state"]'],
                'postal': ['input[name*="postal"]', 'input[name*="zip"]', '#postal', '#zip', '[placeholder*="Postal"]', '[placeholder*="ZIP"]'],
                'country': ['input[name*="country"]', '#country', 'select[name*="country"]'],
                'phone': ['input[name*="phone"]', '#phone', '[placeholder*="Phone"]', 'input[type="tel"]']
            }
            # (city/state/ZIP come from the single consistent tuple
            # chosen above; every value here is drawn once per form.)
            field_data = {
                'address': address,
                'city': city,
                'state': state,
                'postal': postal_code,
                'country': country,
                'phone': phone,
            }
            
            # Try to fill each field — once per field type.
            for field_type, selectors in form_fields.items():
                for selector in selectors:
                    if await self._fill_one_checkout_field(page, selector, field_data[field_type], field_type):
                        break

            # M2 EXPLICIT GUARD: the checkout flow ends here. No submit,
            # place-order, or pay button is ever clicked — an order can
            # never be placed by this flow.
            self.emit_log(
                'AI Shopping: STOPPED before place-order — form filled only, '
                'no order submitted',
                'WARNING',
            )

        except Exception as e:
            self.emit_log(f'Form filling error: {e}', 'WARNING')
    
    async def _perform_random_clicks(self, page: Page, num_clicks: int):
        """Perform random clicks on in-page/content anchors only.

        H8: only same-domain or fragment (in-page) anchors are clicked.
        Buttons, [role=button] and [onclick] elements are excluded, and
        any href/text matching RANDOM_CLICK_DENYLIST (logout, delete,
        checkout, payment, account, cart, signout, remove, unsubscribe,
        ...) is skipped. Nothing here may navigate off-domain.
        """
        # M5: specific Playwright exceptions for the scans/clicks below.
        from urllib.parse import urljoin, urlparse
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            page_host = (urlparse(page.url).hostname or '').lower()
            all_clickable = []

            try:
                elements = await page.query_selector_all('a[href]')
                for elem in elements:
                    try:
                        if not await elem.is_visible():
                            continue
                        href = await elem.get_attribute('href')
                        if not href:
                            continue
                        href_lower = href.lower()
                        if any(skip in href_lower for skip in self.RANDOM_CLICK_DENYLIST):
                            continue
                        if href_lower.startswith(('mailto:', 'tel:', 'javascript:')):
                            continue
                        resolved = urlparse(urljoin(page.url, href))
                        if resolved.hostname and resolved.hostname.lower() != page_host:
                            continue  # Never navigate off-domain
                        text = await elem.inner_text()
                        if text and any(skip in text.lower() for skip in self.RANDOM_CLICK_DENYLIST):
                            continue
                        all_clickable.append(elem)
                    except (PlaywrightError, PlaywrightTimeoutError) as elem_error:
                        self.emit_log(f'Random-click candidate skipped: {elem_error}', 'DEBUG')
                        continue
            except (PlaywrightError, PlaywrightTimeoutError) as scan_error:
                self.emit_log(f'Random-click scan failed ({page.url}): {scan_error}', 'WARNING')

            if not all_clickable:
                self.emit_log('No clickable elements found')
                return

            # Perform random clicks
            for i in range(min(num_clicks, len(all_clickable))):
                try:
                    element = random.choice(all_clickable)

                    # Check if element is still attached and visible
                    if await element.is_visible():
                        await HumanBehavior.random_delay(1000, 2000)
                        url_before = page.url
                        await element.click(timeout=3000)
                        await asyncio.sleep(random.uniform(1, 2))
                        # Say what actually happened: a click that
                        # navigated vs one that stayed on the page.
                        if page.url != url_before:
                            self.emit_log(f'Performed random click {i+1}/{num_clicks} (navigated to {page.url[:60]}...)')
                        else:
                            self.emit_log(f'Performed random click {i+1}/{num_clicks} (stayed on page)')

                        # Remove clicked element from list
                        all_clickable.remove(element)
                except (PlaywrightError, PlaywrightTimeoutError) as click_error:
                    self.emit_log(f'Click attempt {i+1} skipped: {str(click_error)[:50]}', 'WARNING')
                    continue

        except Exception as e:
            self.emit_log(f'Random clicks error: {e}', 'WARNING')
    
    
    async def execute_single_visit(self, page, visit_num, target_url, visit_type,
                                  search_keyword, target_domain, search_engine, referral_sources,
                                  min_time_spend, max_time_spend, enable_consent,
                                  enable_interaction, enable_extra_pages, max_pages,
                                  consent_manager, enable_highlight=False,
                                  utm_campaign='', utm_medium='social', utm_term='', utm_content='',
                                  random_ad_clicking_enabled=False,
                                  random_click_ratio=0.5,
                                  custom_random_targets=None):
        """Execute a single visit within a browser profile.

        Returns (success, effective_page): the effective page is the
        search-result page on a search visit (F10), so the caller
        closes and tracks the right tab instead of the original one.
        """
        try:
            self.emit_log(f'[Visit {visit_num}] Processing URL: {target_url[:50]}...')
            fallback_visit = False  # S1: set True for a search fallback visit (see search branch below)
            fallback_note = ''
            
            # Navigate based on visit type
            if visit_type == 'referral':
                # Sweep B11: tri-state — a referrer-less landing is a
                # direct fallback, never a referral success.
                referral_result = await self.handle_referral_visit(page, target_url, referral_sources,
                                                utm_medium, utm_campaign, utm_term, utm_content,
                                                slot_num=visit_num)
                if referral_result == 'failed':
                    self.emit_log(f'[Visit {visit_num}] Referral visit failed (see error above)', 'ERROR')
                    return False
                if referral_result == 'direct':
                    fallback_visit = True
                    fallback_note = 'referrer was not sent — landed as direct traffic'
                    self.emit_log(f'[Visit {visit_num}] Referral not sent — landed as direct traffic, counted as fallback visit', 'WARNING')
                # Sweep B10: a CAPTCHA on the referral target counts as
                # a failed visit, not traffic.
                await self.detect_and_solve_captcha(page, slot_num=visit_num)
                if self._captcha_unsolved_by_slot.get(visit_num, False):
                    self.emit_log(f'[Visit {visit_num}] CAPTCHA unsolved on referral target — visit FAILED', 'ERROR')
                    return False
            elif visit_type == 'search':
                # Search visit - opens selected search engine in a NEW tab, searches, and clicks target domain
                search_page = await self.handle_search_visit(page.context, target_domain, search_keyword, search_engine, slot_num=visit_num)
                if not search_page:
                    if self._visit_proxy_failed_by_slot.get(visit_num, False):
                        # Consent H3: do NOT clear the flag here — this
                        # raise is swallowed by this method's own except
                        # below, so the signal would never escape the
                        # visit. execute_single_profile checks the flag
                        # after this call returns and re-raises there, so
                        # the slot rotates to the NEXT proxy instead of
                        # retrying this dead one.
                        raise RuntimeError('Proxy failure during search visit — moving to next proxy')
                    if self._search_open_failed_by_slot.get(visit_num, False):
                        # The search engine never opened (about:blank
                        # bug) — the visit FAILED; it is not a
                        # "target not found".
                        self._search_open_failed_by_slot[visit_num] = False
                        self.emit_log(f'[Visit {visit_num}] Search engine did not open — visit FAILED (see search error above)', 'ERROR')
                        return False, page
                    self.emit_log(f'[Visit {visit_num}] Target domain not found in search', 'WARNING')
                    return False, page
                # Replace page with the search result page for further interactions
                original_page = page
                page = search_page
                # F10: the original tab is now unused — close it here and
                # track the search page instead, so the caller closes the
                # right page and active_pages stays accurate for the visit.
                try:
                    self.active_pages.remove(original_page)
                except ValueError:
                    pass
                self.active_pages.append(page)
                try:
                    await original_page.close()
                except Exception as original_close_error:
                    self.emit_log(f'[Visit {visit_num}] Original tab close failed: {original_close_error}', 'DEBUG')
                # S1: a fallback visit (target reached directly, not from
                # search results) is counted and logged as a fallback,
                # never as a search success.
                fallback_visit = not self._search_via_search_by_slot.get(visit_num, False)
                fallback_note = 'target was not in search results'
                if fallback_visit:
                    self.emit_log(f'[Visit {visit_num}] Target reached by direct fallback, NOT via a search click — counted as fallback visit', 'WARNING')
            else:
                # Direct visit
                self.emit_log(f'[Visit {visit_num}] Direct visit to {target_url}')
                try:
                    await page.goto(target_url, wait_until='domcontentloaded', timeout=60000)
                    # CRITICAL FIX: Add wait after direct navigation to prevent immediate close
                    await asyncio.sleep(random.uniform(3, 5))
                    self.emit_log(f'[Visit {visit_num}] ✓ Successfully loaded page')
                    # Sweep B10: a CAPTCHA on a direct visit counts as
                    # a failed visit, not traffic.
                    await self.detect_and_solve_captcha(page, slot_num=visit_num)
                    if self._captcha_unsolved_by_slot.get(visit_num, False):
                        self.emit_log(f'[Visit {visit_num}] CAPTCHA unsolved on direct visit — visit FAILED', 'ERROR')
                        return False
                except Exception as nav_error:
                    self.emit_log(f'[Visit {visit_num}] Navigation error: {nav_error}', 'ERROR')
                    raise
            
            # Handle consents if enabled
            if consent_manager and enable_consent:
                await consent_manager.handle_consents(page)
            
            # Time-based human scrolling behavior with highlighting and continuous consent monitoring
            self.emit_log(f'[Visit {visit_num}] Starting browsing for {min_time_spend}-{max_time_spend}s with scrolling...')
            consent_mgr = consent_manager if enable_consent else None
            await HumanBehavior.time_based_browsing(page, min_time_spend, max_time_spend, enable_highlight,
                                                   consent_mgr, self.log_manager,
                                                   should_stop=lambda: not self.running)
            
            # F1: Stop pressed mid-browsing — do NOT click an ad or
            # interact afterwards, and do not count the visit as completed.
            if not self.running:
                return False, page

            # Random ad clicking (if enabled)
            if random_ad_clicking_enabled:
                # M6: one engine per slot, not per visit — a fresh engine
                # per visit resets _recently_clicked_ads, so the same ad
                # was clicked on every repeat visit. Rebuild only when
                # the target list changed (config is constant per run).
                ad_engines = getattr(self, '_ad_engines_by_slot', None)
                if ad_engines is None:
                    ad_engines = self._ad_engines_by_slot = {}
                ad_targets = tuple(custom_random_targets or [])
                cached_engine = ad_engines.get(visit_num)
                if cached_engine is None or cached_engine[1] != ad_targets:
                    cached_engine = (
                        RandomAdClickEngine(
                            log_manager=self.log_manager,
                            custom_random_targets=list(ad_targets),
                            should_stop=lambda: not self.running,
                        ),
                        ad_targets,
                    )
                    ad_engines[visit_num] = cached_engine
                await cached_engine[0].perform_random_ad_click(page, random_click_ratio)
            
            # Handle interaction if enabled (legacy mode)
            if enable_interaction:
                await self.handle_interaction(page, max_pages, enable_extra_pages)
            
            self.emit_log(f'✓ [Visit {visit_num}] Completed successfully' + (f' (fallback visit — {fallback_note})' if fallback_visit else ''))
            return True, page
            
        except Exception as e:
            self.emit_log(f'✗ [Visit {visit_num}] Error: {e}', 'ERROR')
            return False, page
    
    async def execute_single_profile(self, profile_num, url_list, platforms, visit_type,
                                     search_keyword, target_domain, search_engine, referral_sources,
                                     random_time_enabled, stay_time, min_time_spend, max_time_spend, enable_consent,
                                     enable_interaction, enable_extra_pages, max_pages,
                                     consent_manager, enable_highlight=False,
                                     utm_campaign='', utm_medium='social', utm_term='', utm_content='',
                                     high_cpc_enabled=False, high_cpc_url='', high_cpc_target='', high_cpc_stay_time=180,
                                     proxy_override=None,
                                     random_ad_clicking_enabled=False,
                                     random_click_ratio=0.5,
                                     custom_random_targets=None,
                                     selected_browser_engines=None,
                                     num_concurrent: Optional[int] = None,
                                     slot_platform: Optional[str] = None):
        """Execute a single browser profile with one page."""
        # M5: specific Playwright exceptions for the page-close below.
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            # R19 A: reset the per-slot last-error record; the except
            # below stores the failure so the slot loop can tell a
            # user-closed browser (TargetClosedError) from a real failure.
            self._last_profile_error_by_slot[profile_num] = None
            # Consent H3: reset the per-slot proxy-failure flag — a stale
            # True from an earlier profile would mislabel this one.
            self._visit_proxy_failed_by_slot[profile_num] = False
            # Rotate through selected engines; default to Chromium when
            # none selected. Computed up front so the High CPC branch
            # below uses the same rotated engine as normal mode.
            engines = selected_browser_engines or ['Chromium']
            engine = engines[(profile_num - 1) % len(engines)]
            # Check if HIGH CPC/CPM Mode is enabled
            if high_cpc_enabled and high_cpc_url and high_cpc_target:
                # Execute HIGH CPC/CPM Mode instead of normal mode
                # R18: device is assigned per slot (round-robin) by
                # the caller — a slot keeps its device across profiles.
                platform = slot_platform if slot_platform is not None else 'desktop'
                return await self.execute_high_cpc_mode(
                    profile_num, high_cpc_url, high_cpc_target,
                    high_cpc_stay_time, consent_manager, platform,
                    proxy_override=proxy_override,
                    num_concurrent=num_concurrent,
                    engine=engine,
                )
            
            # Normal mode execution (existing code)
            # R18: device is assigned per slot (round-robin) by the
            # caller — a slot keeps its device across profiles.
            platform = slot_platform if slot_platform is not None else 'desktop'
            
            # Determine time to spend based on random_time_enabled
            if random_time_enabled:
                time_to_spend = random.randint(min_time_spend, max_time_spend)
                self.emit_log(f'━━━ Profile {profile_num} | Platform: {platform} | Time: {time_to_spend}s ({time_to_spend//60} min, random {min_time_spend}-{max_time_spend}s) ━━━')
            else:
                time_to_spend = stay_time
                self.emit_log(f'━━━ Profile {profile_num} | Platform: {platform} | Time: {time_to_spend}s ({time_to_spend//60} min, fixed) ━━━')
            
            # Create new context for this profile (session isolation)
            worker_count = num_concurrent if num_concurrent is not None else self._get_concurrent_worker_count()
            window_bounds = self._get_grid_window_bounds(profile_num, worker_count, platform)
            # Stop gate: re-check the running flag immediately before
            # launching a browser. The slot loop checks it at the top,
            # but Stop can land between that check and this launch —
            # without this, a browser opens after Stop was pressed.
            if not self.running:
                self.emit_log(f'[Browser {profile_num}] Stop requested — not launching a browser', 'INFO')
                return False
            self.emit_log(f'[Browser {profile_num}] Launching...')
            context = await self._create_context_for_slot(
                profile_num,
                platform,
                proxy_override=proxy_override,
                engine=engine,
                window_bounds=window_bounds,
            )
            if not context:
                # create_context stores the real reason on the browser
                # manager — repeat it here so this failure line is
                # self-contained, and record it for the slot loop so
                # a dead driver is not retried as if the proxy were
                # at fault (the old code left _last_profile_error
                # as None here, so every context failure looked like
                # an ordinary failure and burned same-proxy retries).
                _ctx_err = getattr(self.browser_manager, '_last_context_error', None)
                _reason = f': {_ctx_err}' if _ctx_err is not None else ''
                self.emit_log(f'Failed to create browser context for profile {profile_num}{_reason}', 'ERROR')
                self._last_profile_error_by_slot[profile_num] = _ctx_err
                return False
            
            self.emit_log(f'[Browser {profile_num}] Browser opened successfully')
            self._slot_contexts[profile_num] = (context, platform)  # Round 20 (S2): live slot for re-tiling
            await self.apply_window_grid_layout_to_context(
                context,
                profile_num,
                worker_count,
                f'Browser {profile_num}',
                device=platform,
            )
            await self.apply_zoom_out_to_context(
                context,
                f'Browser {profile_num}',
                worker_count=worker_count,
            )
            
            page = None
            try:
                # Get proxy location once for the profile
                proxy_location = getattr(context, '_proxy_location', None)
                
                # Get the first page from persistent context (instead of creating new page)
                page = context.pages[0] if context.pages else await context.new_page()
                self.active_pages.append(page)
                
                # Display proxy location if available
                if proxy_location:
                    country = proxy_location.get('country', 'Unknown')
                    ip = proxy_location.get('ip', 'unknown')
                    location_text_safe = json.dumps(f"Proxy: {country} | IP: {ip}")
                    
                    # Inject location display into page with null check for document.body
                    await page.add_init_script(f"""
                        window.addEventListener('load', () => {{
                            if (document.body) {{
                                const locationDiv = document.createElement('div');
                                locationDiv.id = 'proxy-location-display';
                                locationDiv.style.cssText = `
                                    position: fixed;
                                    top: 10px;
                                    right: 10px;
                                    background: rgba(0, 0, 0, 0.8);
                                    color: #00ff00;
                                    padding: 10px 15px;
                                    border-radius: 5px;
                                    font-family: monospace;
                                    font-size: 12px;
                                    z-index: 999999;
                                    pointer-events: none;
                                `;
                                locationDiv.textContent = {location_text_safe};
                                document.body.appendChild(locationDiv);
                            }}
                        }});
                    """)
                
                # Select URL for this profile (cycle through URL list)
                target_url = url_list[(profile_num - 1) % len(url_list)]
                
                # M9: pass the original min/max range through instead of a
                # single draw for both (the visit picks its own duration
                # inside the range); fixed mode keeps stay_time for both.
                if random_time_enabled:
                    visit_min_time, visit_max_time = min_time_spend, max_time_spend
                else:
                    visit_min_time, visit_max_time = stay_time, stay_time
                # Execute the profile visit (returns the effective page:
                # on a search visit that is the search-result page, F10).
                result, page = await self.execute_single_visit(
                    page, profile_num, target_url, visit_type,
                    search_keyword, target_domain, search_engine, referral_sources,
                    visit_min_time, visit_max_time, enable_consent,
                    enable_interaction, enable_extra_pages, max_pages,
                    consent_manager, enable_highlight,
                    utm_campaign, utm_medium, utm_term, utm_content,
                    random_ad_clicking_enabled=random_ad_clicking_enabled,
                    random_click_ratio=random_click_ratio,
                    custom_random_targets=custom_random_targets,
                )

                # Consent H3: a proxy that died mid-visit sets the
                # per-slot flag; the visit itself only returns False (its
                # own except swallows the raise), so re-raise here and let
                # the slot rotate to the next proxy instead of retrying
                # this dead one with a fresh profile.
                if self._visit_proxy_failed_by_slot.get(profile_num, False):
                    self._visit_proxy_failed_by_slot[profile_num] = False
                    raise RuntimeError('Proxy failure during visit — moving to next proxy')
                
                # Close page
                try:
                    await page.close()
                except (PlaywrightError, PlaywrightTimeoutError) as page_close_error:
                    self.emit_log(f'Profile page close failed: {page_close_error}', 'DEBUG')
                
                # F9: only a visit that actually succeeded counts as completed.
                if result:
                    self.emit_log(f'✓ Profile {profile_num} completed')
                else:
                    self.emit_log(f'✗ Profile {profile_num} failed', 'WARNING')
                return result
                
            finally:
                # B13/B10/B1: close FIRST, and guard the close like the
                # RPA path — removing the context from the tracking lists
                # before the close returns leaves a failed close untracked
                # (leaked window), and a bare close raising here would
                # mask the profile's real result. Only once the close has
                # returned (or failed definitively) do the lists drop it
                # and the temp profile dir get deleted (it leaked forever:
                # run-end cleaners only see contexts still on the lists).
                if page is not None:
                    try:
                        self.active_pages.remove(page)
                    except ValueError:
                        pass
                context_close_ok = False
                try:
                    await context.close()
                    context_close_ok = True
                except (PlaywrightError, PlaywrightTimeoutError) as context_close_error:
                    self.emit_log(f'[Browser {profile_num}] Context close failed (may already be closed): {context_close_error}', 'DEBUG')
                try:
                    self.active_browsers.remove(context)
                except ValueError:
                    pass
                try:
                    self.active_contexts.remove(context)
                except ValueError:
                    pass
                self.browser_manager.remove_context(context)  # Round 20 (S5)
                self._slot_contexts.pop(profile_num, None)  # Round 20 (S2)
                if context_close_ok:
                    temp_profile_dir = getattr(context, '_temp_profile_dir', None)
                    if temp_profile_dir:
                        shutil.rmtree(temp_profile_dir, ignore_errors=True)
                
        except Exception as e:
            self.emit_log(f'Profile {profile_num} error: {e}', 'ERROR')
            # R19 A: remember the swallowed error so the slot loop can
            # tell a user-closed browser (TargetClosedError) from a real
            # failure. Only proxy errors are re-raised; everything else
            # returns False, so without this record the slot could never
            # see a closed-target error at all.
            self._last_profile_error_by_slot[profile_num] = e
            if self._is_proxy_error(e):
                # Let the slot see the proxy error so it moves to the
                # next proxy instead of retrying this dead one.
                raise
            return False
    
    async def run_browser_instance(self, browser_index: int, browser_engine: str, shared_state: dict, profile: Optional[Dict[str, Any]] = None):
        """Run a single browser instance with full traffic workflow.

        Launches one browser window, executes the configured traffic workflow,
        auto-restarts immediately when finished (or on failure), and closes only
        its own browser instance.  All traffic/click logic runs independently
        inside this instance.

        Args:
            browser_index:  1-based browser number used for logging and URL cycling.
            browser_engine: Pre-assigned engine ('Chromium', 'Firefox' or 'Orbita').
            shared_state:   Dict containing shared runtime objects/counters:
                - 'proxy_manager'    : ProxyManager instance
                - 'consent_manager'  : ConsentManager instance (or None)
                - 'active_count'     : list([int]) – mutable active-browser counter
                - 'completed_count'  : list([int]) – mutable completed-profile counter
                - 'num_concurrent'   : total number of concurrent browser slots
            profile: Orbita profile dict (W2 shape) this slot runs as,
                or None for the shared pool. When set, the slot's proxy
                comes from profile["proxy"] (W3 assignment) via
                get_proxy_config(profile=...) — never from the pool —
                and an invalid assignment stops the slot with an ERROR
                log instead of silently running on a pool proxy.
        """
        proxy_manager     = shared_state['proxy_manager']
        consent_manager   = shared_state.get('consent_manager')
        active_count_ref  = shared_state['active_count']       # list([int])
        completed_ref     = shared_state['completed_count']    # list([int])
        num_concurrent    = shared_state['num_concurrent']

        # Config values – read once up front
        url_list                   = self.config.get('url_list', [])
        random_time_enabled        = self.config.get('random_time_enabled', False)
        stay_time                  = self.config.get('stay_time', 120)
        min_time_spend             = self.config.get('min_time_spend', 120)
        max_time_spend             = self.config.get('max_time_spend', 240)
        platforms                  = self.config.get('platforms', ['windows'])
        visit_type                 = self.config.get('visit_type', 'direct')
        search_keyword             = self.config.get('search_keyword', '')
        target_domain              = self.config.get('target_domain', '')
        search_engine_cfg          = self.config.get('search_engine', 'Google')
        referral_sources           = self.config.get('referral_sources', [])
        utm_campaign               = self.config.get('utm_campaign', '')
        utm_medium                 = self.config.get('utm_medium', 'social')
        utm_term                   = self.config.get('utm_term', '')
        utm_content                = self.config.get('utm_content', '')
        enable_interaction         = self.config.get('enable_interaction', False)
        enable_extra_pages         = self.config.get('enable_extra_pages', False)
        max_pages                  = self.config.get('max_pages', 5)
        enable_consent             = self.config.get('enable_consent', True)
        enable_text_highlight      = self.config.get('enable_text_highlight', False)
        high_cpc_enabled           = self.config.get('high_cpc_enabled', False)
        high_cpc_url               = self.config.get('high_cpc_url', '')
        high_cpc_target            = self.config.get('high_cpc_target', '')
        high_cpc_stay_time         = self.config.get('high_cpc_stay_time', 180)
        random_ad_clicking_enabled = self.config.get(
            'random_ad_clicking_enabled',
            self.config.get('sponsored_click_enabled', False)
        )
        random_click_ratio = self.config.get(
            'random_click_ratio',
            self.config.get('sponsored_click_ratio', 50)
        ) / 100

        # Resolve custom ad selector list (same legacy-compat logic as run_normal_mode)
        _legacy_sponsored = self.config.get('custom_sponsored_selectors', [])
        _legacy_iframe    = self.config.get('custom_iframe_selectors', [])
        _legacy_combined  = _legacy_sponsored + [
            s for s in _legacy_iframe if s not in set(_legacy_sponsored)
        ]
        if 'ad_selectors' in self.config:
            custom_random_targets = [
                entry['selector']
                for entry in self.config['ad_selectors']
                if isinstance(entry, dict)
                and entry.get('enabled', True)
                and entry.get('selector', '').strip()
            ]
        else:
            custom_random_targets = self.config.get('custom_random_targets', _legacy_combined)

        self.emit_log(f'[Browser {browser_index}] Launching...')
        # Default exit reason: a slot that dies did so on failures
        # (respawned by the pool); proxy exhaustion sets 'proxies'.
        self._slot_exit_reason[browser_index] = 'failures'

        retry_proxy   = None
        proxy_retries = 0
        # C3: consecutive failures drive exponential backoff (2s doubling,
        # capped at 30s). The count NO LONGER stops the slot on its own:
        # the slot cycles through the ENTIRE proxy list and only stops
        # when no fresh proxy remains (proxy exhaustion), when Stop is
        # pressed, or when the run ends. A proxy failure/rotation never
        # counts toward killing the slot.
        consecutive_failures = 0
        # D1 (spec §7): the failure threshold is a worker setting, not
        # a per-slot magic number — read from config (default 5).
        MAX_CONSECUTIVE_FAILURES = self._max_consecutive_failures()
        # R18: one device per slot, round-robin — random.choice gave
        # 1-1-1 only ~22% of the time with 3 platforms + 3 threads.
        # Computed once so the slot keeps its device across profiles.
        slot_platform = platforms[(browser_index - 1) % len(platforms)] if platforms else 'desktop'

        while self.running:
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                # R18 amend: the stop condition is proxy exhaustion,
                # not a failure count. Fresh proxies left to try (a
                # pending same-proxy retry counts) → keep cycling; the
                # count only drives the C3 backoff now.
                proxies_left = (
                    proxy_manager.proxy_enabled
                    and (retry_proxy is not None
                         or proxy_manager.get_remaining_proxies() > 0)
                )
                if not proxies_left:
                    if proxy_manager.proxy_enabled:
                        # Proxies are enabled but the list is genuinely
                        # exhausted — tell the pool not to respawn.
                        self._slot_exit_reason[browser_index] = 'proxies'
                    self.emit_log(
                        f'[Browser {browser_index}] ⛔ Stopping slot after '
                        f'{MAX_CONSECUTIVE_FAILURES} consecutive failures '
                        f'— no proxies left to try',
                        'ERROR',
                    )
                    break
            current_proxy  = None
            is_browser_open = False

            try:
                if not self.running:
                    break

                # ── Proxy selection ──────────────────────────────────────────
                if proxy_manager.proxy_enabled:
                    if retry_proxy is not None:
                        current_proxy = retry_proxy
                        retry_proxy   = None
                        masked = proxy_manager.mask_proxy_for_logging(current_proxy)
                        self.emit_log(
                            f'[Browser {browser_index}] ♻ Retrying same proxy '
                            f'(attempt {proxy_retries + 1}/{self._max_same_proxy_retries()}): {masked}'
                        )
                    else:
                        proxy_retries = 0
                        self._reset_same_proxy_failure(browser_index)
                        self._driver_dead_streak_by_slot[browser_index] = 0
                        # Orbita W3: the slot's profile (if any) is
                        # passed through — an assigned proxy is
                        # resolved here, never from the pool.
                        remaining = proxy_manager.get_remaining_proxies(profile=profile)
                        if remaining <= 0:
                            self._slot_exit_reason[browser_index] = 'proxies'
                            self.emit_log(
                                f'[Browser {browser_index}] ⛔ No more proxies, stopping slot',
                                'INFO'
                            )
                            break
                        current_proxy = proxy_manager.get_proxy_config(profile=profile)
                        if current_proxy is None:
                            self._slot_exit_reason[browser_index] = 'proxies'
                            # Orbita W3: an invalid assignment must be
                            # named, not hidden behind "no more
                            # proxies" — the slot stops either way.
                            _assign_error = proxy_manager.last_profile_proxy_error
                            if profile is not None and _assign_error:
                                _pname = profile.get('name') or f'slot {browser_index}'
                                self.emit_log(
                                    f'[Browser {browser_index}] ✗ Profile '
                                    f'{_pname} has an invalid assigned proxy '
                                    f'({_assign_error}) — stopping slot; fix '
                                    f'the assignment, do not run it on a pool proxy.',
                                    'ERROR',
                                )
                            else:
                                self.emit_log(
                                    f'[Browser {browser_index}] ⛔ No more proxies, stopping slot',
                                    'INFO'
                                )
                            break
                        masked = proxy_manager.mask_proxy_for_logging(current_proxy)
                        remaining_after = proxy_manager.get_remaining_proxies(profile=profile)
                        pass_no, pass_total = proxy_manager.current_loop_pass()
                        pass_note = f' | 🔁 Pass {pass_no} of {pass_total}' if proxy_manager.proxy_mode == 'rotating' else ''
                        _profile_note = ''
                        if profile is not None and profile.get('proxy') is not None:
                            _profile_note = f" | 👤 Profile: {profile.get('name') or browser_index} (assigned proxy)"
                        self.emit_log(
                            f'[Browser {browser_index}] 🟢 Launching browser | '
                            f'🔷 Proxy: {masked} | 📊 Remaining proxies: {remaining_after}{pass_note}{_profile_note}'
                        )
                else:
                    self.emit_log(f'[Browser {browser_index}] 🟢 Launching browser (no proxy)')

                is_browser_open = True
                # NOTE: asyncio is single-threaded; tasks only yield at `await` points,
                # so these read-modify-write operations are safe without a lock.
                active_count_ref[0] += 1
                self._set_slot_state(browser_index, 'active')
                self.emit_log(f'📊 Active browsers: {active_count_ref[0]}/{num_concurrent}')

                # ── Execute the profile ──────────────────────────────────────
                result = await self.execute_single_profile(
                    browser_index, url_list, platforms, visit_type,
                    search_keyword, target_domain, search_engine_cfg, referral_sources,
                    random_time_enabled, stay_time, min_time_spend, max_time_spend,
                    enable_consent,
                    enable_interaction, enable_extra_pages, max_pages,
                    consent_manager, enable_text_highlight,
                    utm_campaign, utm_medium, utm_term, utm_content,
                    high_cpc_enabled, high_cpc_url, high_cpc_target, high_cpc_stay_time,
                    proxy_override=current_proxy,
                    random_ad_clicking_enabled=random_ad_clicking_enabled,
                    random_click_ratio=random_click_ratio,
                    custom_random_targets=custom_random_targets,
                    selected_browser_engines=[browser_engine],
                    num_concurrent=num_concurrent,
                    slot_platform=slot_platform,
                )

                if result:
                    completed_ref[0] += 1
                    self._emit_progress(completed_ref[0])  # Sweep L4
                    self.emit_log(
                        f'[Browser {browser_index}] ✓ Profile completed successfully '
                        f'(Total: {completed_ref[0]})'
                    )
                    consecutive_failures = 0
                    retry_proxy   = None
                    proxy_retries = 0
                    self._reset_same_proxy_failure(browser_index)
                    self._driver_dead_streak_by_slot[browser_index] = 0
                else:
                    # R19 A: a user-closed browser is NOT a failure.
                    # The profile ended because the window was closed
                    # by the user (TargetClosedError), not because the
                    # proxy or the site failed. Reset the counter so
                    # the backoff below is skipped, and relaunch at
                    # once with a FRESH proxy. (A crash that closes
                    # the context looks the same — relaunching
                    # immediately is correct for both.)
                    _last_err = self._last_profile_error_by_slot.get(browser_index)
                    _user_closed = (
                        _last_err is not None
                        and _is_closed_target_error(_last_err)
                    )
                    if _user_closed:
                        self.emit_log(
                            f'[Browser {browser_index}] 🖐 Browser closed by user — '
                            f'reopening immediately to maintain {num_concurrent}/{num_concurrent}',
                            'INFO',
                        )
                        consecutive_failures = 0
                        retry_proxy   = None
                        proxy_retries = 0
                        self._reset_same_proxy_failure(browser_index)
                    else:
                        consecutive_failures += 1
                        # D1 (spec §7): the failure reason for this
                        # attempt, classified once and logged on every
                        # retry/rotate decision below (a bare 'Profile
                        # failed' hid whether the proxy or the profile
                        # was at fault).
                        _profile_reason = self._classify_slot_failure(_last_err)
                        # D1 (spec §7): a proxy-class failure must
                        # NEVER be retried on the SAME proxy — the
                        # proxy is dead for this slot, not the profile
                        # (the exception path already applies this F15
                        # rule; the result-False path retried the same
                        # dead proxy up to 3 times). Rotate at once.
                        _profile_proxy_err = (
                            _last_err is not None
                            and self._is_proxy_error(_last_err)
                        )
                        # R8: a geolocation abort is deterministic for this
                        # proxy — retrying the SAME proxy fails identically
                        # forever (the 403 abort loop). Rotate instead.
                        geo_failed = (
                            current_proxy is not None
                            and proxy_manager.proxy_enabled
                            and self.browser_manager.pop_geo_failed(
                                current_proxy.get('server', '')
                            )
                        )
                        # Driver death: the Playwright driver process
                        # died under this profile (create_context
                        # already restarted it). The proxy did nothing
                        # wrong, so retry the SAME proxy without
                        # consuming a proxy retry and without backoff.
                        # Two driver deaths in a row on the same proxy
                        # means the proxy itself is triggering it —
                        # rotate then.
                        _driver_dead = (
                            _last_err is not None
                            and self.browser_manager._is_driver_dead_error(_last_err)
                        )
                        if _driver_dead:
                            _streak = self._driver_dead_streak_by_slot.get(browser_index, 0) + 1
                            self._driver_dead_streak_by_slot[browser_index] = _streak
                            if _streak >= 2:
                                self.emit_log(
                                    f'[Browser {browser_index}] ✗ Playwright driver died twice on this proxy — moving to next proxy',
                                    'WARNING',
                                )
                                retry_proxy = None
                                proxy_retries = 0
                                self._reset_same_proxy_failure(browser_index)
                                self._driver_dead_streak_by_slot[browser_index] = 0
                                consecutive_failures = 0
                            else:
                                self.emit_log(
                                    f'[Browser {browser_index}] ✗ Playwright driver died — restarted, retrying same proxy',
                                    'WARNING',
                                )
                                retry_proxy = current_proxy
                                consecutive_failures = 0
                        elif _profile_proxy_err:
                            self.emit_log(
                                f'[Browser {browser_index}] ✗ Profile failed on a proxy error '
                                f'({_profile_reason}) — moving to next proxy '
                                '(same-proxy retry skipped)',
                                'WARNING'
                            )
                            retry_proxy   = None
                            proxy_retries = 0
                            self._reset_same_proxy_failure(browser_index)
                            # R18: a proxy rotation is not a consecutive
                            # failure — the proxy was at fault, not the slot.
                            consecutive_failures = 0
                        elif geo_failed:
                            self.emit_log(
                                f'[Browser {browser_index}] ✗ Geolocation failed for this proxy — moving to next proxy',
                                'WARNING'
                            )
                            retry_proxy   = None
                            proxy_retries = 0
                            self._reset_same_proxy_failure(browser_index)
                            # R18: a proxy rotation is not a consecutive
                            # failure — the proxy was at fault, not the slot.
                            consecutive_failures = 0
                        elif (current_proxy and proxy_manager.proxy_enabled
                                and proxy_retries < self._max_same_proxy_retries()
                                and self._same_proxy_retry_allowed(
                                    browser_index,
                                    current_proxy.get('server', ''),
                                    _profile_reason)):
                            self.emit_log(
                                f'[Browser {browser_index}] ✗ Profile failed ({_profile_reason}) — '
                                f'retrying with same proxy '
                                f'(attempt {proxy_retries + 1}/{self._max_same_proxy_retries()})',
                                'WARNING'
                            )
                            retry_proxy    = current_proxy
                            proxy_retries += 1
                        else:
                            self.emit_log(
                                f'[Browser {browser_index}] ✗ Profile failed ({_profile_reason}) — moving to next proxy',
                                'WARNING'
                            )
                            retry_proxy   = None
                            proxy_retries = 0
                            self._reset_same_proxy_failure(browser_index)
                            if proxy_manager.proxy_enabled and current_proxy is not None:
                                # R18 amend: moving to a fresh proxy is a
                                # rotation, not a consecutive failure (same
                                # principle as the geo/proxy-error resets
                                # above) — so the backoff does not peg at
                                # 30s while the slot cycles the list. In
                                # no-proxy mode the count is left alone, so
                                # the 5-failure stop still works there.
                                consecutive_failures = 0

            except Exception as e:
                self.emit_log(f'[Browser {browser_index}] ❌ Exception: {e}', 'ERROR')
                consecutive_failures += 1
                # D1 (spec §7): the failure reason for this attempt.
                _exc_reason = self._classify_slot_failure(e)

                # F15: classify with the shared helper, not string
                # matching — a non-proxy error merely mentioning "proxy"
                # used to rotate the proxy and hide a real failure.
                is_proxy_err = self._is_proxy_error(e)
                if self.browser_manager._is_driver_dead_error(e):
                    # The driver died mid-profile (create_context only
                    # restarts on launch failures). Restart it here so
                    # the retry below runs on a live driver, and retry
                    # the SAME proxy — a driver death is not a proxy
                    # failure, so it consumes no proxy retry.
                    await self.browser_manager.restart_playwright()
                    self.emit_log(
                        f'[Browser {browser_index}] ✗ Playwright driver died mid-profile — restarted, retrying same proxy',
                        'WARNING',
                    )
                    retry_proxy = current_proxy
                    consecutive_failures = 0
                elif is_proxy_err:
                    self.emit_log(
                        f'[Browser {browser_index}] ⚠ Proxy failure ({_exc_reason}) — moving to next proxy',
                        'WARNING'
                    )
                    retry_proxy   = None
                    proxy_retries = 0
                    self._reset_same_proxy_failure(browser_index)
                    # R18: a proxy rotation is not a consecutive
                    # failure — the proxy was at fault, not the slot.
                    consecutive_failures = 0
                elif (current_proxy and proxy_manager.proxy_enabled
                        and proxy_retries < self._max_same_proxy_retries()
                        and self._same_proxy_retry_allowed(
                            browser_index, current_proxy.get('server', ''),
                            _exc_reason)):
                    self.emit_log(
                        f'[Browser {browser_index}] 🔄 Browser crashed ({_exc_reason}) — '
                        f'retrying with same proxy '
                        f'(attempt {proxy_retries + 1}/{self._max_same_proxy_retries()})',
                        'WARNING'
                    )
                    retry_proxy    = current_proxy
                    proxy_retries += 1
                else:
                    if proxy_manager.proxy_enabled and current_proxy is not None:
                        self.emit_log(
                            f'[Browser {browser_index}] ⚠ Max same-proxy retries reached '
                            f'({_exc_reason}) — moving to next proxy',
                            'WARNING'
                        )
                    retry_proxy   = None
                    proxy_retries = 0
                    self._reset_same_proxy_failure(browser_index)
                    if proxy_manager.proxy_enabled and current_proxy is not None:
                        # R18 amend: moving to a fresh proxy is a
                        # rotation, not a consecutive failure — see the
                        # profile-failure branch above.
                        consecutive_failures = 0

            finally:
                if is_browser_open:
                    active_count_ref[0] -= 1
                    self.emit_log(
                        f'🔴 [Browser {browser_index}] Closed | '
                        f'Active: {active_count_ref[0]}/{num_concurrent}'
                    )

                if self.running:
                    if retry_proxy is not None:
                        self.emit_log(
                            f'[Browser {browser_index}] ⟳ Immediately launching replacement '
                            f'browser (same proxy)...'
                        )
                    elif proxy_manager.proxy_enabled \
                            and proxy_manager.get_remaining_proxies() > 0:
                        self.emit_log(
                            f'[Browser {browser_index}] ⟳ Immediately launching replacement '
                            f'browser with next proxy...'
                        )
                    elif not proxy_manager.proxy_enabled:
                        self.emit_log(
                            f'[Browser {browser_index}] ⟳ Immediately restarting browser...'
                        )

            # C3: exponential backoff after consecutive failures (2s, 4s,
            # 8s, 16s, capped at 30s) so a fast-failing profile cannot spin
            # up browsers in a tight loop.
            if self.running and consecutive_failures > 0:
                backoff = self._slot_backoff_seconds(consecutive_failures)
                self.emit_log(
                    f'[Browser {browser_index}] ⏳ Backing off {backoff}s after '
                    f'{consecutive_failures} consecutive failure(s)',
                    'WARNING',
                )
                await asyncio.sleep(backoff)

        if not self.running:
            self._slot_exit_reason[browser_index] = 'stopped'
        self.emit_log(f'[Browser {browser_index}] ■ Browser slot stopped')

    async def run_automation(self):
        """Main automation loop with concurrent execution, multiple URLs, and platform mixing support."""
        try:
            # Sweep B1: a Stop pressed before the worker thread started
            # must not be lost — this used to set running=True
            # unconditionally, erasing it and running the full run.
            if self._stop_requested:
                self.emit_log('Stop was requested before the run started — aborting before any browser opens', 'WARNING')
                return
            self._stop_requested = False
            self.running = True
            # Lifecycle §1/§2: the run is active only from here — this
            # is what opens the browser-launch guard (create_context
            # refuses while the phase is STARTING), and what lets the
            # next START be rejected until automation_finished releases
            # the slot. If confirm_started() fails the phase was never
            # STARTING (e.g. the run was already stopped); abort before
            # any browser opens rather than running unguarded.
            if not self.lifecycle.confirm_started():
                self.emit_log('Lifecycle did not confirm this run as started — aborting before any browser opens', 'WARNING')
                self.running = False
                return
            self.emit_log('Starting automation...')

            # Close any browsers orphaned by a previous run (crash or a
            # terminated thread) BEFORE opening new ones, so they cannot
            # inflate the browser count.
            # Sweep B7: the synchronous PowerShell kill blocks the
            # worker loop (Stop cannot be scheduled while it runs).
            orphaned = await asyncio.to_thread(BrowserManager.close_orphaned_browsers)
            if orphaned:
                self.emit_log(f'✓ Closed {orphaned} leftover browser process(es) from a previous run', 'WARNING')
                # R18: Stop-Process is fire-and-forget — the killed
                # window takes ~0.5–2 s to die, and launching the pool
                # immediately shows 2 windows (dying orphan + new one)
                # until it finishes dying. Wait for the orphans to be
                # actually gone first (max 3 s), then proceed regardless.
                still_there = await BrowserManager.wait_for_orphans_gone()
                if still_there:
                    self.emit_log(
                        f'⚠ {still_there} leftover browser process(es) still exiting — continuing anyway',
                        'WARNING',
                    )

            # Sweep B7: Stop may have been pressed during the orphan
            # cleanup — abort before any browser opens.
            if not self.running:
                self.emit_log('Stop requested during orphan cleanup — aborting before any browser opens', 'WARNING')
                return

            # Check if RPA mode is enabled
            rpa_mode = self.config.get('rpa_mode', False)
            
            if rpa_mode:
                # RPA Mode: Execute RPA script
                await self.run_rpa_mode()
            else:
                # Normal Mode: Execute standard automation
                await self.run_normal_mode()
            
        except Exception as e:
            self._run_error = str(e)
            self.emit_log(f'Automation error: {e}', 'ERROR')

        finally:
            # Sweep B14: outcome is decided before running is cleared —
            # a run that ended via stop() has running == False here,
            # a clean run still has it True.
            if self._run_error:
                _outcome, _message = 'error', self._run_error
            elif not self.running:
                _outcome, _message = 'stopped', 'Stopped by user.'
            else:
                _outcome, _message = 'clean', ''
            self.running = False
            self.finished_signal.emit(_outcome, _message)
    
    async def run_rpa_mode(self):
        """Execute RPA script mode with concurrent visible browsers that auto-restart.
        
        Maintains exactly N concurrent visible browsers in taskbar at all times:
        - Starts N browsers immediately with no delays
        - When any browser closes (manual/proxy failure/any reason), immediately restarts
        - Ensures N browsers are always visible in taskbar, not just in logs
        """
        # M5: specific Playwright exceptions for the context close in the
        # nested run_rpa_concurrent finally below (closure-visible).
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
        try:
            self.emit_log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
            self.emit_log('RPA MODE: Executing RPA script with visible browsers')
            self.emit_log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
            
            rpa_script = self.config.get('rpa_script', {})
            num_concurrent = self.config.get('number_of_browsers', self.config.get('concurrent', 1))
            platforms = self.config.get('platforms', ['windows'])
            enable_consent = self.config.get('enable_consent', True)

            # C2: an empty platforms list crashes every slot on
            # random.choice(platforms) — abort once, with a clear error.
            if not platforms:
                self.emit_log('✗ Cannot start RPA mode: platforms list is empty — select at least one platform', 'ERROR')
                return
            
            # F4: consent handling is per RPA slot, NOT one manager
            # shared by all slots. handled_popups is keyed by button
            # content (tag|id|class|text), so a shared manager makes
            # slot B skip the consent dialog slot A already handled
            # when both run the same script on the same site. Each
            # slot builds its own manager below (kept across its
            # restarts, so within-slot dedup still works); the shared
            # worker manager stays a normal-mode concern.
            if enable_consent:
                self.emit_log('✓ Consent popup handler enabled (one manager per RPA slot)')
            
            # Check proxy configuration
            proxy_manager = self.browser_manager.proxy_manager
            if proxy_manager.proxy_enabled:
                proxy_count = proxy_manager.get_proxy_count()
                if proxy_count > 0:
                    self.emit_log(f'✓ Proxy configuration loaded: {proxy_count} proxies available')
                else:
                    self.emit_log('⚠ Proxy enabled but no proxies loaded', 'WARNING')
            else:
                self.emit_log('Proxy disabled, using direct connection')
            
            # Check imported useragents
            if self.browser_manager.imported_useragents:
                self.emit_log(f'✓ Imported useragents loaded: {len(self.browser_manager.imported_useragents)} user agents available')
            else:
                self.emit_log('Using generated user agents (no imported user agents)')
            
            # Force visible browser - headless mode removed completely
            self.browser_manager.headless = False  # ALWAYS VISIBLE
            
            # Show platform selection
            platforms_str = ', '.join(platforms)
            self.emit_log(f'✓ Platform(s) selected: {platforms_str}')
            
            self.emit_log(f'Starting {num_concurrent} concurrent visible browser(s)...')
            self.emit_log(f'✓ Maintaining exactly {num_concurrent} browsers in taskbar at all times')
            self.emit_log('✓ Zero-delay startup: All browsers start immediately')
            self.emit_log('✓ Instant restart: Browsers restart immediately when closed (no delays)')
            
            # Initialize browser
            success = await self.browser_manager.initialize()
            if not success:
                self.emit_log('Failed to initialize browser', 'ERROR')
                return

            # Pre-flight: test every loaded proxy through Playwright
            # before any browser opens — a dead proxy must never reach
            # the visit loop (it would only show ERR_PROXY_CONNECTION_FAILED).
            if not await self._validate_proxies():
                return
            # §9: only when proxies are actually enabled — with
            # proxies off _validate_proxies returns True without
            # testing anything, so the line would be a lie there.
            if proxy_manager.proxy_enabled:
                self.emit_log('Connectivity tests completed')
            # Sweep B7: Stop may have been pressed during the (long)
            # pre-flight — abort before any browser opens.
            if not self.running:
                self.emit_log('Stop requested during proxy pre-flight — aborting before any browser opens', 'WARNING')
                return

            # Reset active_tasks so stale references from any prior run don't affect stop()
            self.active_tasks = []
            
            # Active browser count — shared counter so logs always show the real running total
            active_browser_count = 0

            async def run_rpa_concurrent(concurrent_num):
                """Run a single RPA browser slot with automatic continuous restart and proxy retry."""
                nonlocal active_browser_count
                # Default exit reason: a slot that dies did so on failures
                # (respawned by the pool); proxy exhaustion sets 'proxies',
                # and the no-proxy consecutive-failure stop below sets
                # 'failed' (terminal — the pool must not respawn it).
                self._slot_exit_reason[concurrent_num] = 'failures'
                retry_proxy = None   # Proxy to retry on crash (None = get fresh from queue)
                proxy_retries = 0    # Retry counter to avoid infinite loops on same proxy
                # C3: consecutive failures drive exponential backoff (2s
                # doubling, capped at 30s). The count NO LONGER stops
                # the slot on its own: the slot cycles through the
                # ENTIRE proxy list and only stops when no fresh proxy
                # remains (proxy exhaustion), when Stop is pressed, or
                # when the run ends. A proxy failure/rotation never
                # counts toward killing the slot.
                consecutive_failures = 0
                # D1 (spec §7): the failure threshold is a worker
                # setting, not a per-slot magic number — read from
                # config (default 5).
                MAX_CONSECUTIVE_FAILURES = self._max_consecutive_failures()
                # R18: one device per slot, round-robin — the slot
                # keeps its device across restarts (was random.choice
                # per loop iteration).
                slot_platform = platforms[(concurrent_num - 1) % len(platforms)]
                # F4: one ConsentManager per slot (see run_rpa_mode
                # note above) — created once, kept across restarts.
                slot_consent_manager = (
                    ConsentManager(self.log_manager) if enable_consent else None
                )

                # Continuous loop - runs indefinitely until stopped or no more proxies
                while self.running:
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        # R18 amend: the stop condition is proxy
                        # exhaustion, not a failure count. Fresh proxies
                        # left to try (a pending same-proxy retry
                        # counts) → keep cycling; the count only drives
                        # the C3 backoff now.
                        proxies_left = (
                            proxy_manager.proxy_enabled
                            and (retry_proxy is not None
                                 or proxy_manager.get_remaining_proxies() > 0)
                        )
                        if not proxies_left:
                            if proxy_manager.proxy_enabled:
                                # Proxies are enabled but the list is
                                # genuinely exhausted — tell the pool not
                                # to respawn.
                                self._slot_exit_reason[concurrent_num] = 'proxies'
                            else:
                                # F3: no-proxy mode — the slot stopped
                                # because the SAME script failed 5x in a
                                # row. 'failures' would make the pool
                                # respawn the slot up to 100x, re-running
                                # the same broken script (~500 browser
                                # launches). 'failed' is terminal.
                                self._slot_exit_reason[concurrent_num] = 'failed'
                            self.emit_log(
                                f'[Browser {concurrent_num}] ⛔ Stopping slot after '
                                f'{MAX_CONSECUTIVE_FAILURES} consecutive failures '
                                f'— no proxies left to try'
                                if proxy_manager.proxy_enabled else
                                f'[Browser {concurrent_num}] ⛔ Stopping slot after '
                                f'{MAX_CONSECUTIVE_FAILURES} consecutive failures '
                                f'— the script keeps failing',
                                'ERROR',
                            )
                            break
                    context = None
                    is_browser_open = False
                    used_proxy = None
                    quit_requested = False
                    # D1 (spec §7, #183 compat): what the script-error
                    # branch decided for a driver death — 'retry' (same
                    # proxy) | 'rotate' (next proxy) | None. Applied
                    # after the "fresh proxy next time" reset below,
                    # which would otherwise wipe the retry.
                    _driver_dead_action = None
                    try:
                        # Check stop immediately at start of each iteration
                        if not self.running:
                            break
                        
                        # R18: slot device from the round-robin assignment above.
                        platform = slot_platform
                        
                        # Check proxy availability and determine which proxy to use
                        if proxy_manager.proxy_enabled:
                            remaining = proxy_manager.get_remaining_proxies()
                            if remaining <= 0 and retry_proxy is None:
                                self._slot_exit_reason[concurrent_num] = 'proxies'
                                self.emit_log(f'[Browser {concurrent_num}] ⛔ No more proxies available, stopping slot', 'INFO')
                                break
                            if retry_proxy is not None:
                                masked = proxy_manager.mask_proxy_for_logging(retry_proxy)
                                self.emit_log(f'[Browser {concurrent_num}] ♻ Retrying same proxy (attempt {proxy_retries + 1}/{self._max_same_proxy_retries()}): {masked} | Platform: {platform}')
                            else:
                                self.emit_log(f'[Browser {concurrent_num}] 🟢 Launching browser | Platform: {platform} | Remaining proxies: {remaining}')
                        else:
                            self.emit_log(f'[Browser {concurrent_num}] Launching...')
                        
                        # Create browser context (retry_proxy passed so queue is NOT re-consumed on retry)
                        window_bounds = self._get_grid_window_bounds(concurrent_num, num_concurrent, platform)
                        # Rotate through selected engines, like single-profile mode.
                        _engines = self.config.get('selected_browser_engines') or ['Chromium']
                        context = await self._create_context_for_slot(
                            concurrent_num,
                            platform=platform,
                            use_proxy=proxy_manager.proxy_enabled,
                            proxy_override=retry_proxy,
                            engine=_engines[(concurrent_num - 1) % len(_engines)],
                            window_bounds=window_bounds,
                        )
                        
                        if not context:
                            # C3: back off (2s doubling, capped at 30s)
                            # instead of a fixed 2s retry. The count no
                            # longer stops the slot — it only sizes this
                            # backoff (see the top-of-loop check).
                            # D1 (spec §7, #183 compat): the real reason
                            # for the failure, when the manager recorded
                            # one (browser_manager._last_context_error,
                            # added by #183).
                            _ctx_err = getattr(self.browser_manager, '_last_context_error', None)
                            _ctx_driver_dead = (
                                _ctx_err is not None
                                and self.browser_manager._is_driver_dead_error(_ctx_err)
                            )
                            _ctx_reason = (
                                f" ({self._classify_slot_failure(_ctx_err)})"
                                if _ctx_err is not None else ""
                            )
                            consecutive_failures += 1
                            backoff = self._slot_backoff_seconds(consecutive_failures)
                            self.emit_log(f'[Browser {concurrent_num}] ⚠ Failed to create context{_ctx_reason}, retrying in {backoff}s (failure {consecutive_failures}/{MAX_CONSECUTIVE_FAILURES})...', 'WARNING')
                            if _ctx_driver_dead:
                                # The driver died under this launch and
                                # create_context already restarted it
                                # (per #183) — do NOT clear a pending
                                # same-proxy retry: the driver problem
                                # must not burn the slot's retry budget.
                                # (When this launch used a fresh queue
                                # proxy, the slot never learns which one
                                # create_context consumed, so there is
                                # nothing to preserve — that consumption
                                # is create_context's, owned by #183.)
                                # Two driver deaths in a row on the same
                                # proxy rotates, same rule as the slot loops.
                                _streak = self._driver_dead_streak_by_slot.get(concurrent_num, 0) + 1
                                self._driver_dead_streak_by_slot[concurrent_num] = _streak
                                if _streak >= 2:
                                    self.emit_log(
                                        f'[Browser {concurrent_num}] ✗ Playwright driver died twice on this proxy — moving to next proxy',
                                        'WARNING',
                                    )
                                    retry_proxy = None
                                    proxy_retries = 0
                                    self._reset_same_proxy_failure(concurrent_num)
                                    self._driver_dead_streak_by_slot[concurrent_num] = 0
                            else:
                                # Context creation failed — clear retry so next attempt gets a fresh proxy
                                retry_proxy = None
                                proxy_retries = 0
                                self._reset_same_proxy_failure(concurrent_num)
                            if proxy_manager.proxy_enabled:
                                # R18 amend: moving to a fresh proxy is
                                # a rotation, not a consecutive failure —
                                # so the backoff does not peg at 30s
                                # while the slot cycles the list. In
                                # no-proxy mode the count is left alone,
                                # so the 5-failure stop still works there.
                                consecutive_failures = 0
                            await asyncio.sleep(backoff)
                            continue
                        
                        # Store which proxy is in use so we can retry with it on crash
                        used_proxy = getattr(context, '_proxy_config', None)
                        is_browser_open = True
                        active_browser_count += 1
                        self._set_slot_state(concurrent_num, 'active')
                        self._slot_contexts[concurrent_num] = (context, platform)  # Round 20 (S2): live slot for re-tiling
                        await self.apply_window_grid_layout_to_context(
                            context,
                            concurrent_num,
                            num_concurrent,
                            f'Browser {concurrent_num}',
                            device=platform,
                        )
                        await self.apply_zoom_out_to_context(
                            context,
                            f'Browser {concurrent_num}',
                            worker_count=num_concurrent,
                        )
                        self.emit_log(f'[Browser {concurrent_num}] Browser opened successfully')
                        
                        # Log proxy in use and current active count
                        if proxy_manager.proxy_enabled and used_proxy:
                            masked = proxy_manager.mask_proxy_for_logging(used_proxy)
                            remaining_now = proxy_manager.get_remaining_proxies()
                            self.emit_log(f'[Browser {concurrent_num}] 🔷 Proxy in use: {masked}')
                            self.emit_log(f'[Browser {concurrent_num}] 📊 Remaining proxies: {remaining_now}')
                        self.emit_log(f'📊 Active browsers: {active_browser_count}/{num_concurrent}')

                        # Execute RPA script
                        script_executor = ScriptExecutor(
                            self.log_manager,
                            slot_consent_manager,
                            should_stop=lambda: not self.running,
                            proxy_error_handler=lambda ctx: self._mark_visit_proxy_failed(ctx),
                        )
                        self.emit_log(f'[Browser {concurrent_num}] Executing RPA script...')
                        success = await script_executor.execute_script(rpa_script, context)
                        
                        # R19 A: the script executor records the last
                        # error it swallowed (a user-closed browser
                        # surfaces as TargetClosedError inside
                        # execute_script, never as a return value).
                        _script_err = getattr(script_executor, 'last_error', None)
                        _script_closed_by_user = (
                            _script_err is not None
                            and _is_closed_target_error(_script_err)
                        )
                        if script_executor.was_stopped:
                            # R3: a user stop is not a failure — do not
                            # touch consecutive_failures.
                            self.emit_log(f'[Browser {concurrent_num}] ■ RPA script stopped by user')
                        elif success:
                            self.emit_log(f'[Browser {concurrent_num}] ✓ RPA script completed successfully')
                            consecutive_failures = 0
                            self._driver_dead_streak_by_slot[concurrent_num] = 0
                        elif _script_closed_by_user:
                            # R19 A: the browser was closed by the user
                            # mid-script — not a failure: relaunch at
                            # once with a fresh proxy, no backoff. (A
                            # crash that closes the context looks the
                            # same — relaunching immediately is correct
                            # for both.)
                            self.emit_log(
                                f'[Browser {concurrent_num}] 🖐 Browser closed by user — '
                                f'reopening immediately to maintain {num_concurrent}/{num_concurrent}',
                                'INFO',
                            )
                            consecutive_failures = 0
                        else:
                            # D1 (spec §7): the failure reason for this
                            # attempt. A proxy-class script error is a
                            # rotation, not a slot failure — the proxy is
                            # dead, and counting it toward the slot's
                            # failure threshold (or retrying the same
                            # proxy) only burns the run.
                            _script_reason = self._classify_slot_failure(_script_err)
                            if _script_err is not None and self.browser_manager._is_driver_dead_error(_script_err):
                                # D1 (spec §7, #183 compat): the driver
                                # died mid-script — a driver problem, not
                                # a proxy/script problem, so it counts
                                # toward neither the slot's failure
                                # threshold nor its proxy-retry budget.
                                # Same streak rule as normal mode: retry
                                # the SAME proxy; two driver deaths in a
                                # row on the same proxy rotates.
                                _streak = self._driver_dead_streak_by_slot.get(concurrent_num, 0) + 1
                                self._driver_dead_streak_by_slot[concurrent_num] = _streak
                                consecutive_failures = 0
                                if _streak >= 2:
                                    self.emit_log(f'[Browser {concurrent_num}] ✗ Playwright driver died twice on this proxy — moving to next proxy', 'WARNING')
                                    _driver_dead_action = 'rotate'
                                else:
                                    self.emit_log(f'[Browser {concurrent_num}] ✗ Playwright driver died — restarted, retrying same proxy', 'WARNING')
                                    _driver_dead_action = 'retry'
                            elif _script_err is not None and self._is_proxy_error(_script_err):
                                self.emit_log(f'[Browser {concurrent_num}] ✗ RPA script failed on a proxy error ({_script_reason}) — moving to next proxy', 'WARNING')
                            else:
                                self.emit_log(f'[Browser {concurrent_num}] ✗ RPA script had errors ({_script_reason})', 'WARNING')
                                consecutive_failures += 1
                        
                        if script_executor.was_quit:
                            # H1: quitBrowser ends the whole run — do not
                            # restart this slot (and do not count it as a
                            # failure); the pool must not respawn it either.
                            quit_requested = True
                            self._slot_exit_reason[concurrent_num] = 'quit'
                            self.emit_log(f'[Browser {concurrent_num}] ■ RPA script ended by quitBrowser — slot finished')

                        # Script finished (success or clean error) — use fresh proxy next time
                        retry_proxy = None
                        proxy_retries = 0
                        self._reset_same_proxy_failure(concurrent_num)
                        if _driver_dead_action == 'retry':
                            # D1 (#183 compat): the driver died mid-script
                            # — retry the SAME proxy (the driver was
                            # restarted by create_context per #183), not a
                            # fresh one. used_proxy is None in no-proxy
                            # mode, which correctly stays a fresh launch.
                            retry_proxy = used_proxy
                        elif _driver_dead_action == 'rotate':
                            self._driver_dead_streak_by_slot[concurrent_num] = 0
                        
                    except Exception as e:
                        self.emit_log(f'[Browser {concurrent_num}] ❌ Error: {e}', 'ERROR')
                        consecutive_failures += 1
                        # D1 (spec §7): the failure reason for this attempt.
                        _exc_reason = self._classify_slot_failure(e)

                        # Decide retry strategy
                        # F15: classify with the shared helper, not string
                        # matching — a non-proxy error merely mentioning
                        # "proxy" used to rotate the proxy and hide a real
                        # failure.
                        is_proxy_err = self._is_proxy_error(e)
                        if self.browser_manager._is_driver_dead_error(e):
                            # D1 (spec §7, #183 compat): the driver died
                            # mid-script. Restart it here so the retry
                            # below runs on a live driver, and retry the
                            # SAME proxy — a driver death is not a proxy
                            # failure, so it consumes no proxy retry and
                            # no backoff.
                            await self.browser_manager.restart_playwright()
                            self.emit_log(
                                f'[Browser {concurrent_num}] ✗ Playwright driver died mid-profile — restarted, retrying same proxy',
                                'WARNING',
                            )
                            retry_proxy = used_proxy
                            consecutive_failures = 0
                        elif is_proxy_err:
                            self.emit_log(f'[Browser {concurrent_num}] ⚠ Proxy failure ({_exc_reason}) — moving to next proxy', 'WARNING')
                            retry_proxy = None
                            proxy_retries = 0
                            self._reset_same_proxy_failure(concurrent_num)
                            # R18: a proxy rotation is not a consecutive
                            # failure — the proxy was at fault, not the slot.
                            consecutive_failures = 0
                        elif (used_proxy and proxy_manager.proxy_enabled
                                and proxy_retries < self._max_same_proxy_retries()
                                and self._same_proxy_retry_allowed(
                                    concurrent_num,
                                    used_proxy.get('server', ''),
                                    _exc_reason)):
                            self.emit_log(f'[Browser {concurrent_num}] 🔄 Browser crashed ({_exc_reason}) — retrying with same proxy (attempt {proxy_retries + 1}/{self._max_same_proxy_retries()})', 'WARNING')
                            retry_proxy = used_proxy
                            proxy_retries += 1
                        else:
                            if proxy_manager.proxy_enabled and used_proxy is not None:
                                self.emit_log(f'[Browser {concurrent_num}] ⚠ Max retries reached ({_exc_reason}) — moving to next proxy', 'WARNING')
                            retry_proxy = None
                            proxy_retries = 0
                            self._reset_same_proxy_failure(concurrent_num)
                    
                    finally:
                        if is_browser_open:
                            active_browser_count -= 1
                            self.emit_log(f'🔴 [Browser {concurrent_num}] Browser closed | Active: {active_browser_count}/{num_concurrent}')
                        if context:
                            # B13/B1: close FIRST, then untrack, then delete
                            # the temp profile dir — removing the context
                            # from the lists before the close returns leaves
                            # a failed close untracked (leaked window), and
                            # the temp dir leaked forever (run-end cleaners
                            # only see contexts still on the lists).
                            context_close_ok = False
                            try:
                                await context.close()
                                context_close_ok = True
                            except (PlaywrightError, PlaywrightTimeoutError) as context_close_error:
                                self.emit_log(f'[Browser {concurrent_num}] Context close failed (may already be closed): {context_close_error}', 'DEBUG')
                            try:
                                self.active_browsers.remove(context)
                            except ValueError:
                                pass
                            try:
                                self.active_contexts.remove(context)
                            except ValueError:
                                pass
                            self.browser_manager.remove_context(context)  # Round 20 (S5)
                            self._slot_contexts.pop(concurrent_num, None)  # Round 20 (S2)
                            if context_close_ok:
                                temp_profile_dir = getattr(context, '_temp_profile_dir', None)
                                if temp_profile_dir:
                                    shutil.rmtree(temp_profile_dir, ignore_errors=True)
                        
                        # Decide whether to restart immediately
                        should_restart = self.running
                        if proxy_manager.proxy_enabled and proxy_manager.get_remaining_proxies() <= 0 and retry_proxy is None:
                            should_restart = False
                            self._slot_exit_reason[concurrent_num] = 'proxies'
                            self.emit_log(f'[Browser {concurrent_num}] ⛔ No more proxies, stopping slot', 'INFO')
                        
                        if should_restart:
                            self.emit_log(f'[Browser {concurrent_num}] ⟳ Immediately launching replacement browser...')
                            # Immediate restart — no delay maintains the configured concurrent count

                    # H1: quitBrowser ended the run — break out of the slot
                    # loop instead of launching a replacement browser.
                    # (should_restart alone cannot stop the loop: the next
                    # iteration would launch a fresh browser.)
                    if quit_requested:
                        break

                    # C3: exponential backoff after consecutive failures so
                    # a fast-failing slot cannot spin up browsers in a loop.
                    # (The context-creation failure path above backs off
                    # inline because it uses `continue`.)
                    if self.running and consecutive_failures > 0:
                        backoff = self._slot_backoff_seconds(consecutive_failures)
                        self.emit_log(
                            f'[Browser {concurrent_num}] ⏳ Backing off {backoff}s after '
                            f'{consecutive_failures} consecutive failure(s)',
                            'WARNING',
                        )
                        await asyncio.sleep(backoff)

                if not self.running:
                    self._slot_exit_reason[concurrent_num] = 'stopped'
                self.emit_log(f'[Browser {concurrent_num}] ■ Browser slot stopped')
            
            try:
                # Launch all RPA browser slots simultaneously — no stagger delays
                self.emit_log(f'━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
                self.emit_log(f'Launching {num_concurrent} RPA browser(s) simultaneously...')
                self.emit_log(f'✓ All {num_concurrent} browser windows open at the same time')
                self.emit_log(f'✓ Instant restart: Browser restarts immediately when closed')
                self.emit_log(f'✓ Proxy retry: Same proxy reused if browser crashes before completing')
                if proxy_manager.proxy_enabled and proxy_manager.get_proxy_count() > 0:
                    self.emit_log(f'✓ Proxy mode: Will continue until all {proxy_manager.get_proxy_count()} proxies consumed')
                else:
                    self.emit_log(f'✓ No-proxy mode: Will run continuously until stopped')
                self.emit_log(f'━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
                self.emit_log(f'✓ All {num_concurrent} browser slots started and running')
                self.emit_log('Browsers will automatically restart if closed. Press STOP to end automation.')
                await self._run_slot_pool(
                    lambda slot_num: run_rpa_concurrent(slot_num),
                    num_concurrent,
                )
                
                self.emit_log('✓ All concurrent browsers stopped')
                    
            finally:
                # Force close all browsers immediately
                await self.browser_manager.force_close_all()
                self.emit_log('RPA mode execution finished')
            
        except Exception as e:
            self.emit_log(f'RPA mode error: {e}', 'ERROR')
    
    async def run_normal_mode(self):
        """Execute normal automation mode with fully parallel browser instances.

        Launches all N browser windows simultaneously via asyncio tasks — no
        stagger, no waiting for one browser to close before opening the next.
        Each browser runs its own independent traffic workflow and restarts
        immediately when it completes a profile cycle.
        """
        try:
            # ── Configuration ────────────────────────────────────────────────
            url_list        = self.config.get('url_list', [])
            num_concurrent  = self.config.get('number_of_browsers', self.config.get('concurrent', 1))
            platforms       = self.config.get('platforms', ['windows'])
            enable_consent  = self.config.get('enable_consent', True)
            random_time_enabled = self.config.get('random_time_enabled', False)
            stay_time       = self.config.get('stay_time', 120)
            min_time_spend  = self.config.get('min_time_spend', 120)
            max_time_spend  = self.config.get('max_time_spend', 240)
            enable_text_highlight = self.config.get('enable_text_highlight', False)
            high_cpc_enabled   = self.config.get('high_cpc_enabled', False)
            high_cpc_url       = self.config.get('high_cpc_url', '')
            high_cpc_target    = self.config.get('high_cpc_target', '')

            selected_browser_engines = self.config.get('selected_browser_engines', ['Chromium'])

            # C2: validate the lists every profile indexes into — an empty
            # one crashes every profile (ZeroDivisionError/IndexError) in a
            # tight restart loop. Abort once, with a clear error, instead.
            if not url_list:
                self.emit_log('✗ Cannot start automation: url_list is empty — add at least one target URL', 'ERROR')
                return
            if not platforms:
                self.emit_log('✗ Cannot start automation: platforms list is empty — select at least one platform', 'ERROR')
                return
            if not selected_browser_engines:
                self.emit_log('✗ Cannot start automation: selected_browser_engines is empty — select at least one browser engine', 'ERROR')
                return

            # F16: a hand-edited config with min > max crashes every
            # profile (random.randint raises) and the slot blames the
            # proxy. Apply the GUI's own validate_time_range rule once,
            # up front — max is raised to min — and write it back to the
            # config, because the slots re-read the config themselves.
            if min_time_spend > max_time_spend:
                self.emit_log(
                    f'⚠ min_time_spend ({min_time_spend}s) > max_time_spend ({max_time_spend}s) — '
                    f'setting max_time_spend to {min_time_spend}s (same rule as the GUI time-range check)',
                    'WARNING',
                )
                max_time_spend = min_time_spend
                self.config['max_time_spend'] = max_time_spend

            self.emit_log(f'Configuration: {len(url_list)} URLs, {num_concurrent} concurrent browsers')
            platforms_str = ', '.join(platforms)
            self.emit_log(f'Platform(s) selected: {platforms_str}')
            if high_cpc_enabled:
                high_cpc_stay_time = self.config.get('high_cpc_stay_time', 180)
                self.emit_log('✓ HIGH CPC/CPM Mode enabled')
                self.emit_log(f'  High CPC URL: {high_cpc_url[:50]}...')
                self.emit_log(f'  Target Domain: {high_cpc_target[:50]}...')
                self.emit_log(f'  Target Stay Time: {high_cpc_stay_time} seconds')
            if random_time_enabled:
                self.emit_log(f'Time per profile: Random between {min_time_spend}-{max_time_spend} seconds with human scrolling')
            else:
                self.emit_log(f'Time per profile: Fixed {stay_time} seconds with human scrolling')
            if enable_text_highlight:
                self.emit_log('✓ Text highlighting enabled')

            # ── Proxy setup ──────────────────────────────────────────────────
            proxy_manager = self.browser_manager.proxy_manager
            if proxy_manager.proxy_enabled:
                proxy_count = proxy_manager.get_proxy_count()
                if proxy_count > 0:
                    proxy_manager.initialize_queue()
                    self.emit_log(f'✓ Proxy configuration loaded: {proxy_count} proxies available')
                    if proxy_manager.proxy_mode == 'sticky':
                        self.emit_log(f'✓ Worker pool mode: {num_concurrent} concurrent browsers, sticky proxy (one pass through the list)')
                    else:
                        self.emit_log(f'✓ Worker pool mode: {num_concurrent} concurrent browsers, rotating proxy (looping the list {proxy_manager.proxy_loop_count}x)')
                else:
                    self.emit_log('⚠ Proxy enabled but no proxies loaded', 'WARNING')
            else:
                self.emit_log('Proxy disabled, using direct connection')
                self.emit_log(f'Running {num_concurrent} concurrent browser(s) without proxy rotation')

            # ── Playwright init ──────────────────────────────────────────────
            self.browser_manager.headless = False  # ALWAYS VISIBLE
            self.emit_log('Initializing Playwright...')
            success = await self.browser_manager.initialize()
            if not success:
                self.emit_log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━', 'ERROR')
                self.emit_log('Failed to initialize Playwright', 'ERROR')
                self.emit_log('Please check the logs above for details', 'ERROR')
                self.emit_log('Common issues:', 'ERROR')
                self.emit_log('  1. Managed Chromium or Firefox component is unavailable', 'ERROR')
                self.emit_log('  2. Port conflict or permission issues', 'ERROR')
                self.emit_log('  3. System resources (memory/disk) insufficient', 'ERROR')
                self.emit_log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━', 'ERROR')
                return

            # Pre-flight: test every loaded proxy through Playwright
            # before any browser opens — a dead proxy must never reach
            # the visit loop (it would only show ERR_PROXY_CONNECTION_FAILED).
            if not await self._validate_proxies():
                return
            # §9: only when proxies are actually enabled — with
            # proxies off _validate_proxies returns True without
            # testing anything, so the line would be a lie there.
            if proxy_manager.proxy_enabled:
                self.emit_log('Connectivity tests completed')
            # Sweep B7: Stop may have been pressed during the (long)
            # pre-flight — abort before any browser opens.
            if not self.running:
                self.emit_log('Stop requested during proxy pre-flight — aborting before any browser opens', 'WARNING')
                return

            # M5: one shared ConsentManager per worker run, not a fresh
            # one per page/visit (a fresh manager resets handled_popups
            # every time).
            consent_manager = self._get_shared_consent_manager() if enable_consent else None

            # Reset active_tasks so stale references from any prior run don't affect stop()
            self.active_tasks = []

            # Shared mutable state — single-element lists so run_browser_instance can mutate them
            shared_state = {
                'proxy_manager':   proxy_manager,
                'consent_manager': consent_manager,
                'active_count':   [0],   # [int] mutable active-browser counter
                'completed_count': [0],  # [int] mutable completed-profile counter
                'num_concurrent':  num_concurrent,
            }

            self.emit_log(f'━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
            self.emit_log(f'Launching {num_concurrent} browser(s) simultaneously')
            self.emit_log(f'✓ All {num_concurrent} browser windows open at the same time')
            self.emit_log(f'✓ Instant replacement: Browser restarts immediately when one closes')
            self.emit_log(f'✓ Proxy retry: Same proxy reused if browser crashes before completing')
            engines_str = ', '.join(dict.fromkeys(selected_browser_engines))
            self.emit_log(f'✓ Browser engine(s): {engines_str}')
            if proxy_manager.proxy_enabled and proxy_manager.get_proxy_count() > 0:
                _proxy_total = proxy_manager.get_proxy_count()
                if proxy_manager.proxy_mode == 'rotating' and proxy_manager.proxy_loop_count > 1:
                    self.emit_log(f'✓ Proxy mode: Will continue until all {_proxy_total} proxies consumed × {proxy_manager.proxy_loop_count} passes ({_proxy_total * proxy_manager.proxy_loop_count} proxy uses)')
                else:
                    self.emit_log(f'✓ Proxy mode: Will continue until all {_proxy_total} proxies consumed')
            else:
                self.emit_log(f'✓ No-proxy mode: Will run continuously until stopped')
            self.emit_log(f'━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')

            try:
                # Create all browser tasks simultaneously — no delays between them
                self.emit_log('Browsers will automatically restart if closed. Press STOP to end automation.')
                await self._run_slot_pool(
                    lambda slot_num: self.run_browser_instance(
                        slot_num,
                        selected_browser_engines[(slot_num - 1) % len(selected_browser_engines)],
                        shared_state,
                        # Orbita W3: the slot's registered profile (if
                        # any) — its assigned proxy is used instead of
                        # the pool. No registration = pool, as before.
                        profile=self._slot_profiles.get(slot_num),
                    ),
                    num_concurrent,
                )

                self.emit_log('✓ All concurrent browsers stopped')

            except Exception as e:
                self.emit_log(f'Browser pool error: {e}', 'ERROR')

            completed_count = shared_state['completed_count'][0]
            self.emit_log(f'━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
            self.emit_log(f'✓ Automation completed: {completed_count} profiles processed successfully')
            self.emit_log(f'━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')

            # Cleanup — force close all browsers immediately
            await self.browser_manager.force_close_all()
            self.emit_log('Browser closed, automation finished')

        except Exception as e:
            self.emit_log(f'Normal mode error: {e}', 'ERROR')
    
    def run(self):
        """Entry point for thread execution."""
        # Lifecycle §2 — single worker pool: a second pool can never
        # start while one is live, even if a second AutomationWorker is
        # ever constructed outside the GUI start path. On refusal, emit
        # finished so the GUI re-enables Start (automation_finished
        # releases the start gate via confirm_stopped).
        if not self.lifecycle.acquire_pool(self):
            self.emit_log('Another automation pool is already running — refusing to start a second pool', 'ERROR')
            self.finished_signal.emit('error', 'Another automation pool is already running')
            return
        # H9: keep a handle on the worker event loop so stop() (called from
        # the GUI thread) can schedule the async force-close on it.
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._event_loop = loop
        try:
            loop.run_until_complete(self.run_automation())
        except asyncio.CancelledError:
            # STOP pressed: _stop_all() cancelled the run task. This is a
            # clean user stop, not an error — swallow it so no traceback
            # is printed. The finally below still runs the clean shutdown.
            pass
        finally:
            # Clean shutdown BEFORE closing the loop: close every browser,
            # stop Playwright (its driver connection/transport tasks must
            # finish first) and cancel/await any pending tasks. Closing
            # the loop first destroys those tasks mid-flight ("Task was
            # destroyed but it is pending!" + "Event loop is closed").
            try:
                loop.run_until_complete(self._shutdown_cleanly())
            except Exception:
                pass
            # Lifecycle §2: release the pool only now — after the
            # shutdown above — so no replacement pool can start while
            # this run's browsers are still closing.
            self.lifecycle.release_pool(self)
            self._event_loop = None
            loop.close()

    async def _shutdown_cleanly(self):
        """Close browsers, stop Playwright and drain pending tasks.

        Called from run() after run_automation() returns (or raises) and
        before the event loop is closed. Every step is best-effort with a
        short timeout so a hung browser close can never block shutdown.
        """
        try:
            await asyncio.wait_for(self.browser_manager.force_close_all(), timeout=5)
        except Exception:
            pass
        try:
            await asyncio.wait_for(self.browser_manager.close(), timeout=5)
        except Exception:
            pass
        # Flush Playwright's driver subprocess transports while the loop
        # is still open: their __del__ schedules callbacks on the loop,
        # and closing the loop first turns that into "Event loop is
        # closed" noise at GC time. Collecting them now lets __del__ run
        # on the live loop; the sleep pumps the scheduled callbacks.
        # Best-effort mitigation — if a transport is still referenced
        # elsewhere it may still surface at interpreter exit.
        import gc
        gc.collect()
        await asyncio.sleep(0)
        # Cancel anything still pending (zoom listeners, a force-close
        # scheduled by stop(), ...) and await it so no task is destroyed
        # while pending.
        pending = [
            task for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            # Sweep B6: the final drain used to wait forever — a stuck
            # task outlasted the GUI's 5 s wait and forced a thread
            # terminate() on every slow stop. Cap at 5 s, log-and-abandon.
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=5)
            except asyncio.TimeoutError:
                still = [t for t in pending if not t.done()]
                self.emit_log(
                    f'⚠ Shutdown: {len(still)} task(s) still pending after 5 s — abandoning them so shutdown can finish',
                    'WARNING',
                )


# ============================================================================
# CUSTOM WIDGETS FOR DRAG AND DROP
# ============================================================================

class WorkflowListWidget(QListWidget):
    """Custom QListWidget that accepts drops from Action Toolbox."""
    
    def __init__(self, parent_gui, parent=None):
        super().__init__(parent)
        self.parent_gui = parent_gui
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
    
    def dragEnterEvent(self, event):
        """Accept drag events from action toolbox or internal reordering."""
        if event.source() == self or event.source() == self.parent_gui.action_toolbox:
            event.acceptProposedAction()
        else:
            event.ignore()
    
    def dragMoveEvent(self, event):
        """Accept drag move events."""
        if event.source() == self or event.source() == self.parent_gui.action_toolbox:
            event.acceptProposedAction()
        else:
            event.ignore()
    
    def dropEvent(self, event):
        """Handle drop event from action toolbox or internal reordering."""
        if event.source() == self.parent_gui.action_toolbox:
            # Drop from action toolbox - add new workflow step
            current_item = self.parent_gui.action_toolbox.currentItem()
            if current_item:
                action_name = current_item.text()
                step_type = self.parent_gui.action_to_step_type(action_name)
                
                # Create step with UUID
                step = {
                    'id': str(uuid.uuid4()),
                    'type': step_type,
                    'config': self.parent_gui.get_default_config(step_type)
                }
                
                # Determine drop position
                drop_position = self.indexAt(event.position().toPoint())
                if drop_position.isValid():
                    drop_row = drop_position.row()
                    # Insert at drop position
                    self.parent_gui.workflow_steps.insert(drop_row, step)
                else:
                    # Append to end
                    drop_row = len(self.parent_gui.workflow_steps)
                    self.parent_gui.workflow_steps.append(step)
                
                # Add to visual list at drop position
                display_text = f"{action_name}"
                list_item = QListWidgetItem(display_text)
                list_item.setData(Qt.UserRole, step['id'])
                self.insertItem(drop_row, list_item)
                
                # Sync to JSON
                self.parent_gui.sync_visual_to_json()
                
                event.acceptProposedAction()
        elif event.source() == self:
            # Internal reordering - use default behavior
            super().dropEvent(event)
            # Rebuild workflow_steps list based on new order
            new_workflow_steps = []
            for i in range(self.count()):
                item = self.item(i)
                step_id = item.data(Qt.UserRole)
                step = next((s for s in self.parent_gui.workflow_steps if s['id'] == step_id), None)
                if step:
                    new_workflow_steps.append(step)
            self.parent_gui.workflow_steps = new_workflow_steps
            self.parent_gui.sync_visual_to_json()
        else:
            event.ignore()


# ============================================================================
# RPA SCRIPT NORMALIZATION UTILITIES
# ============================================================================

def normalize_action_type(action_type: str) -> str:
    """
    Normalize action type names to internal format.
    Supports multiple naming conventions for compatibility.
    """
    # Mapping of alternative names to internal names
    type_aliases = {
        # Alternative naming conventions
        'gotoUrl': 'navigate',
        'goto': 'navigate',
        'gotoURL': 'navigate',
        'goToUrl': 'navigate',
        'openUrl': 'navigate',
        
        'waitTime': 'wait',
        'waitFor': 'wait',
        'delay': 'wait',
        'sleep': 'wait',
        'pause': 'wait',
        
        'scrollPage': 'scroll',
        'pageScroll': 'scroll',
        'scrollTo': 'scroll',
        
        'clickElement': 'click',
        'clickOn': 'click',
        
        'inputText': 'input',
        'typeText': 'input',
        'enterText': 'input',
        
        'openPage': 'newPage',
        'createPage': 'newPage',
        'newTab': 'newPage',
        'openTab': 'newPage',
        
        'close': 'closePage',
        'closeCurrentPage': 'closePage',
    }
    
    # Return normalized type or original if not found
    return type_aliases.get(action_type, action_type)


_FALLBACK_APP_VERSION = '5.2.1'


def load_app_version() -> str:
    """Return the app version from version.json (single source of truth).

    Falls back to the pinned version when the file is missing or unreadable
    (e.g. a broken packaged build), so the GUI never shows a stale version.
    """
    try:
        data = json.loads(resource_path('version.json').read_text(encoding='utf-8'))
        version = str(data.get('version', '')).strip()
        return version or _FALLBACK_APP_VERSION
    except Exception:
        return _FALLBACK_APP_VERSION


def _coerce_number(value: Any, default: Any, minimum: Any, maximum: Any,
                    cast=int) -> Any:
    """Coerce a script value to a number, clamped to the GUI spin-box range.

    Non-numeric values fall back to ``default`` instead of raising, so a
    malformed JSON script cannot crash the normalizer.
    """
    try:
        number = cast(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def normalize_step_config(step_type: str, config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalize step configuration to internal format.
    Handles different property naming conventions.
    """
    normalized = {}
    
    # Handle navigate/gotoUrl action
    if step_type == 'navigate':
        url = config.get('url', config.get('URL', ''))
        normalized['url'] = url if isinstance(url, str) else ''
        normalized['timeout'] = _coerce_number(
            config.get('timeout', config.get('timeOut', 30000)), 30000, 1000, 120000
        )
    
    # Handle wait/waitTime action
    elif step_type == 'wait':
        # Support different timeout naming
        timeout = _coerce_number(config.get('timeout', config.get('timeOut', config.get('duration', 1000))), 1000, 100, 60000)
        
        # Check if it's a range-based wait
        # Read the visual builder's 'mode' first ('Fixed'/'Random'); fall back
        # to the legacy timeoutType/type keys so older scripts still load.
        mode_raw = config.get('mode', config.get('timeoutType', config.get('type', 'fixedValue')))
        mode = 'Fixed' if str(mode_raw) in ('Fixed', 'fixedValue') else 'Random'
        
        if mode == 'Fixed':
            normalized['duration'] = timeout
            normalized['min_duration'] = timeout
            normalized['max_duration'] = timeout
        else:
            # Random range — preserve the visual builder's min/max durations.
            normalized['duration'] = timeout
            normalized['min_duration'] = _coerce_number(
                config.get('timeoutMin', config.get('min_duration', config.get('minDuration', timeout))),
                timeout, 100, 60000,
            )
            normalized['max_duration'] = _coerce_number(
                config.get('timeoutMax', config.get('max_duration', config.get('maxDuration', timeout))),
                timeout, 100, 60000,
            )
            if normalized['max_duration'] < normalized['min_duration']:
                normalized['max_duration'] = normalized['min_duration']
        
        normalized['mode'] = mode
    
    # Handle scroll/scrollPage action
    elif step_type == 'scroll':
        # Determine scroll position
        position = config.get('position', 'Intermediate')
        if not isinstance(position, str):
            position = 'Intermediate'
        # Read the visual builder's scroll_type first; fall back to the
        # legacy scrollType/type keys (previously a picked 'Auto' was lost).
        scroll_type_value = config.get(
            'scroll_type', config.get('scrollType', config.get('type', 'smooth'))
        )
        if not isinstance(scroll_type_value, str):
            scroll_type_value = 'smooth'
        scroll_type = scroll_type_value.strip().capitalize()
        if scroll_type not in ('Smooth', 'Auto'):
            scroll_type = 'Smooth'
        
        if position.lower() == 'bottom':
            normalized['depth'] = 100
            normalized['position'] = 'Bottom'
        elif position.lower() == 'top':
            normalized['depth'] = 0
            normalized['position'] = 'Top'
        else:
            normalized['depth'] = _coerce_number(
                config.get('depth', config.get('distance', 50)), 50, 0, 100
            )
            normalized['position'] = position.capitalize() if position else 'Intermediate'
        
        # Scroll type (animation type, not step type) — uses scroll_type_value
        # resolved above so a user-picked 'Auto' survives loading.
        normalized['scroll_type'] = scroll_type
        
        # Speed settings
        normalized['min_speed'] = _coerce_number(config.get('min_speed', 100), 100, 50, 2000)
        normalized['max_speed'] = _coerce_number(config.get('max_speed', 500), 500, 50, 2000)
    
    # Handle click action
    elif step_type == 'click':
        selector = config.get('selector', '')
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("click step requires a non-empty 'selector'")
        normalized['selector'] = selector
        normalized['confidence'] = _coerce_number(
            config.get('confidence', 0.8), 0.8, 0.0, 1.0, cast=float
        )
    
    # Handle input action
    elif step_type == 'input':
        selector = config.get('selector', '')
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("input step requires a non-empty 'selector'")
        normalized['selector'] = selector
        text = config.get('text', config.get('value', ''))
        normalized['text'] = text if isinstance(text, str) else str(text)
        normalized['typing_delay'] = _coerce_number(
            config.get('typing_delay', config.get('typingDelay', 100)), 100, 0, 5000
        )
    
    # Handle if action — structured condition fields; nested
    # then_steps/else_steps are normalized recursively by _normalize_step.
    elif step_type == 'if':
        normalized['condition_type'] = config.get(
            'condition_type', config.get('conditionType', '')
        )
        normalized['condition_value'] = config.get(
            'condition_value', config.get('conditionValue', '')
        )
        normalized['condition_selector'] = config.get(
            'condition_selector', config.get('conditionSelector', '')
        )

    # Handle forLoopTimes action ('count' is an alias for 'iterations').
    elif step_type == 'forLoopTimes':
        normalized['iterations'] = _coerce_number(
            config.get('iterations', config.get('count', 5)), 5, 0, 1000
        )

    # Handle forLoopElements action — nested steps are normalized
    # recursively by _normalize_step.
    elif step_type == 'forLoopElements':
        selector = config.get('selector', '')
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("forLoopElements step requires a non-empty 'selector'")
        normalized['selector'] = selector
        normalized['max_items'] = _coerce_number(
            config.get('max_items', config.get('maxItems', 50)), 50, 0, 1000
        )

    # Handle while action — structured condition fields plus the
    # max-iterations guard and per-loop timeout; nested steps are
    # normalized recursively by _normalize_step.
    elif step_type == 'while':
        normalized['condition_type'] = config.get(
            'condition_type', config.get('conditionType', '')
        )
        normalized['condition_value'] = config.get(
            'condition_value', config.get('conditionValue', '')
        )
        normalized['condition_selector'] = config.get(
            'condition_selector', config.get('conditionSelector', '')
        )
        normalized['max_iterations'] = _coerce_number(
            config.get('max_iterations', config.get('maxIterations', 10)),
            10, 0, 1000,
        )
        normalized['timeout'] = _coerce_number(
            config.get('timeout', 60000), 60000, 1000, 600000
        )

    # For other actions or unmapped properties, copy all config as-is
    else:
        normalized = config.copy()

    # Preserve any additional properties not specifically mapped.
    # 'type' is not preserved as it may conflict with step type.
    # 'count' is folded into 'iterations' for forLoopTimes, so it is not
    # preserved separately there. L6: 'remark'/'description' ARE preserved
    # now — dropping them made every save/load round-trip lossy.
    excluded_keys = ['type']
    if step_type == 'forLoopTimes':
        excluded_keys.append('count')
    for key, value in config.items():
        if key not in normalized and key not in excluded_keys:
            normalized[key] = value

    return normalized


def _normalize_step(step_data: Any, label: str, _depth: int = 0) -> Optional[Dict[str, Any]]:
    """Normalize ONE RPA step (flat or config-nested).

    Returns the normalized step, or None for a malformed step (skipped
    instead of crashing, per P3-4). Nested step lists ('steps' on loops,
    'then_steps'/'else_steps' on 'if') are normalized recursively with
    the same rules, so a nested click written as
    ``{'type': 'click', 'config': {'selector': ...}}`` reaches the
    executor flattened like a top-level step. Depth is capped so a
    malformed deeply-nested document cannot recurse forever.
    Raises ValueError (with the step label attached) for e.g. an empty
    selector on click/input/forLoopElements.
    """
    # Skip malformed steps instead of crashing on .get() (P3-4).
    if not isinstance(step_data, dict):
        return None
    original_type = step_data.get('type', '')
    if not isinstance(original_type, str):
        return None

    if _depth > ScriptExecutor.MAX_NESTING_DEPTH:
        raise ValueError(
            f'{label}: nested steps too deep '
            f'(max {ScriptExecutor.MAX_NESTING_DEPTH})'
        )

    # Normalize the type
    step_type = normalize_action_type(original_type)

    # Get config (might be nested or flat)
    if 'config' in step_data:
        config = step_data.get('config', {})
    else:
        # Config is flat (properties at step level)
        config = {k: v for k, v in step_data.items() if k != 'type'}
    if not isinstance(config, dict):
        return None

    # Normalize the config (raises ValueError for e.g. an empty selector).
    try:
        normalized_config = normalize_step_config(step_type, config)
    except ValueError as exc:
        raise ValueError(f'{label}: {exc}') from exc

    # Recursively normalize nested step lists.
    for nested_key in ('steps', 'then_steps', 'else_steps'):
        nested = normalized_config.get(nested_key)
        if nested is None:
            continue
        if not isinstance(nested, list):
            # Malformed shape: validation rejects it on the load/save
            # paths; drop it here so the run path cannot crash on it.
            del normalized_config[nested_key]
            continue
        normalized_nested = []
        for nested_index, nested_step in enumerate(nested, 1):
            child = _normalize_step(
                nested_step, f'{label}.{nested_key}[{nested_index}]',
                _depth + 1,
            )
            if child is not None:
                normalized_nested.append(child)
        normalized_config[nested_key] = normalized_nested

    return {
        'type': step_type,
        **normalized_config
    }


def normalize_rpa_script(data: Any) -> Dict[str, Any]:
    """
    Normalize RPA script JSON to internal format.
    Handles multiple input formats:
    1. Array of steps with config objects
    2. Object with steps array
    3. Mixed formats
    """
    # If input is a list (array format), wrap it
    if isinstance(data, list):
        steps_data = data
    elif isinstance(data, dict):
        # If it already has 'steps', use it
        if 'steps' in data:
            steps_data = data['steps']
        else:
            # Single step object
            steps_data = [data]
    else:
        # Invalid format
        return {'name': 'Invalid Script', 'steps': []}

    # 'steps' itself must be a list (dict/None/str here is a wrong shape,
    # not a script) — return the Invalid Script sentinel instead of raising.
    if not isinstance(steps_data, list):
        return {'name': 'Invalid Script', 'steps': []}
    
    # Normalize each step (recursing into nested step lists).
    normalized_steps = []
    for index, step_data in enumerate(steps_data, 1):
        normalized_step = _normalize_step(step_data, f'RPA step {index}')
        if normalized_step is not None:
            normalized_steps.append(normalized_step)
    
    # Return in expected format
    result = {
        'name': data.get('name', 'Loaded Script') if isinstance(data, dict) else 'Loaded Script',
        'description': data.get('description', 'Script loaded from JSON') if isinstance(data, dict) else 'Script loaded from JSON',
        'steps': normalized_steps
    }
    # L6: unknown top-level keys (version, author, variables, ...) ride
    # through untouched so a save/load round-trip is not lossy. Only for
    # real script objects (with a 'steps' list) — a bare single step must
    # not leak its own fields to the top level.
    if isinstance(data, dict) and 'steps' in data:
        for key, value in data.items():
            if key not in result:
                result[key] = value
    return result


def normalize_playwright_cookies(raw_cookies: Any) -> tuple[List[Dict[str, Any]], int]:
    """Normalize imported cookies to Playwright-compatible format."""
    if isinstance(raw_cookies, dict):
        # L7a: accept a single cookie object or a {"cookies": [...]}
        # wrapper instead of rejecting every non-list outright.
        if isinstance(raw_cookies.get('cookies'), list):
            raw_cookies = raw_cookies['cookies']
        elif isinstance(raw_cookies.get('name'), str) and 'value' in raw_cookies:
            raw_cookies = [raw_cookies]
        else:
            return [], 0
    if not isinstance(raw_cookies, list):
        return [], 0

    normalized: List[Dict[str, Any]] = []
    skipped = 0
    valid_same_site = {'Lax', 'Strict', 'None'}
    same_site_map = {'lax': 'Lax', 'strict': 'Strict', 'none': 'None'}

    for cookie in raw_cookies:
        if not isinstance(cookie, dict):
            skipped += 1
            continue

        name = cookie.get('name')
        value = cookie.get('value')
        if not isinstance(name, str) or not name.strip() or not isinstance(value, str):
            skipped += 1
            continue

        normalized_cookie: Dict[str, Any] = {'name': name, 'value': value}

        url = cookie.get('url')
        domain = cookie.get('domain')
        if isinstance(url, str) and url.strip():
            normalized_cookie['url'] = url
        elif isinstance(domain, str) and domain.strip():
            normalized_cookie['domain'] = domain
            cookie_path = cookie.get('path')
            normalized_cookie['path'] = cookie_path if isinstance(cookie_path, str) and cookie_path else '/'
        else:
            skipped += 1
            continue

        if 'expires' in cookie:
            expires_value = cookie.get('expires')
            expires_parsed = None
            if isinstance(expires_value, (int, float)):
                expires_parsed = float(expires_value)
            else:
                try:
                    expires_parsed = float(str(expires_value))
                except (TypeError, ValueError):
                    expires_parsed = None
            if expires_parsed is not None and math.isfinite(expires_parsed):
                # L7b: some exporters store expires in milliseconds. A value
                # past year 2100 in seconds is ms ONLY when dividing by 1000
                # still leaves a future date — a plain divide would also
                # destroy far-future second sentinels (e.g. 9999999999 or
                # year-9999), turning them into 1970s dates.
                if expires_parsed > 4102444800 and expires_parsed / 1000 > time.time():
                    expires_parsed /= 1000
                if expires_parsed > 0 and expires_parsed <= time.time():
                    # Expired cookie: the browser would drop it (or
                    # Playwright would reject the whole batch) — skip it
                    # here with a count instead of losing every cookie.
                    skipped += 1
                    continue
                if expires_parsed > 0:
                    normalized_cookie['expires'] = expires_parsed
                # expires <= 0 means "session cookie" in most exporters —
                # keep the cookie without an expiry.
        for bool_key in ('httpOnly', 'secure'):
            bool_value = cookie.get(bool_key)
            if bool_value is None:
                continue
            if isinstance(bool_value, str):
                # bool("false") is True — parse the string properly.
                normalized_cookie[bool_key] = (
                    bool_value.strip().lower() not in ('', 'false', '0', 'no', 'off')
                )
            else:
                normalized_cookie[bool_key] = bool(bool_value)

        same_site = cookie.get('sameSite')
        if isinstance(same_site, str):
            same_site_clean = same_site_map.get(same_site.strip().lower(), '')
            if same_site_clean in valid_same_site:
                normalized_cookie['sameSite'] = same_site_clean

        # Playwright drops sameSite='None' cookies that are not Secure —
        # reject them here instead of silently losing the session cookie.
        if normalized_cookie.get('sameSite') == 'None' and not normalized_cookie.get('secure', False):
            skipped += 1
            continue

        normalized.append(normalized_cookie)

    return normalized, skipped


# ============================================================================
def parse_netscape_cookies(text: str) -> tuple[List[Dict[str, Any]], int]:
    """Parse a Netscape cookies.txt file into raw cookie dicts.

    Netscape format (one cookie per line, tab-separated, 7 fields):
    domain, flag, path, secure, expires, name, value. A leading
    '#HttpOnly_' on the domain marks the cookie httpOnly. Comment
    lines (starting with '#', except '#HttpOnly_') are skipped.
    Returns (raw_cookies, skipped_count); the dicts are fed through
    normalize_playwright_cookies(), so expiry/sameSite rules apply
    there too.
    """
    raw_cookies: List[Dict[str, Any]] = []
    skipped = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        http_only = False
        if stripped.startswith('#HttpOnly_'):
            http_only = True
            stripped = stripped[len('#HttpOnly_'):]
        elif stripped.startswith('#'):
            continue
        parts = stripped.split('\t')
        if len(parts) < 7:
            # Some exporters separate fields with spaces instead of tabs.
            parts = stripped.split()
        if len(parts) < 7:
            skipped += 1
            continue
        domain, flag, path, secure, expires_raw, name = parts[:6]
        value = parts[6]
        if len(parts) > 7:
            value = '\t'.join(parts[6:]) if '\t' in line else ' '.join(parts[6:])
        try:
            expires = float(expires_raw)
        except (TypeError, ValueError):
            expires = 0
        # L7c: the Netscape flag (TRUE = subdomains included) is preserved
        # as a leading-dot domain instead of being dropped.
        if flag.strip().upper() == 'TRUE' and not domain.startswith('.'):
            domain = '.' + domain
        cookie: Dict[str, Any] = {
            'domain': domain,
            'path': path or '/',
            'secure': secure.strip().upper() == 'TRUE',
            'expires': expires,
            'name': name,
            'value': value,
        }
        if http_only:
            cookie['httpOnly'] = True
        raw_cookies.append(cookie)
    return raw_cookies, skipped


def _looks_like_netscape_cookies(text: str) -> bool:
    """True when the text looks like a Netscape cookies.txt file."""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith('# Netscape') or stripped.startswith('#HttpOnly_'):
            return True
        parts = stripped.split('\t')
        if len(parts) >= 7:
            try:
                float(parts[4])
                return True
            except (TypeError, ValueError):
                pass
    return False


def _cookie_domains(cookies: List[Dict[str, Any]]) -> List[str]:
    """Sorted unique domains of a cookie list (for logging only).

    Never includes cookie names or values — domains only.
    """
    from urllib.parse import urlparse
    domains = set()
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        domain = (cookie.get('domain') or '').strip().lstrip('.')
        if not domain and cookie.get('url'):
            try:
                domain = urlparse(cookie['url']).netloc or ''
            except Exception:
                domain = ''
        if domain:
            domains.add(domain)
    return sorted(domains)



# MAIN GUI APPLICATION
# ============================================================================


def _format_license_expiry(expires_at):
    """Return a YYYY-MM-DD date from a license expiry string, else None.

    The license server's expires_at format was never observed live, so
    only a leading ISO date is trusted; anything else shows no date
    rather than a garbled one (D2/D11).
    """
    if not expires_at:
        return None
    match = re.match(r"(\d{4}-\d{2}-\d{2})", str(expires_at).strip())
    return match.group(1) if match else None


# ============================================================================
# ORBITA W3 — per-profile proxy picker + proxy health check thread
# ============================================================================

class ProfileProxyPickerWidget(QWidget):
    """Picker for ONE profile's assigned proxy (Orbita W3).

    A QComboBox listing "Use the shared pool (no assignment)" plus one
    entry per parsed pool proxy, shown masked (host:port [AUTH] — never
    a password). Selecting an entry assigns THAT proxy dict to the
    profile (profile["proxy"], the agreed W2 shape); selecting the pool
    entry clears the assignment (profile["proxy"] = None).

    W2's profile editor embeds this widget per profile: call
    set_pool_proxies(parsed_pool) when the pool text changes and
    set_profile(profile) when the edited profile changes; listen to
    assignment_changed (emits the new proxy dict, or None) and write
    it back to profile["proxy"]. The widget never writes the profile
    itself — the editor owns the record. Pure mapping logic lives in
    ProxyManager (resolve_profile_proxy / proxy_identity), so the
    selection always agrees with what the worker will run.
    """

    assignment_changed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pool_proxies: List[Dict[str, str]] = []
        self._profile: Optional[Dict[str, Any]] = None
        self._masker = ProxyManager()
        layout = QVBoxLayout(self)
        layout.setSpacing(6)
        layout.setContentsMargins(0, 0, 0, 0)
        picker_row = QHBoxLayout()
        picker_row.addWidget(QLabel('Assigned proxy:'))
        self.combo = QComboBox()
        self.combo.addItem('Use the shared pool (no assignment)', None)
        self.combo.currentIndexChanged.connect(self._on_selection_changed)
        self.combo.setToolTip(
            'Assign one proxy to this profile. The profile always runs '
            'on its assigned proxy — rotation only moves within the '
            'shared pool, never away from an assignment.')
        picker_row.addWidget(self.combo, 1)
        layout.addLayout(picker_row)
        self.status_label = QLabel('')
        self.status_label.setObjectName('hintLabel')
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

    def set_pool_proxies(self, proxies: List[Dict[str, str]]) -> None:
        """Rebuild the picker entries from the parsed pool."""
        self._pool_proxies = [dict(p) for p in (proxies or [])]
        current = self.selected_proxy()
        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.addItem('Use the shared pool (no assignment)', None)
        for proxy_config in self._pool_proxies:
            label = self._masker.mask_proxy_for_logging(proxy_config)
            self.combo.addItem(label, dict(proxy_config))
        self.combo.blockSignals(False)
        # Restore the selection (same identity, if it still exists).
        if current is not None:
            self.select_proxy(current)
        else:
            self.combo.setCurrentIndex(0)
        self._refresh_status()

    def set_profile(self, profile: Optional[Dict[str, Any]]) -> None:
        """Show the profile's current assignment (None = pool)."""
        self._profile = profile
        assigned, _error = ProxyManager.resolve_profile_proxy(profile)
        self.select_proxy(assigned)
        self._refresh_status()

    def select_proxy(self, proxy_config: Optional[Dict[str, str]]) -> None:
        """Select the picker entry matching a proxy dict (or the pool)."""
        if proxy_config is None:
            self.combo.setCurrentIndex(0)
            return
        identity = ProxyManager.proxy_identity(proxy_config)
        for index in range(1, self.combo.count()):
            data = self.combo.itemData(index)
            if isinstance(data, dict):
                try:
                    if ProxyManager.proxy_identity(data) == identity:
                        self.combo.setCurrentIndex(index)
                        return
                except Exception:
                    continue
        self.combo.setCurrentIndex(0)

    def selected_proxy(self) -> Optional[Dict[str, str]]:
        """The currently picked proxy dict, or None (shared pool)."""
        data = self.combo.currentData()
        return dict(data) if isinstance(data, dict) else None

    def _on_selection_changed(self, _index: int = 0) -> None:
        self._refresh_status()
        self.assignment_changed.emit(self.selected_proxy())

    def _refresh_status(self) -> None:
        selected = self.selected_proxy()
        if selected is None:
            self.status_label.setText(
                'No assignment: this profile uses the shared pool.')
            return
        health = self._masker.get_proxy_health(selected)
        masked = self._masker.mask_proxy_for_logging(selected)
        status = health.get('status', 'Unknown')
        self.status_label.setText(
            f'Assigned: {masked} — health: {status}')


class ProxyHealthCheckThread(QThread):
    """One-shot proxy health re-check off the GUI thread (Orbita W3).

    Builds a throwaway AutomationWorker, initialises Playwright,
    re-checks the given proxy text (non-destructive — nothing is
    dropped from the pool), shuts Playwright down, and emits
    health_ready with [(masked_proxy, status), ...]. On any setup
    failure it emits check_failed with a plain message instead.
    The GUI disables the button while this runs and re-enables it
    on either signal. Passwords never appear in any emitted value:
    labels are masked by ProxyManager.mask_proxy_for_logging.
    """

    health_ready = Signal(object)
    check_failed = Signal(str)

    def __init__(self, proxy_text: str, forced_format: str,
                 log_manager, parent=None):
        super().__init__(parent)
        self._proxy_text = proxy_text
        self._forced_format = forced_format
        self._log_manager = log_manager

    def run(self):
        try:
            asyncio.run(self._run_check())
        except Exception as exc:  # noqa: BLE001 — surfaced via signal
            self.check_failed.emit(f'Proxy health check failed: {exc}')

    async def _run_check(self):
        worker = AutomationWorker(
            {'proxy_enabled': True, 'proxy_list': self._proxy_text},
            self._log_manager)
        proxy_manager = worker.browser_manager.proxy_manager
        proxy_manager.proxy_enabled = True
        proxy_manager.proxy_list = proxy_manager.parse_proxy_list(
            self._proxy_text, forced_format=self._forced_format)
        if not proxy_manager.proxy_list:
            self.check_failed.emit(
                'No valid proxies to check — fix the invalid lines first.')
            return
        proxy_manager.initialize_queue()
        try:
            if not await worker.browser_manager.initialize():
                self.check_failed.emit(
                    'Could not initialise Playwright for the health check.')
                return
            results = await worker.recheck_pool_proxies()
            self.health_ready.emit(results)
        finally:
            try:
                await worker.browser_manager.close()
            except Exception:
                pass


class AppGUI(QMainWindow):
    """Main application GUI."""
    
    def __init__(self, license_expires_at=None):
        super().__init__()
        # License expiry (D2, P2): the activation dialog knows it;
        # main() passes it through so the sidebar can show
        # "Licensed until ...". None (or an unparseable value) means
        # the chip shows just "Licensed".
        self._license_expires_at = license_expires_at
        # Stored log lines for the Logs-tab level filter (D7, P2).
        self._log_entries = []
        self._log_filter = 'ALL'
        
        # Initialize security manager
        self.security_manager = None
        if SECURITY_AVAILABLE:
            try:
                self.security_manager = SecurityManager(
                    data_dir=app_data_path('security')
                )
            except Exception as e:
                print(f"Security initialization warning: {e}")
        
        self.log_manager = LogManager()
        # Round 26 (G5): verify the security directory's key material
        # at startup. Honest scope: this catches accidental corruption
        # or disk errors, not a determined attacker (the baseline is an
        # unsigned plaintext file in the same writable directory), so
        # it only logs a WARNING. Files created after the first run's
        # baseline are not covered until the baseline is re-established.
        if self.security_manager is not None:
            try:
                self.security_manager.ensure_key_material()
                integrity = self.security_manager.verify_integrity([
                    str(self.security_manager.hwid_file),
                    str(self.security_manager.salt_file),
                    str(self.security_manager.master_key_file),
                    str(self.security_manager.config_file),
                ])
            except Exception as e:
                integrity = {"verified": False, "modified_files": [],
                             "error": str(e)}
            if not integrity.get("verified", False):
                detail = (
                    f"modified files: {integrity.get('modified_files')}"
                    if integrity.get("modified_files")
                    else f"error: {integrity.get('error', 'unknown')}"
                )
                self.log_manager.log(
                    'Security integrity check failed: a key-material file '
                    'in the security directory is missing, unreadable, or '
                    f'changed ({detail}). This catches accidental '
                    'corruption or disk errors only - it cannot stop a '
                    'determined attacker. Stored cookies/config may be '
                    'unreadable.',
                    'WARNING'
                )
        self.automation_thread = None
        self.automation_worker = None
        # Centralized lifecycle manager (stability §1/§2): the single
        # automation slot, the single worker pool and the browser-launch
        # guard all consult this one object.
        self.lifecycle = APP_LIFECYCLE
        # Sweep B5/B14: run-generation counter — the stop watchdog only
        # acts on the run it was armed for, and automation_finished()
        # bumps it so a stale timer can never overwrite "● Ready".
        self._run_generation = 0
        self._stop_generation = -1
        self._stop_armed_thread = None
        self._stop_timeout_attempts = 0
        self._run_log_start = 0
        self._run_stats_timer = None
        # Create a reusable proxy manager for counting
        self._proxy_count_manager = ProxyManager()
        # Initialize storage for imported useragents and cookies
        self.imported_useragents = []
        self.imported_cookies = []
        
        # Rate limiter for automation requests (max 100 starts per minute)
        self.rate_limiter = RateLimiter(max_requests=100, time_window=60) if SECURITY_AVAILABLE else None

        # Load ad selector data before init_ui so the widget can populate itself
        self._ad_selector_data: List[Dict[str, Any]] = self._load_ad_selectors_settings()

        self.init_ui()
        self._load_cached_cookies()

    @Slot(bool, str)
    def handle_browser_setup(self, success: bool, message: str) -> None:
        """Update the GUI when the background browser check completes."""
        # Full sweep B2/B3: ignore a stale result from a check that was
        # superseded by a Retry after the watchdog fired — it must not
        # clear the new check's thread refs or stop its watchdog.
        sender_worker = self.sender()
        current_worker = getattr(self, '_browser_worker', None)
        if (
            sender_worker is not None
            and current_worker is not None
            and sender_worker is not current_worker
        ):
            return
        # Full sweep B2: the worker/thread are deleteLater'd on
        # finished — clear our references here (same pattern as the
        # activation dialog) so Retry never touches a deleted QThread.
        # Also stops the B3 watchdog: a finished check needs no timeout.
        watchdog = getattr(self, '_browser_setup_watchdog', None)
        if watchdog is not None:
            try:
                watchdog.stop()
            except RuntimeError:
                pass
        self._browser_setup_timed_out = False
        self._browser_thread = None
        self._browser_worker = None
        panel = getattr(self, 'downloads_panel', None)
        if panel is not None:
            panel.refresh()
        if success:
            self._set_missing_components_banner(False)
            self.retry_browser_setup_btn.setVisible(False)
            self.start_btn.setEnabled(True)
            self.start_btn.setToolTip("")
            self.statusBar().showMessage(message, 5000)
        else:
            # Never leave Start disabled with only a tooltip — point at the
            # download panel (P3-13 retry kept for re-checking).
            self.retry_browser_setup_btn.setVisible(True)
            self.statusBar().showMessage(
                f"{message} Download them from the 'Downloads' section in "
                "the sidebar, or use 'Retry browser setup' to re-check.",
                15000,
            )
            self.start_btn.setToolTip(message)
            self._set_missing_components_banner(True)
            # Quick fix: the pill used to say "● Ready" while Start
            # was disabled for missing browsers — say what is actually
            # blocking instead (existing 'error'/amber state, no new QSS).
            if not self._is_run_active():
                self._set_status_pill(
                    'error', '● Setup needed — download browsers')

    def retry_browser_setup(self) -> None:
        """Re-run browser provisioning without restarting the app."""
        existing_thread = getattr(self, '_browser_thread', None)
        if existing_thread is not None:
            try:
                running = isValid(existing_thread) and existing_thread.isRunning()
            except RuntimeError:
                # Full sweep B2: a deleted C++ object raises here —
                # treat it as gone, never as running.
                running = False
            if running:
                if getattr(self, '_browser_setup_timed_out', False):
                    # Full sweep B3: the watchdog already fired, so this
                    # thread is hung (Playwright spawn has no timeout).
                    # Terminate it so a fresh check can run — the worker
                    # only probes local executables and holds no locks.
                    try:
                        existing_thread.terminate()
                        existing_thread.wait(2000)
                    except RuntimeError:
                        pass
                    self._browser_thread = None
                    self._browser_worker = None
                else:
                    self.statusBar().showMessage('Browser setup is already running…', 5000)
                    return
            else:
                self._browser_thread = None
                self._browser_worker = None
        self.retry_browser_setup_btn.setVisible(False)
        self.start_btn.setEnabled(False)
        self.start_btn.setToolTip(
            'Browser components are missing. Download them from the "Downloads" '
            "section in the sidebar."
        )
        self.statusBar().showMessage('Re-checking browser components…')
        browser_thread = QThread(self)
        browser_worker = _BrowserSetupWorker()
        browser_worker.moveToThread(browser_thread)
        browser_thread.started.connect(browser_worker.run)
        browser_worker.status.connect(self.handle_browser_status)
        browser_worker.finished.connect(self.handle_browser_setup)
        browser_worker.finished.connect(browser_thread.quit)
        browser_worker.finished.connect(browser_worker.deleteLater)
        browser_thread.finished.connect(browser_thread.deleteLater)
        self._browser_thread = browser_thread
        self._browser_worker = browser_worker
        browser_thread.start()
        self._start_browser_setup_watchdog()

    _BROWSER_SETUP_TIMEOUT_MS = 60000

    def _start_browser_setup_watchdog(self) -> None:
        """Arm a one-shot timer that rescues a hung browser check (B3).

        The Playwright driver spawn inside browser_installation_status
        has no timeout, so a hung worker never emits finished and the
        user would otherwise sit forever with Start disabled and no
        Retry button. The timer is stopped by handle_browser_setup
        when the check reports normally.
        """
        old = getattr(self, '_browser_setup_watchdog', None)
        if old is not None:
            try:
                old.stop()
            except RuntimeError:
                pass
        self._browser_setup_timed_out = False
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(self._on_browser_setup_timeout)
        timer.start(self._BROWSER_SETUP_TIMEOUT_MS)
        self._browser_setup_watchdog = timer

    def _on_browser_setup_timeout(self) -> None:
        """The browser check never reported back — offer Retry (B3)."""
        thread = getattr(self, '_browser_thread', None)
        if thread is None:
            return
        try:
            running = isValid(thread) and thread.isRunning()
        except RuntimeError:
            return
        if not running:
            return
        self._browser_setup_timed_out = True
        self.retry_browser_setup_btn.setVisible(True)
        self._set_missing_components_banner(True)
        self.start_btn.setToolTip(
            'Browser check timed out. Use "Retry browser setup" to re-check.'
        )
        self.statusBar().showMessage(
            'Browser check timed out. Use "Retry browser setup" to re-check, '
            'or download browsers from the Downloads section.',
            15000,
        )

    @Slot(str)
    def handle_browser_status(self, message: str) -> None:
        self.statusBar().showMessage(message)
    
    def init_ui(self):
        """Initialize the user interface."""
        self.setWindowTitle(f'HUMANEX BOT v{load_app_version()}')
        self.setWindowIcon(QIcon(str(resource_path('assets', 'humanex_bot_v5.ico'))))
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        if available:
            # Full sweep B4: the 1200x700 floor used to overflow
            # screens narrower than 1200 px / shorter than 700 px
            # (window stuck out past the edges and could not be shrunk
            # to fit). Clamp both the window and its minimum size to
            # the available geometry.
            width = min(1600, available.width(), max(1200, int(available.width() * 0.88)))
            height = min(1000, available.height(), max(700, int(available.height() * 0.88)))
            left = available.left() + max(0, (available.width() - width) // 2)
            top = available.top() + max(0, (available.height() - height) // 2)
            self.setGeometry(left, top, width, height)
            self.setMinimumSize(
                min(available.width(), min(1200, max(900, available.width() - 24))),
                min(available.height(), min(700, max(600, available.height() - 24))),
            )
        else:
            self.setGeometry(100, 100, 1600, 900)
            self.setMinimumSize(1200, 700)
        
        # One app font (Round 9): Segoe UI on Windows, Qt falls back elsewhere.
        QApplication.setFont(QFont('Segoe UI', 10))

        # Apply modern color scheme
        self.setStyleSheet("""
            QMainWindow {
                background-color: #f8fafc;
            }
            QGroupBox {
                font-weight: bold;
                border: 1px solid #e2e8f0;
                border-radius: 12px;
                margin-top: 10px;
                padding-top: 12px;
                background-color: white;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 12px;
                padding: 0 5px;
                color: #1f2937;
                font-size: 13px;
            }
            QGroupBox#dangerSection {
                border: 1px solid #dc2626;
            }
            QGroupBox#dangerSection::title {
                color: #dc2626;
            }
            QPushButton {
                background-color: #ffffff;
                color: #1f2937;
                border: 1px solid #cbd5e1;
                border-radius: 8px;
                padding: 10px 16px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #f8fafc;
                border: 1px solid #94a3b8;
            }
            QPushButton:pressed {
                background-color: #f1f5f9;
                border: 1px solid #cbd5e1;
            }
            QPushButton:focus {
                border: 1px solid #0f766e;
                outline: none;
            }
            QPushButton:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
                border: 1px solid #e2e8f0;
            }
            QPushButton:checked {
                background-color: #0f766e;
                color: white;
                border: none;
            }
            QPushButton:checked:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
                border: none;
            }
            QPushButton[primary="true"] {
                background-color: #0f766e;
                color: white;
            }
            QPushButton[primary="true"]:hover {
                background-color: #0d5c56;
            }
            QPushButton[primary="true"]:pressed {
                background-color: #0b4f4a;
            }
            QPushButton[primary="true"]:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
            }
            QPushButton[go="true"] {
                background-color: #15803d;
                color: white;
            }
            QPushButton[go="true"]:hover {
                background-color: #166534;
            }
            QPushButton[go="true"]:pressed {
                background-color: #14532d;
            }
            QPushButton[go="true"]:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
            }
            QPushButton[danger="true"] {
                background-color: #dc2626;
                color: white;
            }
            QPushButton[danger="true"]:hover {
                background-color: #b91c1c;
            }
            QPushButton[danger="true"]:pressed {
                background-color: #991b1b;
            }
            QPushButton[danger="true"]:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
            }
            QPushButton[danger-outline="true"] {
                background-color: white;
                color: #dc2626;
                border: 1px solid #dc2626;
            }
            QPushButton[danger-outline="true"]:hover {
                background-color: #fef2f2;
            }
            QPushButton[danger-outline="true"]:pressed {
                background-color: #fee2e2;
            }
            QPushButton[danger-outline="true"]:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
                border: 1px solid #e2e8f0;
            }
            QLineEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {
                border: 1px solid #cbd5e1;
                border-radius: 8px;
                padding: 8px 10px;
                background-color: white;
                color: #1f2937;
            }
            QLineEdit:focus, QTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
                border: 1px solid #0f766e;
                background-color: #f0fdfa;
            }
            QLineEdit:disabled, QTextEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
                border: 1px solid #e2e8f0;
            }
            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 25px;
                border-left: 1px solid #cbd5e1;
                border-top-right-radius: 8px;
                border-bottom-right-radius: 8px;
                background-color: #f8fafc;
            }
            QComboBox::down-arrow {
                image: none;
                border: 2px solid #64748b;
                width: 6px;
                height: 6px;
                border-width: 0 2px 2px 0;
            }
            QComboBox QAbstractItemView {
                background-color: white;
                color: #1f2937;
                selection-background-color: #0f766e;
                selection-color: white;
                border: 1px solid #cbd5e1;
                outline: 0;
            }
            QComboBox QAbstractItemView::item {
                min-height: 25px;
                padding: 5px;
            }
            QComboBox QAbstractItemView::item:selected {
                background-color: #0f766e;
                color: white;
            }
            QComboBox QAbstractItemView::item:hover {
                background-color: #f0fdfa;
                color: #1f2937;
            }
            QSpinBox::up-button, QDoubleSpinBox::up-button {
                subcontrol-origin: border;
                subcontrol-position: top right;
                width: 20px;
                border-left: 1px solid #cbd5e1;
                border-bottom: 1px solid #cbd5e1;
                border-top-right-radius: 6px;
                background-color: #f8fafc;
            }
            QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover {
                background-color: #f1f5f9;
            }
            QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {
                image: none;
                border: 2px solid #64748b;
                width: 6px;
                height: 6px;
                border-width: 2px 2px 0 0;
            }
            QSpinBox::down-button, QDoubleSpinBox::down-button {
                subcontrol-origin: border;
                subcontrol-position: bottom right;
                width: 20px;
                border-left: 1px solid #cbd5e1;
                border-top: 1px solid #cbd5e1;
                border-bottom-right-radius: 6px;
                background-color: #f8fafc;
            }
            QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {
                background-color: #f1f5f9;
            }
            QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {
                image: none;
                border: 2px solid #64748b;
                width: 6px;
                height: 6px;
                border-width: 0 0 2px 2px;
            }
            QCheckBox {
                spacing: 6px;
            }
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                background-color: white;
            }
            QCheckBox::indicator:checked {
                background-color: #0f766e;
                border: 1px solid #0f766e;
            }
            QCheckBox::indicator:disabled {
                background-color: #f1f5f9;
                border: 1px solid #cbd5e1;
            }
            QCheckBox:disabled, QRadioButton:disabled {
                color: #94a3b8;
            }
            QRadioButton {
                spacing: 6px;
            }
            QRadioButton::indicator {
                width: 16px;
                height: 16px;
                border: 1px solid #cbd5e1;
                border-radius: 8px;
                background-color: white;
            }
            QRadioButton::indicator:checked {
                background-color: #0f766e;
                border: 1px solid #0f766e;
            }
            QSlider::groove:horizontal {
                height: 6px;
                background: #e2e8f0;
                border-radius: 3px;
            }
            QSlider::sub-page:horizontal {
                background: #0f766e;
                border-radius: 3px;
            }
            QSlider::handle:horizontal {
                background: white;
                border: 2px solid #0f766e;
                width: 16px;
                height: 16px;
                margin: -5px 0;
                border-radius: 8px;
            }
            QSlider:disabled::groove:horizontal {
                background: #f1f5f9;
            }
            QSlider:disabled::handle:horizontal {
                border: 2px solid #cbd5e1;
            }
            QSlider[accentRed="true"]::groove:horizontal {
                height: 8px;
                background: #e2e8f0;
                border-radius: 4px;
            }
            QSlider[accentRed="true"]::sub-page:horizontal {
                background: #dc2626;
                border-radius: 4px;
            }
            QSlider[accentRed="true"]::handle:horizontal {
                background: white;
                border: 2px solid #dc2626;
                width: 18px;
                height: 18px;
                margin: -6px 0;
                border-radius: 9px;
            }
            QProgressBar {
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                background-color: #f1f5f9;
                text-align: center;
                min-height: 18px;
                font-size: 12px;
                color: #1f2937;
            }
            QProgressBar::chunk {
                background-color: #0f766e;
                border-radius: 3px;
            }
            QListWidget {
                background-color: #ffffff;
                border: 1px solid #e2e8f0;
                border-radius: 8px;
                padding: 5px;
            }
            QListWidget::item {
                padding: 10px;
                margin: 2px;
                border-radius: 6px;
                background-color: white;
            }
            QListWidget::item:hover {
                background-color: #f0fdfa;
            }
            QListWidget::item:selected {
                background-color: #0f766e;
                color: white;
            }
            QListWidget::indicator:checked {
                background-color: #0f766e;
                border: 2px solid #0f766e;
                border-radius: 2px;
            }
            QListWidget::indicator:unchecked {
                background-color: #ffffff;
                border: 2px solid #cbd5e1;
                border-radius: 2px;
            }
            QTabWidget::pane {
                border-top: 1px solid #e2e8f0;
                background: transparent;
            }
            QTabBar::tab {
                padding: 10px 16px;
                color: #64748b;
                background: transparent;
                border: none;
            }
            QTabBar::tab:selected {
                color: #0f766e;
                border-bottom: 2px solid #0f766e;
                font-weight: bold;
            }
            QTabBar::tab:hover {
                background-color: #f0fdfa;
                color: #0f766e;
            }
            QLabel#statusPill {
                padding: 12px 16px;
                border-radius: 8px;
                font-weight: bold;
                font-size: 14px;
            }
            QLabel#statusPill[status="ready"] {
                background-color: #e2e8f0;
                color: #374151;
            }
            QLabel#statusPill[status="running"] {
                background-color: #15803d;
                color: white;
            }
            QLabel#statusPill[status="stopped"] {
                background-color: #475569;
                color: white;
            }
            QLabel#statusPill[status="error"] {
                background-color: #b45309;
                color: white;
            }
            QWidget#downloadRow {
                border-bottom: 1px solid #e2e8f0;
            }
            QWidget#downloadRow:hover {
                background-color: #f0fdfa;
            }
            QWidget#downloadRow[selected="true"] {
                background-color: #ccfbf1;
                border-left: 3px solid #0f766e;
            }
            QMessageBox {
                background-color: #f8fafc;
            }
            QMessageBox QLabel {
                color: #1f2937;
            }
            QScrollBar:vertical {
                background: #f1f5f9;
                width: 10px;
                border-radius: 5px;
                margin: 0;
            }
            QScrollBar::handle:vertical {
                background: #cbd5e1;
                border-radius: 5px;
                min-height: 30px;
            }
            QScrollBar::handle:vertical:hover {
                background: #94a3b8;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0;
            }
            QScrollBar:horizontal {
                background: #f1f5f9;
                height: 10px;
                border-radius: 5px;
                margin: 0;
            }
            QScrollBar::handle:horizontal {
                background: #cbd5e1;
                border-radius: 5px;
                min-width: 30px;
            }
            QScrollBar::handle:horizontal:hover {
                background: #94a3b8;
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0;
            }
            QStatusBar {
                background-color: #ffffff;
                border-top: 1px solid #e2e8f0;
                color: #475569;
                font-size: 12px;
            }
            QStatusBar::item {
                border: none;
            }
            QToolTip {
                background-color: #1f2937;
                color: white;
                border: none;
                padding: 6px 8px;
                border-radius: 6px;
                font-size: 12px;
            }
            QLabel#sectionTitle {
                color: #1f2937;
                padding: 0 0 4px 0;
            }
            QLabel#sectionSubtitle {
                color: #64748b;
                font-size: 12px;
                padding: 0 0 8px 0;
            }
            QLabel#hintLabel {
                color: #64748b;
                font-size: 12px;
            }
            QLabel#panelLabel {
                color: #1f2937;
                font-weight: bold;
                font-size: 13px;
                padding: 5px 0;
            }
            QLabel#valueLabel {
                color: #1f2937;
                font-weight: bold;
            }
            QScrollArea {
                border: none;
                background: transparent;
            }
            QMenu {
                background-color: white;
                border: 1px solid #e2e8f0;
                border-radius: 8px;
                padding: 4px;
            }
            QMenu::item {
                padding: 8px 16px;
                border-radius: 6px;
                color: #1f2937;
            }
            QMenu::item:selected {
                background-color: #f0fdfa;
                color: #0f766e;
            }
            QMenu::separator {
                height: 1px;
                background: #e2e8f0;
                margin: 4px 8px;
            }
        """)
        
        # Central widget
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        
        # Main layout
        main_layout = QHBoxLayout(central_widget)
        main_layout.setSpacing(0)
        main_layout.setContentsMargins(0, 0, 0, 0)
        
        # Content panel - Create first to initialize stacked_widget
        self.content_panel = self.create_content_panel()
        
        # Create sidebar navigation after content panel (so stacked_widget exists)
        self.sidebar = self.create_sidebar()
        main_layout.addWidget(self.sidebar)
        
        # Add content panel to layout
        main_layout.addWidget(self.content_panel)
        main_layout.setStretch(0, 0)
        main_layout.setStretch(1, 1)
    
    def create_sidebar(self) -> QWidget:
        """Create the original HumanexBot sidebar navigation."""
        sidebar = QWidget()
        sidebar.setFixedWidth(220)
        sidebar.setStyleSheet("""
            QWidget {
                background-color: #1f2937;
            }
            QPushButton {
                text-align: left;
                padding: 12px 16px;
                color: white;
                background-color: transparent;
                border: none;
                border-radius: 8px;
                font-size: 14px;
                border-left: 4px solid transparent;
                margin: 4px 8px;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 0.06);
                border-left: 4px solid #2dd4bf;
            }
            QPushButton:checked {
                background-color: #134e4a;
                border-left: 4px solid #2dd4bf;
            }
            QLabel {
                color: white;
                padding: 10px;
            }
        """)
        
        layout = QVBoxLayout(sidebar)
        layout.setSpacing(0)
        layout.setContentsMargins(0, 0, 0, 0)
        
        # App logo (image only — no text in the header). The .ico holds the
        # full logo artwork and QPixmap loads it with no extra dependency
        # (unlike the .svg, which needs QtSvg).
        title_widget = QWidget()
        title_layout = QVBoxLayout(title_widget)
        title_layout.setContentsMargins(20, 16, 20, 14)
        title_layout.setSpacing(0)

        logo_label = QLabel()
        logo_label.setAlignment(Qt.AlignCenter)
        logo_pixmap = QPixmap(str(resource_path('assets', 'humanex_bot_v5.ico')))
        if not logo_pixmap.isNull():
            logo_label.setPixmap(
                logo_pixmap.scaled(96, 96, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
        else:
            # Fallback to a compact text mark if the logo asset is missing.
            logo_label.setText('HUMANEX v5')
            logo_label.setFont(QFont('Segoe UI', 18, QFont.Bold))
            logo_label.setStyleSheet('color: white; padding: 0;')
        title_layout.addWidget(logo_label)

        # R25 S7: product wordmark under the logo.
        wordmark_label = QLabel('HUMANEX BOT')
        wordmark_font = QFont('Segoe UI', 11, QFont.Bold)
        wordmark_font.setLetterSpacing(QFont.PercentageSpacing, 150)
        wordmark_label.setFont(wordmark_font)
        wordmark_label.setAlignment(Qt.AlignCenter)
        wordmark_label.setStyleSheet('color: #8fa3b0; padding: 0;')
        title_layout.addWidget(wordmark_label)

        title_widget.setStyleSheet('background-color: #0f172a; border-bottom: 1px solid #374151;')
        layout.addWidget(title_widget)
        
        # Navigation buttons
        self.nav_button_group = QButtonGroup()
        self.nav_button_group.setExclusive(True)
        
        nav_items = [
            ('🔧 Website Traffic', 0),
            ('🧠 Traffic Behaviour', 1),
            ('🌐 Proxy Settings', 2),
            ('🧩 RPA Script Creator', 3),
            ('🎮 Control', 4),
            ('📋 Logs', 5),
            ('⬇️ Downloads', 6)
        ]
        
        section_labels = {0: 'SETUP', 4: 'RUN', 6: 'SYSTEM'}
        for text, idx in nav_items:
            if idx in section_labels:
                group_label = QLabel(section_labels[idx])
                group_font = QFont('Segoe UI', 9, QFont.Bold)
                group_font.setLetterSpacing(QFont.PercentageSpacing, 150)
                group_label.setFont(group_font)
                group_label.setStyleSheet('color: #8fa3b0; padding: 12px 16px 4px 16px;')
                layout.addWidget(group_label)
            btn = QPushButton(text)
            btn.setCheckable(True)
            self.nav_button_group.addButton(btn, idx)
            layout.addWidget(btn)
        
        # Connect button group's idClicked signal to switch_content
        self.nav_button_group.idClicked.connect(self.switch_content)
        
        # Set first button as checked
        self.nav_button_group.button(0).setChecked(True)

        layout.addStretch()
        
        # Footer with credit
        footer_widget = QWidget()
        # SaaS polish: a hairline above the footer separates the
        # version / license block from the navigation above it.
        footer_widget.setStyleSheet('QWidget { border-top: 1px solid #374151; }')
        footer_layout = QVBoxLayout(footer_widget)
        footer_layout.setContentsMargins(15, 15, 15, 15)
        footer_layout.setSpacing(5)
        
        version_label = QLabel(f'v{load_app_version()} • 2026')
        version_label.setAlignment(Qt.AlignCenter)
        version_label.setStyleSheet('color: #8fa3b0; font-size: 11px;')
        footer_layout.addWidget(version_label)
        
        # License state chip (D2): the main window previously showed
        # no license state at all. Text only unless main() passed an
        # expiry through (D2, P2).
        license_text = '✓ Licensed'
        _expiry = _format_license_expiry(getattr(self, '_license_expires_at', None))
        if _expiry:
            license_text = f'✓ Licensed until {_expiry}'
        self.license_chip = QLabel(license_text)
        self.license_chip.setAlignment(Qt.AlignCenter)
        self.license_chip.setStyleSheet('color: #2dd4bf; font-size: 11px;')
        footer_layout.addWidget(self.license_chip)
        
        credit_label = QLabel('Made with <a href="https://humanexbot.com" style="color: #2dd4bf; text-decoration: none;">HumanexBot</a>')
        credit_label.setAlignment(Qt.AlignCenter)
        credit_label.setStyleSheet('color: #8fa3b0; font-size: 10px;')
        credit_label.setOpenExternalLinks(True)
        credit_label.setTextFormat(Qt.RichText)
        footer_layout.addWidget(credit_label)
        
        layout.addWidget(footer_widget)
        
        return sidebar

    def switch_content(self, index: int):
        """Switch between different content sections."""
        self.stacked_widget.setCurrentIndex(index)
    
    def create_content_panel(self) -> QWidget:
        """Create content panel with stacked widget."""
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        
        # Stacked widget to hold different sections
        self.stacked_widget = QStackedWidget()
        
        # Add all sections
        self.stacked_widget.addWidget(self.create_website_tab())
        self.stacked_widget.addWidget(self.create_behavior_tab())
        self.stacked_widget.addWidget(self.create_proxy_tab())
        self.stacked_widget.addWidget(self.create_script_tab())
        self.stacked_widget.addWidget(self.create_control_tab())
        self.stacked_widget.addWidget(self.create_logs_tab())
        self.stacked_widget.addWidget(self.create_downloads_tab())
        
        # The content fills the available width (Round 12): the old
        # ~1200px cap + centring stretches left up to ~1600px of dead
        # space on a wide screen, and the card width jumped on every
        # tab switch (it tracked the current tab's widest content).
        # Width is now a function of window width only — left edges of
        # controls stay fixed on maximize/restore and on tab switches;
        # only the right edges of expanding inputs move.
        self.stacked_widget.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Expanding
        )
        layout.addWidget(self.stacked_widget)

        return panel
    
    def create_website_tab(self) -> QWidget:
        """Create website configuration tab."""
        # Create scroll area wrapper
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.NoFrame)
        # Round 12: content must wrap, never scroll sideways — a
        # horizontal scrollbar must never appear (it also caused the
        # Downloads intro text to clip at a scrolled offset).
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)
        
        # Section Title
        section_title = QLabel('🔧 Website Traffic Configuration')
        section_title.setFont(QFont('Segoe UI', 20, QFont.Bold))
        section_title.setObjectName('sectionTitle')
        layout.addWidget(section_title)
        section_subtitle = QLabel('Add target URLs and choose how each visit behaves.')
        section_subtitle.setObjectName('sectionSubtitle')
        section_subtitle.setWordWrap(True)
        layout.addWidget(section_subtitle)

        # Website URL - Multiple URLs Support
        self.url_group = QGroupBox('🌍 Website Configuration')
        url_layout = QVBoxLayout()
        url_layout.setSpacing(12)
        
        url_header_layout = QHBoxLayout()
        url_header_layout.addWidget(QLabel('Target URLs (one URL opens per browser):'))
        # M6: live count so a long list is not easy to lose track of.
        self.url_count_label = QLabel('')
        self.url_count_label.setObjectName('hintLabel')
        url_header_layout.addWidget(self.url_count_label)
        url_header_layout.addStretch()
        url_layout.addLayout(url_header_layout)
        
        # URL input and add button
        url_input_layout = QHBoxLayout()
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText('https://example.com')
        url_input_layout.addWidget(self.url_input)
        
        add_url_btn = QPushButton('➕ Add URL')
        add_url_btn.clicked.connect(self.add_url_to_list)
        url_input_layout.addWidget(add_url_btn)
        url_layout.addLayout(url_input_layout)
        
        # URL list widget
        self.url_list_widget = QListWidget()
        self.url_list_widget.setMaximumHeight(100)
        url_layout.addWidget(
            self._wrap_list_with_empty_state(
                self.url_list_widget, 'No URLs added yet — add one above.'
            )
        )
        # M6: restore the saved target URLs (bot_settings.json) so the
        # user does not re-add them on every launch.
        for _saved_url in self._load_target_urls():
            self.url_list_widget.addItem(_saved_url)
        self._refresh_url_count()
        
        # Remove URL button
        remove_url_btn = QPushButton('🗑 Remove Selected URL')
        remove_url_btn.clicked.connect(self.remove_url_from_list)
        remove_url_btn.setProperty('danger-outline', True)
        url_layout.addWidget(remove_url_btn)
        
        url_layout.addStretch()
        self.url_group.setLayout(url_layout)
        layout.addWidget(self.url_group)
        
        # Visit Type Section (NEW FEATURE)
        visit_type_group = QGroupBox('🔍 Visit Type')
        visit_type_layout = QVBoxLayout()
        visit_type_layout.setSpacing(12)
        
        # Radio buttons for visit type
        self.visit_type_group = QButtonGroup()
        self.visit_direct_radio = QRadioButton('Direct Visit')
        self.visit_referral_radio = QRadioButton('Referral Visit')
        self.visit_search_radio = QRadioButton('Search Visit')
        self.visit_high_cpc_radio = QRadioButton('💰 HIGH CPC/CPM Visit')
        self.visit_direct_radio.setChecked(True)
        
        self.visit_type_group.addButton(self.visit_direct_radio, 0)
        self.visit_type_group.addButton(self.visit_referral_radio, 1)
        self.visit_type_group.addButton(self.visit_search_radio, 2)
        self.visit_type_group.addButton(self.visit_high_cpc_radio, 3)
        
        visit_type_layout.addWidget(self.visit_direct_radio)
        visit_type_layout.addWidget(self.visit_referral_radio)
        visit_type_layout.addWidget(self.visit_search_radio)
        visit_type_layout.addWidget(self.visit_high_cpc_radio)
        
        # Connect signals to toggle visibility of sub-sections
        self.visit_referral_radio.toggled.connect(self.toggle_referral_section)
        self.visit_search_radio.toggled.connect(self.toggle_search_section)
        self.visit_high_cpc_radio.toggled.connect(self.toggle_high_cpc_section)
        
        visit_type_layout.addStretch()
        visit_type_group.setLayout(visit_type_layout)
        layout.addWidget(visit_type_group)
        
        # Referral Source Selector (ENHANCED UTM FEATURE)
        self.referral_group = QGroupBox('🔗 Advanced UTM Referral Traffic Generator')
        referral_layout = QVBoxLayout()
        referral_layout.setSpacing(12)
        
        # UTM Parameter Inputs
        utm_params_group = QGroupBox('📊 UTM Parameters')
        utm_params_layout = QFormLayout()
        utm_params_layout.setSpacing(12)
        

        # Campaign Name
        self.utm_campaign_input = QLineEdit()
        self.utm_campaign_input.setPlaceholderText('summer_sale_2024')
        self.utm_campaign_input.setMinimumWidth(240)
        utm_params_layout.addRow('Campaign Name:', self.utm_campaign_input)
        utm_params_layout.setFieldGrowthPolicy(QFormLayout.FieldsStayAtSizeHint)

        # UTM Medium
        self.utm_medium_combo = QComboBox()
        self.utm_medium_combo.addItems(['social', 'paid_social', 'influencer', 'referral', 'cpc', 'display'])
        self.utm_medium_combo.setMinimumWidth(240)
        utm_params_layout.addRow('UTM Medium:', self.utm_medium_combo)

        # UTM Term (optional)
        self.utm_term_input = QLineEdit()
        self.utm_term_input.setPlaceholderText('targeting_keywords (optional)')
        self.utm_term_input.setMinimumWidth(240)
        utm_params_layout.addRow('UTM Term (Optional):', self.utm_term_input)

        # UTM Content (optional)
        self.utm_content_input = QLineEdit()
        self.utm_content_input.setPlaceholderText('banner_ad_1 (optional)')
        self.utm_content_input.setMinimumWidth(240)
        utm_params_layout.addRow('UTM Content (Optional):', self.utm_content_input)
        
        utm_params_group.setLayout(utm_params_layout)
        referral_layout.addWidget(utm_params_group)
        
        # Social Platform Selector
        platform_selector_group = QGroupBox('🌐 Select Social Media Platforms')
        platform_grid = QGridLayout()
        platform_grid.setSpacing(12)
        
        platform_label = QLabel('Select platforms for referral traffic (multi-select):')
        platform_grid.addWidget(platform_label, 0, 0, 1, 3)
        
        # Checkboxes in 3 columns - 16+ social platforms
        self.referral_facebook = QCheckBox('✅ Facebook')
        self.referral_google = QCheckBox('✅ Google')
        self.referral_twitter = QCheckBox('✅ Twitter (X)')
        self.referral_telegram = QCheckBox('✅ Telegram')
        self.referral_instagram = QCheckBox('✅ Instagram')
        self.referral_reddit = QCheckBox('✅ Reddit')
        self.referral_linkedin = QCheckBox('✅ LinkedIn')
        self.referral_pinterest = QCheckBox('✅ Pinterest')
        self.referral_youtube = QCheckBox('✅ YouTube')
        self.referral_tiktok = QCheckBox('✅ TikTok')
        self.referral_whatsapp = QCheckBox('✅ WhatsApp')
        self.referral_snapchat = QCheckBox('✅ Snapchat')
        self.referral_discord = QCheckBox('✅ Discord')
        self.referral_medium = QCheckBox('✅ Medium')
        self.referral_quora = QCheckBox('✅ Quora')
        self.referral_tumblr = QCheckBox('✅ Tumblr')
        self.referral_vk = QCheckBox('✅ VK')
        self.referral_weibo = QCheckBox('✅ Weibo')
        self.referral_line = QCheckBox('✅ LINE')
        # Pin the three checkbox columns and let a trailing stretch
        # column absorb the extra width, so maximizing the window does
        # not spread the checkboxes apart.
        platform_grid.setColumnStretch(0, 0)
        platform_grid.setColumnStretch(1, 0)
        platform_grid.setColumnStretch(2, 0)
        platform_grid.setColumnStretch(3, 1)
        
        # Set default checked
        self.referral_facebook.setChecked(True)
        self.referral_google.setChecked(True)
        
        # Add to grid (3 columns for better space utilization)
        row = 1
        col = 0
        for checkbox in [
            self.referral_facebook, self.referral_google, self.referral_twitter,
            self.referral_telegram, self.referral_instagram, self.referral_reddit,
            self.referral_linkedin, self.referral_pinterest, self.referral_youtube,
            self.referral_tiktok, self.referral_whatsapp, self.referral_snapchat,
            self.referral_discord, self.referral_medium, self.referral_quora,
            self.referral_tumblr, self.referral_vk, self.referral_weibo, self.referral_line
        ]:
            platform_grid.addWidget(checkbox, row, col)
            col += 1
            if col >= 3:
                col = 0
                row += 1
        
        platform_selector_group.setLayout(platform_grid)
        referral_layout.addWidget(platform_selector_group)
        
        # Info label
        info_label = QLabel('ℹ️ UTM parameters will be automatically added to track referral traffic from selected platforms')
        info_label.setObjectName('hintLabel')
        info_label.setWordWrap(True)
        referral_layout.addWidget(info_label)
        
        referral_layout.addStretch()
        self.referral_group.setLayout(referral_layout)
        self.referral_group.setVisible(False)  # Hidden by default
        layout.addWidget(self.referral_group)
        
        # Search Settings (ENHANCED FEATURE - Multi-Engine Support)
        self.search_group = QGroupBox('🔎 Search Settings')
        search_layout = QVBoxLayout()
        search_layout.setSpacing(12)
        
        # Search Engine Selector
        search_layout.addWidget(QLabel('Search Engine:'))
        self.search_engine_combo = QComboBox()
        self.search_engine_combo.addItems(['Google', 'Bing', 'Yahoo', 'DuckDuckGo', 'Yandex', 'Baidu'])
        self.search_engine_combo.setToolTip('Select which search engine to use (only 1 at a time)')
        search_layout.addWidget(self.search_engine_combo)
        
        search_layout.addWidget(QLabel('Search Keyword:'))
        self.search_keyword_input = QLineEdit()
        self.search_keyword_input.setPlaceholderText('Enter keyword to search...')
        search_layout.addWidget(self.search_keyword_input)
        
        search_layout.addWidget(QLabel('Target Domain (full URL with https://):'))
        self.target_domain_input = QLineEdit()
        self.target_domain_input.setPlaceholderText('https://example.com')
        search_layout.addWidget(self.target_domain_input)
        
        info_label = QLabel('ℹ️ Bot will:\n'
                           '1. Open selected search engine in a new tab\n'
                           '2. Type the keyword in a human-like way\n'
                           '3. Search for the keyword\n'
                           '4. Scan top 10 results for target domain\n'
                           '5. Click on target domain if found\n'
                           '6. Perform scrolling behavior\n'
                           '📝 Note: Target URLs above are NOT needed for Search Visit')
        info_label.setObjectName('hintLabel')
        info_label.setWordWrap(True)
        search_layout.addWidget(info_label)
        
        search_layout.addStretch()
        self.search_group.setLayout(search_layout)
        self.search_group.setVisible(False)  # Hidden by default
        layout.addWidget(self.search_group)
        
        # HIGH CPC/CPM Mode Section
        self.high_cpc_group = QGroupBox('💰 HIGH CPC/CPM Mode Settings')
        high_cpc_layout = QVBoxLayout()
        high_cpc_layout.setSpacing(12)
        
        # High CPC Website URL
        high_cpc_layout.addWidget(QLabel('High CPC Website URL:'))
        self.high_cpc_url_input = QLineEdit()
        self.high_cpc_url_input.setPlaceholderText('https://high-cpc-website.com')
        high_cpc_layout.addWidget(self.high_cpc_url_input)
        
        # Target Domain URL
        high_cpc_layout.addWidget(QLabel('Target Domain URL:'))
        self.high_cpc_target_input = QLineEdit()
        self.high_cpc_target_input.setPlaceholderText('https://target-domain.com')
        high_cpc_layout.addWidget(self.high_cpc_target_input)
        
        # Stay Time
        stay_time_cpc_layout = QHBoxLayout()
        stay_time_cpc_layout.addWidget(QLabel('Target Stay Time (seconds):'))
        self.high_cpc_stay_time_input = QSpinBox()
        self.high_cpc_stay_time_input.setRange(30, 3600)
        self.high_cpc_stay_time_input.setValue(180)  # 3 minutes default
        self.high_cpc_stay_time_input.setSuffix(' sec')
        self.high_cpc_stay_time_input.setToolTip('Total time to spend on Target Domain')
        stay_time_cpc_layout.addWidget(self.high_cpc_stay_time_input)
        stay_time_cpc_layout.addStretch()
        high_cpc_layout.addLayout(stay_time_cpc_layout)
        
        # Info label
        info_label = QLabel('ℹ️ This mode will:\n'
                           '1. Open High CPC URL in 4 tabs with cookie handling\n'
                           '2. Perform shopping interaction in Tab 4 (add to bag, checkout, form filling)\n'
                           '3. Open Target Domain in 5th tab with scrolling and clicks\n'
                           '4. Close all tabs after stay time completes')
        info_label.setObjectName('hintLabel')
        info_label.setWordWrap(True)
        high_cpc_layout.addWidget(info_label)
        
        high_cpc_layout.addStretch()
        self.high_cpc_group.setLayout(high_cpc_layout)
        self.high_cpc_group.setVisible(False)  # Hidden by default
        layout.addWidget(self.high_cpc_group)
        
        # Traffic Settings
        traffic_group = QGroupBox('📊 Traffic Settings')
        traffic_layout = QVBoxLayout()
        traffic_layout.setSpacing(12)
        
        # Stay Time Settings
        traffic_layout.addWidget(QLabel('⏱️ Stay Time per Profile:'))
        
        # Stay Time input (for fixed time) - MOVED UP
        stay_time_layout = QHBoxLayout()
        stay_time_layout.addWidget(QLabel('  Stay Time (seconds):'))
        self.stay_time_input = QSpinBox()
        self.stay_time_input.setRange(10, 3600)  # 10 to 3600 seconds
        self.stay_time_input.setValue(120)  # 120 seconds default
        self.stay_time_input.setSuffix(' sec')
        self.stay_time_input.setToolTip('Fixed time in seconds to spend on each profile with scrolling up and down')
        stay_time_layout.addWidget(self.stay_time_input)
        stay_time_layout.addStretch()
        traffic_layout.addLayout(stay_time_layout)
        
        # Random Enable checkbox - MOVED HERE per requirements (below Stay Time, above Random Minimum)
        self.random_time_enabled = QCheckBox('🎲 Enable Random Time')
        self.random_time_enabled.setChecked(False)
        self.random_time_enabled.setToolTip('When enabled, uses random time between min and max. When disabled, uses fixed stay time.')
        self.random_time_enabled.toggled.connect(self.toggle_random_time_inputs)
        traffic_layout.addWidget(self.random_time_enabled)
        
        # Random time inputs (hidden by default)
        min_time_layout = QHBoxLayout()
        min_time_layout.addWidget(QLabel('  Random Minimum (seconds):'))
        self.min_time_input = QSpinBox()
        self.min_time_input.setRange(10, 3600)  # 10 to 3600 seconds
        self.min_time_input.setValue(120)  # 120 seconds default
        self.min_time_input.setSuffix(' sec')
        self.min_time_input.setToolTip('Minimum random time in seconds to spend on each profile')
        self.min_time_input.setEnabled(False)
        self.min_time_input.valueChanged.connect(self.validate_time_range)
        min_time_layout.addWidget(self.min_time_input)
        min_time_layout.addStretch()
        traffic_layout.addLayout(min_time_layout)
        
        max_time_layout = QHBoxLayout()
        max_time_layout.addWidget(QLabel('  Random Maximum (seconds):'))
        self.max_time_input = QSpinBox()
        self.max_time_input.setRange(10, 3600)  # 10 to 3600 seconds
        self.max_time_input.setValue(240)  # 240 seconds default
        self.max_time_input.setSuffix(' sec')
        self.max_time_input.setToolTip('Maximum random time in seconds to spend on each profile')
        self.max_time_input.setEnabled(False)
        self.max_time_input.valueChanged.connect(self.validate_time_range)
        max_time_layout.addWidget(self.max_time_input)
        max_time_layout.addStretch()
        traffic_layout.addLayout(max_time_layout)
        
        # Number of Browsers - horizontal slider (1–240)
        num_browsers_label = QLabel('Number of Browsers:')
        num_browsers_label.setObjectName('panelLabel')
        traffic_layout.addWidget(num_browsers_label)

        num_browsers_row = QHBoxLayout()
        self.number_of_browsers_slider = QSlider(Qt.Horizontal)
        self.number_of_browsers_slider.setRange(1, 240)
        self.number_of_browsers_slider.setValue(1)
        # R18: shared red slider style with the Random Ad Click
        # ratio slider (one accentRed QSS block).
        self.number_of_browsers_slider.setProperty('accentRed', True)
        self.number_of_browsers_slider.setToolTip(
            'Number of browser windows to launch simultaneously. '
            'Example: 20 = instantly opens 20 browser windows at once'
        )
        self.number_of_browsers_value_label = QLabel('1')
        self.number_of_browsers_value_label.setObjectName('valueLabel')
        self.number_of_browsers_value_label.setMinimumWidth(30)
        self.number_of_browsers_slider.valueChanged.connect(
            lambda v: self.number_of_browsers_value_label.setText(str(v))
        )
        num_browsers_row.addWidget(self.number_of_browsers_slider)
        num_browsers_row.addWidget(self.number_of_browsers_value_label)
        traffic_layout.addLayout(num_browsers_row)

        # D1 (spec §7): max same-proxy retries — how many times one
        # browser retries the SAME proxy after a failure before it
        # rotates to the next proxy. 0 = never retry the same proxy.
        # (A proxy that fails with a proxy error is never retried,
        # whatever this is set to.) Same row treatment as the other
        # spinners in this group.
        max_proxy_retries_row = QHBoxLayout()
        max_proxy_retries_row.addWidget(QLabel('Max retries per proxy:'))
        self.max_same_proxy_retries_spin = QSpinBox()
        self.max_same_proxy_retries_spin.setRange(0, 10)
        self.max_same_proxy_retries_spin.setValue(self._load_max_same_proxy_retries_setting())
        self.max_same_proxy_retries_spin.setToolTip(
            'How many times a browser retries the SAME proxy after a failure before moving to the next proxy (default 3). '
            '0 = never retry the same proxy — rotate immediately. '
            'Only applies when Proxy is enabled.'
        )
        self.max_same_proxy_retries_spin.valueChanged.connect(self._save_max_same_proxy_retries_setting)
        max_proxy_retries_row.addWidget(self.max_same_proxy_retries_spin)
        max_proxy_retries_row.addStretch()
        traffic_layout.addLayout(max_proxy_retries_row)

        zoom_level_row = QHBoxLayout()
        zoom_level_row.addWidget(QLabel('Zoom out level:'))
        self.zoom_level_combo = QComboBox()
        for zoom_level in ZOOM_LEVELS:
            self.zoom_level_combo.addItem(f'{zoom_level}%', zoom_level)
        # R18: persist the picked level in bot_settings.json (it
        # used to reset to 25% on every launch).
        self.zoom_level_combo.setCurrentIndex(
            ZOOM_LEVELS.index(self._load_zoom_level_setting())
        )
        self.zoom_level_combo.currentIndexChanged.connect(self._save_zoom_level_setting)
        self.zoom_level_combo.setEnabled(True)
        zoom_level_row.addWidget(self.zoom_level_combo)
        zoom_level_row.addStretch()
        traffic_layout.addLayout(zoom_level_row)

        # Grid View: tile launched browser windows in a grid on the screen
        # (the compact tiling the worker already applies). Works together
        # with the Zoom out level — zoomed-out pages inside small tiles.
        self.grid_view_check = QCheckBox('🔲 Grid View — tile browser windows in a grid')
        self.grid_view_check.setChecked(self._load_grid_view_setting())
        self.grid_view_check.setToolTip(
            'Arrange each launched browser window in a grid on the screen '
            '(rows and columns sized from Number of Browsers). Off leaves '
            'windows at their default size and position.'
        )
        self.grid_view_check.toggled.connect(self._save_grid_view_setting)
        traffic_layout.addWidget(self.grid_view_check)
        
        traffic_layout.addWidget(QLabel('Content Interaction % (0-100):'))
        self.content_ratio_input = QSpinBox()
        self.content_ratio_input.setRange(0, 100)
        self.content_ratio_input.setValue(85)
        self.content_ratio_input.setToolTip('Chance each browsing loop interacts with page content (text highlight / scroll back) instead of just scrolling.')
        # Same row treatment as the other spinners in this group —
        # a bare spinbox in a VBox stretches full-width.
        content_ratio_row = QHBoxLayout()
        content_ratio_row.addWidget(self.content_ratio_input)
        content_ratio_row.addStretch()
        traffic_layout.addLayout(content_ratio_row)
        
        traffic_layout.addStretch()
        traffic_group.setLayout(traffic_layout)
        layout.addWidget(traffic_group)
        
        layout.addStretch(1)
        
        scroll_area.setWidget(widget)
        return scroll_area
    
    def toggle_referral_section(self, checked):
        """Toggle visibility of referral source selector."""
        self.referral_group.setVisible(checked)
        # Show URL group for referral visits
        if checked:
            self.url_group.setVisible(True)
    
    def toggle_search_section(self, checked):
        """Toggle visibility of search settings."""
        self.search_group.setVisible(checked)
        # Hide URL group for search visits since we use keyword + target domain instead
        if checked:
            self.url_group.setVisible(False)
        else:
            # Show URL group when not search visit (unless it's HIGH CPC visit)
            if not self.visit_high_cpc_radio.isChecked():
                self.url_group.setVisible(True)
    
    def _load_target_urls(self) -> List[str]:
        """Saved target URLs, defaulting to an empty list (M6).

        Same bot_settings.json pattern as the device/engine settings:
        a missing, unreadable or invalid value falls back to [].
        Only non-empty strings survive, de-duplicated in saved order.
        """
        stored = self._load_bot_setting('target_urls', [])
        urls: List[str] = []
        if isinstance(stored, list):
            for item in stored:
                if isinstance(item, str):
                    url = item.strip()
                    if url and url not in urls:
                        urls.append(url)
        return urls

    def _save_target_urls(self) -> None:
        """Persist the current target URL list to bot_settings.json (M6)."""
        urls = []
        for i in range(self.url_list_widget.count()):
            url = self.url_list_widget.item(i).text().strip()
            if url:
                urls.append(url)
        self._save_bot_setting('target_urls', urls)

    def _refresh_url_count(self) -> None:
        """Update the 'N URL(s)' label next to the target URL list (M6)."""
        count = self.url_list_widget.count()
        label = getattr(self, 'url_count_label', None)
        if label is not None:
            label.setText(f'{count} URL{"s" if count != 1 else ""}')

    def add_url_to_list(self):
        """Add URL from input to list widget."""
        # L1: the shared validator (same rule as Start) + a duplicate
        # check, like the ad-selector Add. Dot-less hosts such as
        # http://localhost:8080 are legitimate targets. An empty
        # input stays a silent no-op, as before.
        raw = self.url_input.text().strip()
        if not raw:
            return
        url = normalize_url(raw)
        if url is None:
            QMessageBox.warning(self, 'Check input', 'Please enter a valid URL (e.g. https://example.com or http://localhost:8080), then press Add URL.')
            return
        for i in range(self.url_list_widget.count()):
            if self.url_list_widget.item(i).text().strip() == url:
                QMessageBox.information(self, 'Check input', 'This URL is already in the list.')
                return
        self.url_list_widget.addItem(url)
        self.url_input.clear()
        self._save_target_urls()
        self._refresh_url_count()

    def remove_url_from_list(self):
        """Remove selected URL from list widget."""
        current_item = self.url_list_widget.currentItem()
        if current_item:
            self.url_list_widget.takeItem(self.url_list_widget.row(current_item))
            self._save_target_urls()
            self._refresh_url_count()
    
    def create_behavior_tab(self) -> QWidget:
        """Create behavior settings tab."""
        # Create scroll area wrapper
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.NoFrame)
        # Round 12: content must wrap, never scroll sideways — a
        # horizontal scrollbar must never appear (it also caused the
        # Downloads intro text to clip at a scrolled offset).
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)
        
        # Section Title
        section_title = QLabel('🧠 Traffic Behaviour Configuration')
        section_title.setFont(QFont('Segoe UI', 20, QFont.Bold))
        section_title.setObjectName('sectionTitle')
        layout.addWidget(section_title)
        section_subtitle = QLabel('How the bot acts human — scrolling, pauses, clicks and devices.')
        section_subtitle.setObjectName('sectionSubtitle')
        section_subtitle.setWordWrap(True)
        layout.addWidget(section_subtitle)

        platform_group = QGroupBox('Traffic Behaviour Platform')
        platform_layout = QFormLayout()
        platform_layout.setFieldGrowthPolicy(QFormLayout.FieldsStayAtSizeHint)
        # One checkbox per device: the user can run ONE device on its own
        # or mix several — the selection drives the launched browser (UA +
        # platform + viewport + touch) and is never overridden by a single
        # device_mode. This replaces the old single "Device mode" combo
        # (the Desktop-selected-but-Mobile-Chrome-opens bug) and the
        # Orientation combo, which the user asked to remove.
        device_checks_widget = QWidget()
        device_checks_layout = QVBoxLayout(device_checks_widget)
        device_checks_layout.setContentsMargins(0, 0, 0, 0)
        device_checks_layout.setSpacing(6)
        self.device_desktop_check = QCheckBox('Desktop')
        self.device_desktop_check.setToolTip('Desktop Chrome (desktop UA, viewport, no touch)')
        self.device_android_check = QCheckBox('Android')
        self.device_android_check.setToolTip('Android Chrome (mobile UA, viewport, touch)')
        self.device_tablet_check = QCheckBox('Tablet')
        self.device_tablet_check.setToolTip('Tablet Chrome (tablet UA, viewport, touch)')
        for _check in (self.device_desktop_check, self.device_android_check, self.device_tablet_check):
            device_checks_layout.addWidget(_check)
        _saved_devices = self._load_device_selection()
        self.device_desktop_check.setChecked('desktop' in _saved_devices)
        self.device_android_check.setChecked('android' in _saved_devices)
        self.device_tablet_check.setChecked('tablet' in _saved_devices)
        for _check in (self.device_desktop_check, self.device_android_check, self.device_tablet_check):
            _check.toggled.connect(self._on_device_check_toggled)
        platform_layout.addRow('Devices:', device_checks_widget)
        platform_group.setLayout(platform_layout)
        layout.addWidget(platform_group)
        
        
        # Human Behavior
        behavior_group = QGroupBox('🧠 Human Behavior')
        behavior_layout = QVBoxLayout()
        behavior_layout.setSpacing(12)
        
        behavior_layout.addWidget(QLabel('Scroll Depth % (30-100):'))
        self.scroll_depth_input = QSpinBox()
        self.scroll_depth_input.setRange(30, 100)
        self.scroll_depth_input.setValue(70)
        self.scroll_depth_input.setToolTip('How far down the page each visit scrolls (percent of page height).')
        # Same row treatment as the other spinners — a bare spinbox
        # in a VBox stretches full-width.
        scroll_depth_row = QHBoxLayout()
        scroll_depth_row.addWidget(self.scroll_depth_input)
        scroll_depth_row.addStretch()
        behavior_layout.addLayout(scroll_depth_row)
        
        self.enable_mouse_movement = QCheckBox('🖱 Enable Mouse Movement Simulation')
        self.enable_mouse_movement.setChecked(True)
        self.enable_mouse_movement.setToolTip('When off, the bot never moves the mouse — scrolling, clicks and highlighting happen without mouse movement.')
        behavior_layout.addWidget(self.enable_mouse_movement)
        
        self.enable_idle_pauses = QCheckBox('⏸ Enable Idle Pauses')
        self.enable_idle_pauses.setChecked(True)
        self.enable_idle_pauses.setToolTip('When off, the reading/idle pauses between scrolls are skipped.')
        behavior_layout.addWidget(self.enable_idle_pauses)
        
        idle_pauses_info = QLabel('ℹ️ Simulates natural reading pauses (2-5 seconds) to mimic human browsing patterns')
        idle_pauses_info.setObjectName('hintLabel')
        idle_pauses_info.setStyleSheet('padding-left: 25px;')
        idle_pauses_info.setWordWrap(True)
        behavior_layout.addWidget(idle_pauses_info)
        
        self.enable_text_highlight = QCheckBox('✏️ Enable Text Highlighting')
        self.enable_text_highlight.setChecked(False)
        behavior_layout.addWidget(self.enable_text_highlight)
        
        highlight_info = QLabel('ℹ️ Randomly highlights text like human reading behavior')
        highlight_info.setObjectName('hintLabel')
        highlight_info.setStyleSheet('padding-left: 25px;')
        highlight_info.setWordWrap(True)
        behavior_layout.addWidget(highlight_info)
        
        behavior_layout.addStretch()
        behavior_group.setLayout(behavior_layout)
        layout.addWidget(behavior_group)
        
        # Interaction Settings (Simplified)
        interaction_group = QGroupBox('🔗 Interaction Settings')
        interaction_layout = QVBoxLayout()
        interaction_layout.setSpacing(12)
        
        self.enable_interaction = QCheckBox('✅ Enable Interaction')
        self.enable_interaction.setChecked(False)
        interaction_layout.addWidget(self.enable_interaction)
        
        info_label = QLabel('ℹ️ Advanced human behavior: click posts, explore pages, follow links, natural scrolling')
        info_label.setObjectName('hintLabel')
        info_label.setWordWrap(True)
        interaction_layout.addWidget(info_label)
        
        interaction_layout.addStretch()
        interaction_group.setLayout(interaction_layout)
        layout.addWidget(interaction_group)
        
        # Page Visit Settings (NEW FEATURE)
        page_visit_group = QGroupBox('📄 Page Visit Settings')
        page_visit_layout = QVBoxLayout()
        page_visit_layout.setSpacing(12)
        
        self.enable_extra_pages = QCheckBox('✅ Enable Extra Pages (navigate to other pages)')
        self.enable_extra_pages.setChecked(False)
        self.enable_extra_pages.stateChanged.connect(self.toggle_page_visit_settings)
        page_visit_layout.addWidget(self.enable_extra_pages)
        
        page_visit_layout.addWidget(QLabel('🔢 Maximum Pages:'))
        self.max_pages_input = QSpinBox()
        self.max_pages_input.setRange(1, 100)  # Increased range from 50 to 100
        self.max_pages_input.setValue(5)
        self.max_pages_input.setEnabled(False)
        # Same row treatment as the other spinners — a bare spinbox
        # in a VBox stretches full-width.
        max_pages_row = QHBoxLayout()
        max_pages_row.addWidget(self.max_pages_input)
        max_pages_row.addStretch()
        page_visit_layout.addLayout(max_pages_row)
        
        page_visit_layout.addStretch()
        page_visit_group.setLayout(page_visit_layout)
        layout.addWidget(page_visit_group)
        
        # Consent Manager
        consent_group = QGroupBox('🍪 Consent & Popup Handler')
        consent_layout = QVBoxLayout()
        consent_layout.setSpacing(12)
        
        self.enable_consent = QCheckBox('✅ Auto-handle Cookie Banners')
        self.enable_consent.setChecked(True)
        consent_layout.addWidget(self.enable_consent)
        
        self.enable_popups = QCheckBox('✅ Auto-handle Popups')
        self.enable_popups.setChecked(True)
        consent_layout.addWidget(self.enable_popups)
        
        consent_layout.addStretch()
        consent_group.setLayout(consent_layout)
        layout.addWidget(consent_group)
        
        # ── Random Ad Click Settings ──────────────────────────────────────
        # The group-box title already reads "Random Ad Click Settings",
        # so no second red title label inside it (the old duplicate
        # stacked two identical headings on top of each other).
        random_ad_group = QGroupBox('🎯 Random Ad Click Settings')
        # R18: red section accent (border + title only — a full red
        # background would read as an error state; danger red already
        # means destructive elsewhere in this UI).
        random_ad_group.setObjectName('dangerSection')
        random_ad_layout = QVBoxLayout()
        random_ad_layout.setSpacing(12)

        # Single main toggle
        self.enable_random_ad_clicking = QCheckBox('✅ Enable Random Ad Clicking')
        self.enable_random_ad_clicking.setChecked(False)
        random_ad_layout.addWidget(self.enable_random_ad_clicking)

        # Click Ratio slider
        ratio_label = QLabel('Click Ratio % (1–100):')
        ratio_label.setObjectName('panelLabel')
        random_ad_layout.addWidget(ratio_label)

        ratio_row = QHBoxLayout()
        self.random_click_ratio_slider = QSlider(Qt.Horizontal)
        self.random_click_ratio_slider.setRange(1, 100)
        self.random_click_ratio_slider.setValue(50)
        # R18: shared red slider style with the Number of Browsers
        # slider (one accentRed QSS block).
        self.random_click_ratio_slider.setProperty('accentRed', True)
        self.random_click_ratio_label = QLabel('50%')
        self.random_click_ratio_label.setObjectName('valueLabel')
        self.random_click_ratio_label.setMinimumWidth(40)
        self.random_click_ratio_slider.valueChanged.connect(
            lambda v: self.random_click_ratio_label.setText(f'{v}%')
        )
        ratio_row.addWidget(self.random_click_ratio_slider)
        ratio_row.addWidget(self.random_click_ratio_label)
        random_ad_layout.addLayout(ratio_row)

        # ── Ad Selectors panel ────────────────────────────────────────────
        ad_sel_label = QLabel('Ad Selectors:')
        ad_sel_label.setObjectName('panelLabel')
        random_ad_layout.addWidget(ad_sel_label)

        # Scrollable checklist
        self.ad_selectors_list = QListWidget()
        self.ad_selectors_list.setSelectionMode(QListWidget.ExtendedSelection)
        self.ad_selectors_list.setMinimumHeight(180)
        # (List styling now comes from the global QListWidget rules.)
        # Populate the list from the current in-memory selector data
        for entry in self._ad_selector_data:
            item = QListWidgetItem(entry['selector'])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if entry['enabled'] else Qt.Unchecked)
            self.ad_selectors_list.addItem(item)
        random_ad_layout.addWidget(
            self._wrap_list_with_empty_state(
                self.ad_selectors_list, 'No selectors — add one to target ads.'
            )
        )

        # Bottom action buttons
        ad_btn_row = QHBoxLayout()
        btn_add_sel = QPushButton('+ Add')
        btn_add_sel.clicked.connect(self._ad_selector_add)

        btn_rem_sel = QPushButton('Remove')
        btn_rem_sel.clicked.connect(self._ad_selector_remove)

        btn_tog_sel = QPushButton('Toggle all')
        btn_tog_sel.clicked.connect(self._ad_selector_toggle_all)

        ad_btn_row.addWidget(btn_add_sel)
        ad_btn_row.addWidget(btn_rem_sel)
        ad_btn_row.addWidget(btn_tog_sel)
        ad_btn_row.addStretch()
        random_ad_layout.addLayout(ad_btn_row)

        random_ad_layout.addStretch()
        random_ad_group.setLayout(random_ad_layout)
        layout.addWidget(random_ad_group)

        # ── Browser Engines ───────────────────────────────────────────────
        browser_engine_group = QGroupBox('⚙️ Browser Engines')
        browser_engine_layout = QVBoxLayout()
        browser_engine_layout.setSpacing(8)

        engine_info = QLabel(
            'Select one or more engines.  Sessions rotate between selected engines.'
        )
        engine_info.setObjectName('hintLabel')
        engine_info.setWordWrap(True)
        browser_engine_layout.addWidget(engine_info)


        # The engine selection is persisted in bot_settings.json (key
        # 'selected_browser_engines') so a chosen Orbita stays chosen
        # after a restart. Nothing selected falls back to Chromium.
        _saved_engines = self._load_engine_selection()
        self.engine_chromium_check = QCheckBox('Chrome / Chromium')
        self.engine_chromium_check.setChecked('Chromium' in _saved_engines)
        self.engine_chromium_check.toggled.connect(self._save_engine_selection)
        browser_engine_layout.addWidget(self.engine_chromium_check)

        # The bot's Firefox IS the Playwright build (Windows brands it
        # "Nightly", mozilla-central build) — the engine is unchanged;
        # the label just says "Firefox" now (Round 23, user request).
        # No launch change.
        self.engine_firefox_check = QCheckBox('Firefox')
        self.engine_firefox_check.setChecked('Firefox' in _saved_engines)
        self.engine_firefox_check.toggled.connect(self._save_engine_selection)
        browser_engine_layout.addWidget(self.engine_firefox_check)

        self.engine_orbita_check = QCheckBox('Orbita')
        self.engine_orbita_check.setChecked('Orbita' in _saved_engines)
        self.engine_orbita_check.toggled.connect(self._save_engine_selection)
        self.engine_orbita_check.setToolTip(
            "GoLogin's Chromium-based browser, downloaded by this bot into "
            "its own folder (Downloads section) — no GoLogin app needed. "
            "Sessions rotate between the selected engines."
        )
        browser_engine_layout.addWidget(self.engine_orbita_check)

        browser_engine_layout.addStretch()
        browser_engine_group.setLayout(browser_engine_layout)
        layout.addWidget(browser_engine_group)
        
        layout.addStretch(1)
        
        scroll_area.setWidget(widget)
        return scroll_area
    
    def toggle_page_visit_settings(self, state):
        """Enable/disable page visit inputs based on checkbox state."""
        # PySide6 stateChanged emits int (0=unchecked, 2=checked), compare with enum or value
        enabled = state in (Qt.Checked, Qt.Checked.value)
        self.max_pages_input.setEnabled(enabled)
    
    def toggle_rpa_mode(self, state):
        """Enable/disable other features based on RPA mode checkbox state.
        
        When RPA MODE is enabled:
        - Activates CONSENT_POPUP Handler (enable_consent, enable_popups)
        - Keeps the selected Traffic Behaviour Platform profile available
        - Disables all other traffic/behavior settings
        
        When RPA MODE is disabled:
        - Deactivates HIGH CPC/CPM Visit mode
        - Re-enables all settings
        """
        # PySide6 stateChanged emits int (0=unchecked, 2=checked), compare with enum or value
        rpa_mode_enabled = state in (Qt.Checked, Qt.Checked.value)
        
        # When RPA mode is enabled, disable all other features EXCEPT proxy, concurrent, consent handlers, and platform
        # When disabled, enable all features
        disable_features = rpa_mode_enabled
        
        # IMPORTANT: Keep concurrent and proxy ENABLED when RPA mode is on
        # Disable/enable all traffic settings except proxy and concurrent
        self.stay_time_input.setEnabled(not disable_features)
        self.random_time_enabled.setEnabled(not disable_features)
        self.min_time_input.setEnabled(not disable_features and self.random_time_enabled.isChecked())
        self.max_time_input.setEnabled(not disable_features and self.random_time_enabled.isChecked())
        # KEEP NUMBER OF BROWSERS ENABLED IN RPA MODE
        self.number_of_browsers_slider.setEnabled(True)  # Always enabled
        self.content_ratio_input.setEnabled(not disable_features)
        
        # The device checkboxes stay available in RPA mode.
        self.device_desktop_check.setEnabled(True)
        self.device_android_check.setEnabled(True)
        self.device_tablet_check.setEnabled(True)
        
        # Disable/enable visit type settings
        self.visit_direct_radio.setEnabled(not disable_features)
        self.visit_referral_radio.setEnabled(not disable_features)
        self.visit_search_radio.setEnabled(not disable_features)
        
        # REQUIREMENT: Disable HIGH CPC/CPM Visit when RPA mode is disabled or enabled
        # When RPA mode is enabled, HIGH CPC should be disabled
        # When RPA mode is disabled, HIGH CPC is restored to user's previous choice
        if rpa_mode_enabled:
            # Store the current state before disabling
            if not hasattr(self, '_high_cpc_previous_state'):
                self._high_cpc_previous_state = self.visit_high_cpc_radio.isChecked()
            # Disable HIGH CPC/CPM Visit mode when RPA is enabled
            self.visit_high_cpc_radio.setEnabled(False)
            if self.visit_high_cpc_radio.isChecked():
                # Uncheck it and switch to direct visit
                self.visit_direct_radio.setChecked(True)
        else:
            # Re-enable HIGH CPC/CPM Visit mode when RPA is disabled
            self.visit_high_cpc_radio.setEnabled(True)
            # Restore the user's previous HIGH CPC choice (P3-11).
            if hasattr(self, '_high_cpc_previous_state'):
                self.visit_high_cpc_radio.setChecked(self._high_cpc_previous_state)
        
        # Disable/enable URL input
        self.url_input.setEnabled(not disable_features)
        self.url_list_widget.setEnabled(not disable_features)
        
        # Disable/enable behavior settings
        self.enable_interaction.setEnabled(not disable_features)
        self.enable_extra_pages.setEnabled(not disable_features)
        
        # REQUIREMENT: Keep consent handlers ENABLED and ACTIVATED when RPA mode is ON
        if rpa_mode_enabled:
            # Force enable consent handlers when RPA mode is activated
            self.enable_consent.setChecked(True)
            self.enable_popups.setChecked(True)
            # Keep them enabled so user can see they're active but disable changing them
            self.enable_consent.setEnabled(True)
            self.enable_popups.setEnabled(True)
        else:
            # Allow user to change consent handlers when RPA mode is off
            self.enable_consent.setEnabled(True)
            self.enable_popups.setEnabled(True)
        
        self.enable_text_highlight.setEnabled(not disable_features)
        self.scroll_depth_input.setEnabled(not disable_features)
        self.enable_mouse_movement.setEnabled(not disable_features)
        self.enable_idle_pauses.setEnabled(not disable_features)
        # L2: Max Pages is only editable when Extra Pages is on —
        # toggle_page_visit_settings owns that enablement, and the old
        # unconditional re-enable here made the spinner editable while
        # its value was ignored.
        self.max_pages_input.setEnabled(not disable_features and self.enable_extra_pages.isChecked())
        
        # Proxy settings remain enabled
        # Script editor remains enabled (needed for RPA mode)
    
    def toggle_random_time_inputs(self, enabled: bool):
        """Toggle between random time and fixed time inputs."""
        # When random is enabled, show min/max inputs and hide stay time
        # When random is disabled, hide min/max inputs and show stay time
        self.min_time_input.setEnabled(enabled)
        self.max_time_input.setEnabled(enabled)
        self.stay_time_input.setEnabled(not enabled)
    
    def validate_time_range(self):
        """Ensure minimum time is not greater than maximum time."""
        min_time = self.min_time_input.value()
        max_time = self.max_time_input.value()
        
        if min_time > max_time:
            # Auto-adjust max to match min if min becomes greater
            self.max_time_input.setValue(min_time)

    def get_selected_browser_count(self) -> int:
        """Return the currently selected number of browser windows to launch."""
        return self.number_of_browsers_slider.value()
    
    def toggle_high_cpc_section(self, checked):
        """Toggle visibility of HIGH CPC/CPM mode section.
        
        When HIGH CPC/CPM visit type is selected, Target URLs section should be hidden
        since we're providing the target domain in the HIGH CPC settings.
        """
        self.high_cpc_group.setVisible(checked)
        # Hide URL group for HIGH CPC visits since we use HIGH CPC settings instead
        if checked:
            self.url_group.setVisible(False)
            # AppGUI has no emit_log (that lives on AutomationWorker) — log
            # via LogManager and show it in the log display (P3-14).
            self.append_log(self.log_manager.log(
                'ℹ️ Target URLs mode disabled - using HIGH CPC/CPM Mode target domain'
            ))
        else:
            # Show URL group when not HIGH CPC visit (unless it's search visit)
            if not self.visit_search_radio.isChecked():
                self.url_group.setVisible(True)
        
    
    # NOTE: toggle_high_cpc_inputs was removed (P3-14/P3-20) — it had no
    # caller anywhere in the file and called self.emit_log, which does not
    # exist on AppGUI (emit_log lives on AutomationWorker).
    def create_proxy_tab(self) -> QWidget:
        """Create proxy settings tab."""
        # Create scroll area wrapper
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.NoFrame)
        # Round 12: content must wrap, never scroll sideways — a
        # horizontal scrollbar must never appear (it also caused the
        # Downloads intro text to clip at a scrolled offset).
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)
        
        # Section Title
        section_title = QLabel('🌐 Proxy Settings')
        section_title.setFont(QFont('Segoe UI', 20, QFont.Bold))
        section_title.setObjectName('sectionTitle')
        layout.addWidget(section_title)
        section_subtitle = QLabel('Proxies are auto-detected — paste any HTTP, HTTPS, SOCKS5 or SOCKS4 proxy.')
        section_subtitle.setObjectName('sectionSubtitle')
        section_subtitle.setWordWrap(True)
        layout.addWidget(section_subtitle)

        # Enable Proxy
        proxy_enable_group = QGroupBox('🔧 Proxy Configuration')
        proxy_enable_layout = QVBoxLayout()
        proxy_enable_layout.setSpacing(12)
        
        self.proxy_enabled_check = QCheckBox('✅ Enable Proxy')
        self.proxy_enabled_check.setChecked(False)
        self.proxy_enabled_check.stateChanged.connect(self.toggle_proxy_inputs)
        proxy_enable_layout.addWidget(self.proxy_enabled_check)

        # Proxy mode + loop count (Rotating/Sticky). The loop-count
        # input sits next to the mode selector so it can be set in
        # either mode; both are persisted in bot_settings.json.
        proxy_mode_row = QHBoxLayout()
        proxy_mode_row.addWidget(QLabel('Proxy mode:'))
        self.proxy_mode_combo = QComboBox()
        self.proxy_mode_combo.addItem('Rotating', 'rotating')
        self.proxy_mode_combo.addItem('Sticky', 'sticky')
        _saved_mode_idx = self.proxy_mode_combo.findData(self._load_proxy_mode_setting())
        self.proxy_mode_combo.setCurrentIndex(_saved_mode_idx if _saved_mode_idx >= 0 else 0)
        self.proxy_mode_combo.currentIndexChanged.connect(self._save_proxy_mode_setting)
        self.proxy_mode_combo.setEnabled(False)
        proxy_mode_row.addWidget(self.proxy_mode_combo)
        proxy_mode_row.addWidget(QLabel('Loop count:'))
        self.proxy_loop_count_spin = QSpinBox()
        self.proxy_loop_count_spin.setRange(1, 1000)
        self.proxy_loop_count_spin.setValue(self._load_proxy_loop_count_setting())
        self.proxy_loop_count_spin.setToolTip('How many loops (passes over the proxy list) to run in Rotating mode')
        self.proxy_loop_count_spin.valueChanged.connect(self._save_proxy_loop_count_setting)
        self.proxy_loop_count_spin.setEnabled(False)
        proxy_mode_row.addWidget(self.proxy_loop_count_spin)
        proxy_mode_row.addStretch()
        proxy_enable_layout.addLayout(proxy_mode_row)
        proxy_mode_hint = QLabel('Rotating: loop through the list in order, repeating it for the loop count (even 1 proxy is fetched again — it rotates the IP). Sticky: use each proxy once, line by line, no repeat.')
        proxy_mode_hint.setObjectName('hintLabel')
        proxy_mode_hint.setWordWrap(True)
        proxy_enable_layout.addWidget(proxy_mode_hint)

        proxy_enable_layout.addStretch()
        proxy_enable_group.setLayout(proxy_enable_layout)
        layout.addWidget(proxy_enable_group)
        
        # Proxy List
        proxy_list_group = QGroupBox('📋 Proxy List')
        proxy_list_layout = QVBoxLayout()
        proxy_list_layout.setSpacing(12)
        
        proxy_list_layout.addWidget(QLabel('Enter proxies (one per line):'))
        formats_label = QLabel('Formats: ip:port, user:pass@ip:port, ip:port:user:pass, protocol://ip:port — type is auto-detected (HTTP / HTTPS / SOCKS5 / SOCKS4). Passwords with @ or : must be URL-encoded (%40 / %3A).')
        formats_label.setObjectName('hintLabel')
        formats_label.setWordWrap(True)
        proxy_list_layout.addWidget(formats_label)

        # Proxy format selector (stability spec §3). Auto-detect is the
        # default and keeps the old behaviour exactly — every form
        # above is accepted. Picking a format only disambiguates
        # scheme-less lines (a scheme written on the line always
        # wins); it never forces the user to retype proxies in one
        # format. The choice is persisted in bot_settings.json
        # ('proxy_format' — a format name only, never credentials).
        proxy_format_row = QHBoxLayout()
        proxy_format_row.addWidget(QLabel('Proxy format:'))
        self.proxy_format_combo = QComboBox()
        self.proxy_format_combo.addItem('Auto-detect (recommended)', 'auto')
        self.proxy_format_combo.addItem('host:port', 'host:port')
        self.proxy_format_combo.addItem('host:port:user:pass', 'host:port:user:pass')
        self.proxy_format_combo.addItem('http://…', 'http')
        self.proxy_format_combo.addItem('https://…', 'https')
        self.proxy_format_combo.addItem('socks5://…', 'socks5')
        self.proxy_format_combo.addItem('socks4://…', 'socks4')
        _saved_format_idx = self.proxy_format_combo.findData(self._load_proxy_format_setting())
        self.proxy_format_combo.setCurrentIndex(_saved_format_idx if _saved_format_idx >= 0 else 0)
        self.proxy_format_combo.setToolTip('Auto-detect accepts every format. Pick a format only when a line is ambiguous — e.g. all your proxies are socks5 without a scheme prefix.')
        self.proxy_format_combo.currentIndexChanged.connect(self._on_proxy_format_changed)
        self.proxy_format_combo.setEnabled(False)
        proxy_format_row.addWidget(self.proxy_format_combo)
        proxy_format_row.addStretch()
        proxy_list_layout.addLayout(proxy_format_row)

        self.proxy_list_input = DragDropTextEdit()
        self.proxy_list_input.setPlaceholderText('127.0.0.1:8080\nuser:pass@192.168.1.1:3128\n10.0.0.1:1080:user:pass\nhttp://proxy.com:8080\nsocks5://10.0.0.2:1080')
        self.proxy_list_input.setMaximumHeight(120)
        self.proxy_list_input.setEnabled(False)
        self.proxy_list_input.setAcceptDrops(True)
        self.proxy_list_input.textChanged.connect(self.update_proxy_count)
        proxy_list_layout.addWidget(self.proxy_list_input)
        
        # Proxy count label
        self.proxy_count_label = QLabel('📊 Proxies loaded: 0')
        self.proxy_count_label.setStyleSheet('color: #15803d; font-weight: bold; font-size: 12px;')
        proxy_list_layout.addWidget(self.proxy_count_label)

        # Invalid-line details: the parser's per-line reason, shown
        # in the GUI (not just the log) so a bad line can be fixed
        # without hunting through the log file. Only the line number
        # and the reason are shown — never the raw line, which may
        # contain a password. Hidden when every line parses.
        self.proxy_invalid_label = QLabel('')
        self.proxy_invalid_label.setObjectName('hintLabel')
        self.proxy_invalid_label.setWordWrap(True)
        self.proxy_invalid_label.setStyleSheet('color: #b91c1c; font-size: 12px;')
        self.proxy_invalid_label.hide()
        proxy_list_layout.addWidget(self.proxy_invalid_label)

        # Orbita W3 — proxy health: the last known status of each
        # loaded proxy (Connected / Authentication Failed / Invalid
        # Proxy / Connection Timeout / Unreachable / Unknown).
        # Recorded by the pre-flight check at Start and by the
        # "Check proxy health" button below; 'not checked yet' until
        # either runs. Only masked labels are shown — never a
        # password. refresh_proxy_health_display() rebuilds this
        # label from ProxyManager.proxy_health (called after a
        # health check finishes).
        self.proxy_health_label = QLabel('🩺 Proxy health: not checked yet — checked automatically at Start (pre-flight).')
        self.proxy_health_label.setObjectName('hintLabel')
        self.proxy_health_label.setWordWrap(True)
        proxy_list_layout.addWidget(self.proxy_health_label)
        self.proxy_health_btn = QPushButton('🔍 Check proxy health')
        self.proxy_health_btn.setToolTip(
            'Re-check every loaded proxy now (non-destructive: dead '
            'proxies are reported, not removed from the list). '
            'Runs in the background; the result appears above.')
        self.proxy_health_btn.clicked.connect(self._on_check_proxy_health)
        self.proxy_health_btn.setEnabled(False)
        self._proxy_health_thread = None
        proxy_list_layout.addWidget(self.proxy_health_btn)

        # Remove duplicates: OFF by default and never automatic.
        # Duplicates are KEPT by design (rotating proxies need every
        # pasted line — the same endpoint with different session
        # credentials is a different proxy). Only an explicit tick
        # here removes repeats, keeping the first occurrence.
        self.proxy_remove_dupes_check = QCheckBox('Remove duplicate proxies (keep first occurrence)')
        self.proxy_remove_dupes_check.setChecked(self._load_proxy_remove_duplicates_setting())
        self.proxy_remove_dupes_check.setToolTip(
            'Duplicates are kept by default: rotating proxies need every pasted line. '
            'Tick this to delete repeated lines (first occurrence kept).'
        )
        self.proxy_remove_dupes_check.stateChanged.connect(self._on_remove_duplicates_toggled)
        self.proxy_remove_dupes_check.setEnabled(False)
        proxy_list_layout.addWidget(self.proxy_remove_dupes_check)
        
        # Import from file button
        import_btn = QPushButton('📁 Import from File')
        import_btn.clicked.connect(self.import_proxies_from_file)
        import_btn.setEnabled(False)
        self.proxy_import_btn = import_btn
        proxy_list_layout.addWidget(import_btn)
        
        proxy_list_layout.addStretch()
        proxy_list_group.setLayout(proxy_list_layout)
        layout.addWidget(proxy_list_group)
        
        # Info about timezone/location matching
        info_group = QGroupBox('ℹ️ Proxy Information')
        info_layout = QVBoxLayout()
        info_layout.setSpacing(5)
        
        info_label = QLabel('• Timezone and fingerprints will be set according to proxy location\n• Rotating loops through the proxy list (loop count); Sticky uses each proxy once, line by line\n• Failed proxies are automatically skipped')
        info_label.setObjectName('hintLabel')
        info_label.setWordWrap(True)
        info_layout.addWidget(info_label)
        
        info_layout.addStretch()
        info_group.setLayout(info_layout)
        layout.addWidget(info_group)
        
        layout.addStretch(1)
        
        scroll_area.setWidget(widget)
        return scroll_area
    
    def toggle_proxy_inputs(self, state):
        """Enable/disable proxy inputs based on checkbox state."""
        # PySide6 stateChanged emits int (0=unchecked, 2=checked), compare with enum or value
        enabled = state in (Qt.Checked, Qt.Checked.value)
        self.proxy_list_input.setEnabled(enabled)
        self.proxy_import_btn.setEnabled(enabled)
        self.proxy_health_btn.setEnabled(enabled)
        self.proxy_mode_combo.setEnabled(enabled)
        self.proxy_format_combo.setEnabled(enabled)
        self.proxy_loop_count_spin.setEnabled(enabled)
        self.proxy_remove_dupes_check.setEnabled(enabled)

    def _current_proxy_format(self) -> str:
        """The format selector's current value ('auto' if unset)."""
        combo = getattr(self, 'proxy_format_combo', None)
        if combo is None:
            return 'auto'
        value = combo.currentData()
        return value if value in ProxyManager.PROXY_FORMATS else 'auto'

    def _on_proxy_format_changed(self, _index: int = 0) -> None:
        """Persist the format choice, then re-count with the new format."""
        self._save_proxy_format_setting()
        self.update_proxy_count()

    def _load_proxy_format_setting(self) -> str:
        """Load the saved proxy format, defaulting to 'auto'.

        Same bot_settings.json pattern as the other persisted
        settings; a missing or invalid stored value falls back to
        'auto' so auto-detection is never lost by a bad stored value.
        Only a format name is stored — never proxy credentials.
        """
        stored = self._load_bot_setting('proxy_format', 'auto')
        return stored if stored in ProxyManager.PROXY_FORMATS else 'auto'

    def _save_proxy_format_setting(self, _index: int = 0) -> None:
        """Persist the proxy format combo selection to bot_settings.json."""
        self._save_bot_setting('proxy_format', self._current_proxy_format())
    
    def update_proxy_count(self):
        """Update the proxy counts from the current input (live, per edit).

        Total / Valid / Unique / Duplicates / Invalid, from the same
        parser Start uses (ProxyManager.analyze_proxy_text), so the
        counter always agrees with what a run would load. Invalid
        lines list their line number + the parser's reason in the
        label below the counter — never the raw line, which may
        contain a password. Duplicates are counted, never hidden:
        they stay in the pool unless the user ticks 'Remove
        duplicates'.
        """
        try:
            proxy_text = self.proxy_list_input.toPlainText()
            if not proxy_text.strip():
                self.proxy_count_label.setText('📊 Proxies loaded: 0')
                self.proxy_invalid_label.setText('')
                self.proxy_invalid_label.hide()
                return

            stats = self._proxy_count_manager.analyze_proxy_text(
                proxy_text, forced_format=self._current_proxy_format())
            total = stats['total']
            valid = stats['valid']
            unique = stats['unique']
            duplicates = stats['duplicates']
            invalid = stats['invalid']
            self.proxy_count_label.setText(
                f'📊 Proxies: {total} total · {valid} valid · {unique} unique · '
                f'{duplicates} duplicate(s) · {len(invalid)} invalid'
            )

            if invalid:
                # First 5 reasons, then a roll-up — a 500-line paste
                # must not grow the label without bound.
                shown = '; '.join(
                    f'Line {line_num}: {reason}'
                    for line_num, reason in invalid[:5]
                )
                if len(invalid) > 5:
                    shown += f'; …and {len(invalid) - 5} more invalid line(s)'
                self.proxy_invalid_label.setText(f'⚠ Invalid: {shown}')
                self.proxy_invalid_label.show()
            else:
                self.proxy_invalid_label.setText('')
                self.proxy_invalid_label.hide()

            if valid > 0 and not invalid:
                self.proxy_count_label.setStyleSheet('color: #15803d; font-weight: bold; font-size: 12px;')
            else:
                self.proxy_count_label.setStyleSheet('color: #dc2626; font-weight: bold; font-size: 12px;')
        except Exception:
            self.proxy_count_label.setText('📊 Proxies loaded: 0 (Error parsing)')
            self.proxy_count_label.setStyleSheet('color: #dc2626; font-weight: bold; font-size: 12px;')

    def _on_remove_duplicates_toggled(self, state):
        """'Remove duplicates' ticked: drop repeated lines, keep first.

        Only runs on the explicit user tick — duplicates are never
        removed while typing. Persists the choice; the Start path
        re-applies it as a backstop (a paste made after the tick).
        """
        checked = state in (Qt.Checked, Qt.Checked.value)
        self._save_bot_setting('proxy_remove_duplicates', bool(checked))
        if not checked:
            return
        try:
            text = self.proxy_list_input.toPlainText()
            deduped = self._proxy_count_manager.deduplicate_proxy_text(
                text, forced_format=self._current_proxy_format())
            if deduped != text:
                self.proxy_list_input.setPlainText(deduped)
                # setPlainText fires textChanged -> update_proxy_count.
                self.log_manager.log('Duplicate proxies removed (first occurrence kept)')
        except Exception:
            pass

    def _load_proxy_remove_duplicates_setting(self) -> bool:
        """Saved 'Remove duplicates' choice; default False (KEEP)."""
        stored = self._load_bot_setting('proxy_remove_duplicates', False)
        return bool(stored) if isinstance(stored, bool) else False

    def _load_proxy_mode_setting(self) -> str:
        """Load the saved proxy mode, defaulting to 'rotating'.

        Same bot_settings.json pattern as the other persisted
        settings; a missing or invalid stored value falls back to
        'rotating'.
        """
        stored = self._load_bot_setting('proxy_mode', 'rotating')
        return stored if stored in ('rotating', 'sticky') else 'rotating'

    def _save_proxy_mode_setting(self, _index: int = 0) -> None:
        """Persist the proxy mode combo selection to bot_settings.json."""
        mode = self.proxy_mode_combo.currentData()
        if mode not in ('rotating', 'sticky'):
            mode = 'rotating'
        self._save_bot_setting('proxy_mode', mode)

    def _load_proxy_loop_count_setting(self) -> int:
        """Load the saved proxy loop count, defaulting to 1.

        Same bot_settings.json pattern; a missing, non-numeric, or
        out-of-range stored value falls back to 1.
        """
        stored = self._load_bot_setting('proxy_loop_count', 1)
        try:
            count = int(stored)
        except (TypeError, ValueError):
            return 1
        return max(1, min(1000, count))

    def _save_proxy_loop_count_setting(self, _value: int = 0) -> None:
        """Persist the proxy loop count to bot_settings.json."""
        try:
            count = int(self.proxy_loop_count_spin.value())
        except (TypeError, ValueError):
            count = 1
        self._save_bot_setting('proxy_loop_count', max(1, min(1000, count)))

    def _load_max_same_proxy_retries_setting(self) -> int:
        """Load the saved max same-proxy retries, defaulting to 3.

        Same bot_settings.json pattern; a missing, non-numeric, or
        out-of-range stored value falls back to 3.
        """
        stored = self._load_bot_setting('max_same_proxy_retries', 3)
        try:
            count = int(stored)
        except (TypeError, ValueError):
            return 3
        return max(0, min(10, count))

    def _save_max_same_proxy_retries_setting(self, _value: int = 0) -> None:
        """Persist the max same-proxy retries to bot_settings.json."""
        try:
            count = int(self.max_same_proxy_retries_spin.value())
        except (TypeError, ValueError):
            count = 3
        self._save_bot_setting('max_same_proxy_retries', max(0, min(10, count)))

    def import_proxies_from_file(self):
        """Import proxies from a text file."""
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Proxy File",
            "",
            "Text Files (*.txt);;All Files (*)"
        )
        if file_path:
            try:
                # Refuse oversized files instead of reading an unbounded
                # file into the editor (P3-22).
                if os.path.getsize(file_path) > 5 * 1024 * 1024:
                    raise ValueError('Proxy file is larger than 5 MB.')
                with open(file_path, 'r', encoding='utf-8-sig') as f:
                    file_text = f.read()
                # Orbita W3: the merge lives in
                # ProxyManager.import_proxy_text (blank lines and '#'
                # comments skipped, duplicates KEPT — each line is a
                # separate pool entry, even an exact repeat) and its
                # stats are the counts Start will load, so the button
                # and the helper can never disagree.
                merged, stats = self._proxy_count_manager.import_proxy_text(
                    self.proxy_list_input.toPlainText(), file_text,
                    forced_format=self._current_proxy_format())
                self.proxy_list_input.setPlainText(merged)
                self.update_proxy_count()
                self.log_manager.log(
                    f'Imported proxies from {file_path} '
                    f"({stats['valid']} valid, {len(stats['invalid'])} invalid)")
            except Exception as e:
                QMessageBox.warning(self, 'Error', f'Failed to import proxies: {str(e)}\n\nCheck the file format (one proxy per line) and try again.')
    
    # ── Orbita W3: proxy health display + on-demand re-check ──
    def refresh_proxy_health_display(self, proxy_manager=None) -> None:
        """Rebuild the proxy-health label from recorded health.

        proxy_manager defaults to the live run's manager when a run
        is active, else the counter manager (which only knows
        'Unknown' until a check runs). Shows at most 5 masked
        proxy -> status lines, then a roll-up; a counts summary
        when there are many. Never shows a password.
        """
        try:
            manager = proxy_manager
            if manager is None:
                worker = getattr(self, 'automation_worker', None)
                if worker is not None and getattr(worker, 'running', False):
                    manager = worker.browser_manager.proxy_manager
                else:
                    manager = self._proxy_count_manager
            health = getattr(manager, 'proxy_health', {}) or {}
            if not health:
                self.proxy_health_label.setText(
                    '🩺 Proxy health: not checked yet — checked automatically at Start (pre-flight).')
                return
            counts: Dict[str, int] = {}
            lines = []
            for _identity, entry in health.items():
                status = entry.get('status', 'Unknown')
                counts[status] = counts.get(status, 0) + 1
            # Masked labels need the config, which the health store
            # does not keep — show the counts summary, plus per-entry
            # lines only when the pool itself is available to label.
            pool = getattr(manager, 'proxy_list', []) or []
            for proxy_config in pool[:5]:
                entry = manager.get_proxy_health(proxy_config)
                masked = manager.mask_proxy_for_logging(proxy_config)
                lines.append(f"{masked}: {entry.get('status', 'Unknown')}")
            summary = ' · '.join(f'{status}: {n}' for status, n in sorted(counts.items()))
            text = f'🩺 Proxy health — {summary}'
            if lines:
                text += '\n' + '\n'.join(lines)
                if len(pool) > 5:
                    text += f'\n…and {len(pool) - 5} more'
            self.proxy_health_label.setText(text)
        except Exception:
            pass

    def _on_check_proxy_health(self) -> None:
        """'Check proxy health' clicked: re-check the pool in a thread.

        Refused while a run is active (the run's pre-flight already
        checks, and a second Playwright driver must not be started
        under it) or while a check is already running. Otherwise
        starts ProxyHealthCheckThread on the current proxy text.
        """
        if getattr(self, 'automation_worker', None) is not None and getattr(
                self.automation_worker, 'running', False):
            QMessageBox.information(
                self, 'Proxy health',
                'A run is active — proxy health is checked by the '
                'pre-flight at Start and shown in the log. Use this '
                'button when no run is active.')
            return
        if self._proxy_health_thread is not None and self._proxy_health_thread.isRunning():
            return
        proxy_text = self.proxy_list_input.toPlainText()
        if not proxy_text.strip():
            QMessageBox.information(
                self, 'Proxy health',
                'No proxies to check — add proxies to the Proxy List first.')
            return
        self.proxy_health_btn.setEnabled(False)
        self.proxy_health_label.setText('🩺 Proxy health: checking…')
        self._proxy_health_thread = ProxyHealthCheckThread(
            proxy_text, self._current_proxy_format(), self.log_manager, self)
        self._proxy_health_thread.health_ready.connect(self._on_proxy_health_ready)
        self._proxy_health_thread.check_failed.connect(self._on_proxy_health_failed)
        self._proxy_health_thread.finished.connect(
            lambda: self.proxy_health_btn.setEnabled(True))
        self._proxy_health_thread.start()

    def _on_proxy_health_ready(self, results) -> None:
        """Health re-check finished: show the per-proxy statuses."""
        try:
            results = list(results or [])
            if not results:
                self.proxy_health_label.setText(
                    '🩺 Proxy health: no proxies checked.')
                return
            counts: Dict[str, int] = {}
            for _masked, status in results:
                counts[status] = counts.get(status, 0) + 1
            summary = ' · '.join(f'{status}: {n}' for status, n in sorted(counts.items()))
            lines = [f'{masked}: {status}' for masked, status in results[:5]]
            text = f'🩺 Proxy health — {summary}\n' + '\n'.join(lines)
            if len(results) > 5:
                text += f'\n…and {len(results) - 5} more'
            self.proxy_health_label.setText(text)
            self.log_manager.log(f'Proxy health check finished: {summary}')
        except Exception:
            pass

    def _on_proxy_health_failed(self, message: str) -> None:
        """Health re-check failed: show the reason, keep old display."""
        self.proxy_health_label.setText(f'🩺 Proxy health: check failed — {message}')
        self.log_manager.log(f'Proxy health check failed: {message}', 'ERROR')

    def create_profile_proxy_picker(self, profile: Optional[Dict[str, Any]] = None) -> ProfileProxyPickerWidget:
        """Build a per-profile proxy picker (Orbita W3, for W2).

        W2's profile editor calls this for the profile being edited:
        the picker is seeded with the current pool (parsed from the
        Proxy List under the format selector) and the profile's
        current assignment. The editor listens to
        picker.assignment_changed and writes the emitted dict (or
        None) back to profile["proxy"]. Call
        picker.set_pool_proxies(...) again when the pool text
        changes. The picker itself never writes the profile.
        """
        picker = ProfileProxyPickerWidget(self)
        try:
            pool = self._proxy_count_manager.parse_proxy_list(
                self.proxy_list_input.toPlainText(),
                forced_format=self._current_proxy_format())
        except Exception:
            pool = []
        picker.set_pool_proxies(pool)
        picker.set_profile(profile)
        return picker

    def create_downloads_tab(self) -> QWidget:
        """Create the Downloads section — the single home for downloads.

        The "System Requirements, Downloads" group used to sit at the top
        of Proxy Settings; it lives here now as its own sidebar page.
        Proxy Settings contains no download rows anymore.
        """
        # Create scroll area wrapper
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.NoFrame)
        # Round 12: content must wrap, never scroll sideways — a
        # horizontal scrollbar must never appear (it also caused the
        # Downloads intro text to clip at a scrolled offset).
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)

        # Section Title
        section_title = QLabel('⬇️ Downloads')
        section_title.setFont(QFont('Segoe UI', 20, QFont.Bold))
        section_title.setObjectName('sectionTitle')
        layout.addWidget(section_title)
        section_subtitle = QLabel('Install once — the bot remembers what is installed.')
        section_subtitle.setObjectName('sectionSubtitle')
        section_subtitle.setWordWrap(True)
        layout.addWidget(section_subtitle)

        info = QLabel(
            'Download and install everything the bot needs — browsers, '
            'libraries and the Visual C++ runtime. Each missing item has '
            'its own Download button; the progress bar under the row shows '
            'the real download progress, and a finished download installs '
            'itself — the row then shows a green tick \u2713 + "Installed".'
        )
        info.setWordWrap(True)
        # Round 12: a word-wrapped label reports its UNWRAPPED text
        # width in sizeHint(), which forced the tab wider than the
        # viewport and showed a horizontal scrollbar (whose scroll
        # offset clipped this very paragraph). Ignored horizontally
        # so the sizeHint never exceeds the viewport.
        info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        info.setObjectName('hintLabel')
        layout.addWidget(info)

        self.downloads_panel = SystemRequirementsPanel(self)
        self.downloads_panel.all_installed_changed.connect(
            self._on_browser_components_changed
        )
        layout.addWidget(self.downloads_panel)

        layout.addStretch(1)

        scroll_area.setWidget(widget)
        return scroll_area

    def create_script_tab(self) -> QWidget:
        """Create RPA script tab with visual builder and JSON editor."""
        # Create scroll area wrapper
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.NoFrame)
        # Round 12: content must wrap, never scroll sideways — a
        # horizontal scrollbar must never appear (it also caused the
        # Downloads intro text to clip at a scrolled offset).
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        
        widget = QWidget()
        main_layout = QVBoxLayout(widget)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.setSpacing(16)
        
        # Section Title
        section_title = QLabel('🧩 RPA Script Creator')
        section_title.setFont(QFont('Segoe UI', 20, QFont.Bold))
        section_title.setObjectName('sectionTitle')
        main_layout.addWidget(section_title)
        section_subtitle = QLabel('Build a flow by dragging actions, or edit the JSON directly.')
        section_subtitle.setObjectName('sectionSubtitle')
        section_subtitle.setWordWrap(True)
        main_layout.addWidget(section_subtitle)
        
        # Tab widget for Visual Builder and JSON Editor
        script_tabs = QTabWidget()
        
        # Visual Builder Tab
        visual_widget = QWidget()
        visual_layout = QHBoxLayout(visual_widget)
        
        # Left: Action Toolbox
        toolbox_panel = QWidget()
        toolbox_layout = QVBoxLayout(toolbox_panel)
        
        toolbox_label = QLabel('Action Toolbox')
        toolbox_label.setObjectName('panelLabel')
        toolbox_layout.addWidget(toolbox_label)
        
        self.action_toolbox = QListWidget()
        self.action_toolbox.setDragEnabled(True)
        self.action_toolbox.setMinimumWidth(140)
        self.action_toolbox.setMaximumWidth(220)
        self.action_toolbox.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        # (List styling now comes from the global QListWidget rules.)
        
        # Add action items with emojis - UPDATED NAMES
        actions = [
            '➕ New Tab',
            '🌐 Access Website',
            '⏱ Time',
            '📜 Scroll',
            '🖱 Click Element',
            '⌨ Input Text',
            '❌ Close Page',
            '🔄 Refresh Webpage',
            '🔀 Close Tab',
            '🔍 Statement If',
            '🔁 For Loop Elements',
            '🔢 For Loop Times',
            '♾️ While Loop',
            '⛔ Exit Loop',
            '🚪 Quit Browser'
        ]
        for action in actions:
            item = QListWidgetItem(action)
            self.action_toolbox.addItem(item)
        
        toolbox_layout.addWidget(self.action_toolbox, 1)
        visual_layout.addWidget(toolbox_panel, 1)
        
        # Center: Workflow List
        workflow_panel = QWidget()
        workflow_layout = QVBoxLayout(workflow_panel)
        
        workflow_label = QLabel('Workflow Steps')
        workflow_label.setObjectName('panelLabel')
        workflow_layout.addWidget(workflow_label)
        
        self.workflow_list = WorkflowListWidget(self)
        self.workflow_list.itemClicked.connect(self.on_workflow_item_clicked)
        self.workflow_list.model().rowsMoved.connect(self.sync_visual_to_json)
        # (List styling now comes from the global QListWidget rules.)
        
        workflow_layout.addWidget(
            self._wrap_list_with_empty_state(
                self.workflow_list, 'No steps yet — drag an action from the toolbox.'
            ), 1
        )
        
        # Workflow buttons
        workflow_btn_layout = QHBoxLayout()
        
        add_step_btn = QPushButton('➕ Add Step')
        add_step_btn.clicked.connect(self.add_workflow_step)
        workflow_btn_layout.addWidget(add_step_btn)
        
        remove_step_btn = QPushButton('🗑 Remove Step')
        remove_step_btn.clicked.connect(self.remove_workflow_step)
        workflow_btn_layout.addWidget(remove_step_btn)
        
        clear_workflow_btn = QPushButton('🧹 Clear All')
        clear_workflow_btn.clicked.connect(self.clear_workflow)
        workflow_btn_layout.addWidget(clear_workflow_btn)
        
        workflow_layout.addLayout(workflow_btn_layout)
        visual_layout.addWidget(workflow_panel, 3)
        
        # Right: Step Configuration
        config_panel = QWidget()
        config_layout = QVBoxLayout(config_panel)
        
        config_label = QLabel('Step Configuration')
        config_label.setObjectName('panelLabel')
        config_layout.addWidget(config_label)
        
        self.step_config_widget = QWidget()
        self.step_config_layout = QFormLayout(self.step_config_widget)
        self.step_config_layout.setFieldGrowthPolicy(QFormLayout.FieldsStayAtSizeHint)
        
        config_scroll = QScrollArea()
        config_scroll.setWidget(self.step_config_widget)
        config_scroll.setWidgetResizable(True)
        config_scroll.setMinimumWidth(220)
        config_scroll.setMaximumWidth(340)
        
        config_layout.addWidget(config_scroll, 1)
        visual_layout.addWidget(config_panel, 2)
        
        script_tabs.addTab(visual_widget, 'Visual Builder')
        
        # JSON Editor Tab
        json_widget = QWidget()
        json_layout = QVBoxLayout(json_widget)
        
        json_editor_label = QLabel('RPA Script Editor (JSON):')
        json_editor_label.setObjectName('panelLabel')
        json_layout.addWidget(json_editor_label)
        
        self.script_editor = QTextEdit()
        self.script_editor.setPlaceholderText('''Example script:
{
  "name": "Sample Script",
  "steps": [
    {"type": "newPage"},
    {"type": "navigate", "url": "https://example.com"},
    {"type": "wait", "duration": 2000},
    {"type": "scroll", "depth": 50},
    {"type": "click", "selector": ".some-button"},
    {"type": "closePage"}
  ]
}''')
        self.script_editor.setStyleSheet("""
            QTextEdit {
                background-color: #ffffff;
                border: 1px solid #cbd5e1;
                border-radius: 8px;
                padding: 10px;
                font-family: "Consolas", "Cascadia Mono", "Courier New", monospace;
                font-size: 12px;
            }
        """)
        self.script_editor.textChanged.connect(self._on_script_text_changed)
        json_layout.addWidget(self.script_editor, 1)
        # M5: inline JSON-sync error line (set by _set_script_sync_error).
        self.script_sync_status = QLabel('')
        self.script_sync_status.setWordWrap(True)
        json_layout.addWidget(self.script_sync_status)
        
        script_tabs.addTab(json_widget, 'JSON Editor')
        
        main_layout.addWidget(script_tabs, 1)
        
        # Script buttons
        btn_layout = QHBoxLayout()
        
        save_btn = QPushButton('💾 Save Script')
        save_btn.clicked.connect(self.save_script)
        btn_layout.addWidget(save_btn)
        
        load_btn = QPushButton('📂 Load Script')
        load_btn.clicked.connect(self.load_script)
        btn_layout.addWidget(load_btn)
        
        sync_btn = QPushButton('🔄 Sync Visual ↔ JSON')
        sync_btn.clicked.connect(self.force_sync)
        btn_layout.addWidget(sync_btn)
        
        main_layout.addLayout(btn_layout)
        
        # RPA Mode Configuration (MOVED FROM BEHAVIOR TAB)
        rpa_mode_group = QGroupBox('🧩 RPA Mode Configuration')
        rpa_mode_layout = QVBoxLayout()
        rpa_mode_layout.setSpacing(12)
        
        self.enable_rpa_mode = QCheckBox('✅ Enable RPA Mode Only')
        self.enable_rpa_mode.setChecked(False)
        self.enable_rpa_mode.stateChanged.connect(self.toggle_rpa_mode)
        rpa_mode_layout.addWidget(self.enable_rpa_mode)
        
        rpa_info = QLabel('ℹ️ When enabled, only RPA script and proxy settings are active. All other features are disabled.\n\n'
                         '✓ Consent & Popup Handler will be automatically enabled\n'
                         '✓ Platform selection will be automatically enabled\n'
                         '✗ HIGH CPC/CPM Visit mode will be automatically disabled')
        rpa_info.setObjectName('hintLabel')
        rpa_info.setWordWrap(True)
        rpa_mode_layout.addWidget(rpa_info)
        
        rpa_mode_layout.addStretch()
        rpa_mode_group.setLayout(rpa_mode_layout)
        main_layout.addWidget(rpa_mode_group)
        
        # Initialize workflow data storage
        self.workflow_steps = []
        self.syncing = False  # Prevent recursive syncing
        self._json_sync_failed = False  # M5: last JSON → visual sync failed

        scroll_area.setWidget(widget)
        return scroll_area
    
    def create_control_tab(self) -> QWidget:
        """Create control tab for automation controls."""
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.NoFrame)
        # Round 12: content must wrap, never scroll sideways — a
        # horizontal scrollbar must never appear (it also caused the
        # Downloads intro text to clip at a scrolled offset).
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setSpacing(16)
        layout.setContentsMargins(20, 20, 20, 20)
        
        # Section Title
        section_title = QLabel('🎮 Automation Control')
        section_title.setFont(QFont('Segoe UI', 20, QFont.Bold))
        section_title.setObjectName('sectionTitle')
        layout.addWidget(section_title)
        section_subtitle = QLabel('Start, stop and monitor the current run.')
        section_subtitle.setObjectName('sectionSubtitle')
        section_subtitle.setWordWrap(True)
        layout.addWidget(section_subtitle)
        
        # Missing-components banner (D10): an inline explanation when
        # Start is disabled because browsers are missing — a tooltip
        # alone is too easy to miss. Visibility is driven by
        # handle_browser_setup / _on_browser_components_changed.
        # Flat notification: teal-on-slate with a ⚠️ alert icon and
        # NO border and NO rounded corners — a clean flat strip, not
        # a boxed card. Same wording, same show/hide conditions;
        # only the presentation.
        self.missing_components_banner = QFrame()
        self.missing_components_banner.setStyleSheet(
            'QFrame { background-color: #f0fdfa; border: none; }'
        )
        banner_layout = QHBoxLayout(self.missing_components_banner)
        banner_layout.setContentsMargins(12, 10, 12, 10)
        banner_layout.setSpacing(10)
        banner_icon = QLabel('⚠️')
        banner_icon.setStyleSheet('font-size: 18px;')
        banner_layout.addWidget(banner_icon)
        banner_label = QLabel('Some browsers are missing — download them to enable Start.')
        banner_label.setStyleSheet('color: #134e4a; font-size: 12px; font-weight: 600;')
        banner_label.setWordWrap(True)
        banner_layout.addWidget(banner_label, 1)
        banner_btn = QPushButton('Go to Downloads')
        banner_btn.setProperty('primary', True)
        banner_btn.clicked.connect(self._go_to_downloads)
        banner_layout.addWidget(banner_btn)
        self.missing_components_banner.setVisible(False)
        layout.addWidget(self.missing_components_banner)
        
        # Control Panel Group
        control_group = QGroupBox('Control Panel')
        control_layout = QVBoxLayout()
        control_layout.setSpacing(12)
        
        # Control buttons
        control_btn_layout = QHBoxLayout()
        
        self.start_btn = QPushButton('▶️ Start')
        self.start_btn.clicked.connect(self.start_automation)
        # R19 F: Start gets its own 'go' green — the shared 'primary'
        # token stays teal for the other five primary buttons.
        self.start_btn.setProperty('go', True)
        self.start_btn.setFont(QFont('Segoe UI', 12, QFont.Bold))
        self.start_btn.setMinimumHeight(50)
        control_btn_layout.addWidget(self.start_btn)

        self.stop_btn = QPushButton('⛔ Stop')
        self.stop_btn.clicked.connect(self.stop_automation)
        self.stop_btn.setEnabled(False)
        self.stop_btn.setProperty('danger', True)
        self.stop_btn.setFont(QFont('Segoe UI', 12, QFont.Bold))
        self.stop_btn.setMinimumHeight(50)
        control_btn_layout.addWidget(self.stop_btn)

        # Quick fix: Retry used to live in the status bar
        # (addPermanentWidget), where the long status messages squeezed
        # it off the bottom-right window edge. It belongs with the
        # other controls, in the Start/Stop row — hidden until the
        # browser setup fails, exactly as before (P3-13).
        self.retry_browser_setup_btn = QPushButton('🔄 Retry browser setup')
        self.retry_browser_setup_btn.setVisible(False)
        self.retry_browser_setup_btn.setProperty('primary', True)
        self.retry_browser_setup_btn.setFont(QFont('Segoe UI', 12, QFont.Bold))
        self.retry_browser_setup_btn.setMinimumHeight(50)
        self.retry_browser_setup_btn.clicked.connect(self.retry_browser_setup)
        control_btn_layout.addWidget(self.retry_browser_setup_btn)

        control_layout.addLayout(control_btn_layout)
        
        # Status
        status_layout = QVBoxLayout()
        status_title = QLabel('Current Status:')
        status_title.setObjectName('panelLabel')
        status_layout.addWidget(status_title)
        self.status_label = QLabel('● Ready')
        self.status_label.setObjectName('statusPill')
        self.status_label.setProperty('status', 'ready')
        self.status_label.setMinimumHeight(50)
        status_layout.addWidget(self.status_label)
        # Sweep B14: minimal live run counter (browsers running,
        # profiles completed / errors so far in this run).
        self.run_stats_label = QLabel('No run active.')
        self.run_stats_label.setObjectName('hintLabel')
        self.run_stats_label.setWordWrap(True)
        status_layout.addWidget(self.run_stats_label)
        status_layout.addStretch()
        control_layout.addLayout(status_layout)
        
        control_layout.addStretch()
        control_group.setLayout(control_layout)
        layout.addWidget(control_group)
        
        # Import Settings Group
        import_group = QGroupBox('📥 Import Settings')
        import_layout = QVBoxLayout()
        import_layout.setSpacing(12)
        
        # Import Useragents
        useragent_layout = QHBoxLayout()
        useragent_layout.addWidget(QLabel('User Agents:'))
        self.useragent_file_label = QLabel('No file selected')
        self.useragent_file_label.setObjectName('hintLabel')
        useragent_layout.addWidget(self.useragent_file_label)
        useragent_layout.addStretch()
        import_useragent_btn = QPushButton('📁 Import User Agents')
        import_useragent_btn.clicked.connect(self.import_useragents)
        useragent_layout.addWidget(import_useragent_btn)
        import_layout.addLayout(useragent_layout)
        
        # Clear Useragents button
        clear_useragent_btn = QPushButton('🗑️ Clear User Agents')
        clear_useragent_btn.clicked.connect(self.clear_useragents)
        clear_useragent_btn.setProperty('danger-outline', True)
        import_layout.addWidget(clear_useragent_btn)
        
        # Import Cookies
        cookies_layout = QHBoxLayout()
        cookies_layout.addWidget(QLabel('Cookies:'))
        self.cookies_file_label = QLabel('No file selected')
        self.cookies_file_label.setObjectName('hintLabel')
        cookies_layout.addWidget(self.cookies_file_label)
        cookies_layout.addStretch()
        import_cookies_btn = QPushButton('📁 Import Cookies')
        import_cookies_btn.clicked.connect(self.import_cookies)
        cookies_layout.addWidget(import_cookies_btn)
        import_layout.addLayout(cookies_layout)
        
        # Clear Cookies button
        clear_cookies_btn = QPushButton('🗑️ Clear Cookies')
        clear_cookies_btn.clicked.connect(self.clear_cookies)
        clear_cookies_btn.setProperty('danger-outline', True)
        clear_cookies_btn.setMinimumHeight(36)

        download_cookies_btn = QPushButton('💾 Download Cookies')
        download_cookies_btn.clicked.connect(self.download_cookies)
        download_cookies_btn.setMinimumHeight(36)
        download_cookies_btn.setProperty('primary', True)

        cookie_actions_layout = QHBoxLayout()
        cookie_actions_layout.setSpacing(12)
        cookie_actions_layout.addWidget(clear_cookies_btn)
        cookie_actions_layout.addWidget(download_cookies_btn)
        import_layout.addLayout(cookie_actions_layout)
        
        # Info label
        info_label = QLabel('ℹ️ Imported user agents and cookies will be used across all instances and proxies')
        info_label.setObjectName('hintLabel')
        info_label.setWordWrap(True)
        import_layout.addWidget(info_label)
        
        import_layout.addStretch()
        import_group.setLayout(import_layout)
        layout.addWidget(import_group)
        
        # Instructions Group
        instructions_group = QGroupBox('ℹ️ Instructions')
        instructions_layout = QVBoxLayout()
        
        instructions_text = QLabel(
            '1. Configure your settings in the "Website Traffic" tab\n'
            '2. Set traffic behavior patterns in "Traffic Behaviour" tab\n'
            '3. (Optional) Configure proxy settings in "Proxy Settings" tab\n'
            '4. (Optional) Create custom RPA scripts in "RPA Script Creator" tab\n'
            '5. Click "Start" to begin\n'
            '6. Monitor progress in the "Logs" tab\n'
            '7. Click "Stop" to halt the automation at any time'
        )
        instructions_text.setWordWrap(True)
        instructions_text.setStyleSheet('padding: 10px; line-height: 1.6;')
        instructions_layout.addWidget(instructions_text)
        
        instructions_layout.addStretch()
        instructions_group.setLayout(instructions_layout)
        layout.addWidget(instructions_group)
        
        layout.addStretch(1)
        
        scroll_area.setWidget(widget)
        return scroll_area
    
    def create_logs_tab(self) -> QWidget:
        """Create logs tab for viewing automation logs."""
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.NoFrame)
        # Round 12: content must wrap, never scroll sideways — a
        # horizontal scrollbar must never appear (it also caused the
        # Downloads intro text to clip at a scrolled offset).
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setSpacing(16)
        layout.setContentsMargins(20, 20, 20, 20)
        
        # Section Title
        section_title = QLabel('📋 Live Logs')
        section_title.setFont(QFont('Segoe UI', 20, QFont.Bold))
        section_title.setObjectName('sectionTitle')
        layout.addWidget(section_title)
        section_subtitle = QLabel('Live activity from every browser, as it happens.')
        section_subtitle.setObjectName('sectionSubtitle')
        section_subtitle.setWordWrap(True)
        layout.addWidget(section_subtitle)
        
        # Logs display
        logs_group = QGroupBox('Activity Logs')
        logs_layout = QVBoxLayout()
        logs_layout.setSpacing(12)
        
        self.log_display = QTextEdit()
        self.log_display.setReadOnly(True)
        # Bound log memory on long runs (P3-17). QTextEdit has no
        # setMaximumBlockCount (that is QPlainTextEdit-only) — the limit
        # lives on its QTextDocument instead.
        self.log_display.document().setMaximumBlockCount(5000)
        self.log_display.setAcceptRichText(True)
        self.log_display.setUndoRedoEnabled(False)
        self.log_display.setLineWrapMode(QTextEdit.NoWrap)
        self.log_display.setStyleSheet(
            'QTextEdit {'
            ' background-color: #ffffff;'
            ' color: #1f2937;'
            ' border: 1px solid #cbd5e1;'
            ' border-radius: 8px;'
            ' padding: 10px;'
            ' selection-background-color: #0f766e;'
            ' selection-color: #ffffff;'
            ' font-family: "Consolas", "Cascadia Mono", "Courier New", monospace;'
            ' font-size: 12px;'
            '}'
        )
        self.log_display.setMinimumHeight(260)
        # Level filter (D7, P2): All / Info / Warning / Error — filters
        # the displayed lines by their level prefix; append_log stores
        # every entry so a toggle re-renders from the stored list.
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel('Show:'))
        self.log_filter_group = QButtonGroup(self)
        self.log_filter_group.setExclusive(True)
        for _label, _level in (('All', 'ALL'), ('Info', 'INFO'), ('Warning', 'WARNING'), ('Error', 'ERROR')):
            _btn = QPushButton(_label)
            _btn.setCheckable(True)
            _btn.setChecked(_level == 'ALL')
            _btn.clicked.connect(lambda _checked=False, _lv=_level: self._set_log_filter(_lv))
            self.log_filter_group.addButton(_btn)
            filter_row.addWidget(_btn)
        filter_row.addStretch()
        logs_layout.addLayout(filter_row)

        logs_layout.addWidget(self.log_display)
        
        # Export / Clear logs buttons (sweep B13: there was no way
        # to get the log out of the app for a bug report).
        log_actions = QHBoxLayout()
        log_actions.addStretch()
        export_btn = QPushButton('💾 Export Logs')
        export_btn.clicked.connect(self.export_logs)
        export_btn.setProperty('primary', True)
        log_actions.addWidget(export_btn)
        clear_btn = QPushButton('🧹 Clear Logs')
        clear_btn.clicked.connect(self.clear_logs)
        clear_btn.setProperty('danger-outline', True)
        log_actions.addWidget(clear_btn)
        logs_layout.addLayout(log_actions)
        
        logs_layout.addStretch()
        logs_group.setLayout(logs_layout)
        layout.addWidget(logs_group)
        
        
        layout.addStretch(1)
        
        scroll_area.setWidget(widget)
        return scroll_area
    
    def _show_missing_browsers_dialog(self, missing: list) -> None:
        """Show missing browser components with a Download button each.

        The bot does not start until the user downloads what's missing and
        presses Start again.
        """
        dialog = QDialog(self)
        dialog.setWindowTitle('Required Components Missing')
        dialog.setMinimumWidth(480)
        layout = QVBoxLayout(dialog)
        layout.setSpacing(12)

        info = QLabel(
            'The following browser components are required before automation '
            'can start:\n' + ', '.join(name.title() for name in missing) +
            '\n\nDownload each one below, then press Start again.'
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        panel = BrowserComponentsPanel(dialog, include_orbita='orbita' in missing)
        # Quick fix: keep a reference so closeEvent can stop this
        # panel's download workers too (see _shutdown_download_workers).
        self._missing_browsers_panel = panel
        layout.addWidget(panel)

        open_btn = QPushButton('Open Downloads')
        open_btn.clicked.connect(dialog.accept)
        open_btn.clicked.connect(self._go_to_downloads)
        open_btn.setProperty('primary', True)
        close_btn = QPushButton('Close')
        close_btn.clicked.connect(dialog.accept)
        button_row = QHBoxLayout()
        button_row.addStretch()
        button_row.addWidget(open_btn)
        button_row.addWidget(close_btn)
        layout.addLayout(button_row)
        dialog.exec()
        self._missing_browsers_panel = None

    @Slot(bool)
    def _on_browser_components_changed(self, all_installed: bool) -> None:
        """Enable Start once every required browser is installed.

        Fired by the Downloads panel after each download, so a fresh
        install re-enables Start without restarting the app.
        """
        start_btn = getattr(self, 'start_btn', None)
        if start_btn is None:
            return
        if all_installed:
            self._set_missing_components_banner(False)
            start_btn.setEnabled(True)
            start_btn.setToolTip('')
            retry_btn = getattr(self, 'retry_browser_setup_btn', None)
            if retry_btn is not None:
                retry_btn.setVisible(False)
            self.statusBar().showMessage('Browser components ready.', 5000)
            # Quick fix: restore the Ready pill once the gate is met
            # (it may have been set to "Setup needed" above) — but
            # never clobber a live run's pill.
            if not self._is_run_active():
                self._set_status_pill('ready', '● Ready')
        else:
            self._set_missing_components_banner(True)
            # Quick fix: keep the pill truthful while browsers are
            # missing, so it never reads "● Ready" with Start disabled.
            if not self._is_run_active():
                self._set_status_pill(
                    'error', '● Setup needed — download browsers')

    def start_automation(self):
        """Start the automation process."""
        try:
            # R18: block a fast double-click from the first statement.
            # The P3-7 guard below only sees a worker AFTER it is created,
            # so a second click landing in the config-build window used to
            # spawn a second run (2 windows for N=1). The button stays
            # disabled until automation_finished() (success path) or until
            # an early return below re-enables it.
            self.start_btn.setEnabled(False)
            # Browsers are required before any run: never start silently or
            # crash when one is missing — show the download panel instead.
            missing_browsers = [
                name for name, ok in browser_installation_status().items() if not ok
            ]
            # Orbita is required only when the user selected it as an
            # engine. A selected-but-not-downloaded Orbita blocks Start
            # the same way — and is NEVER silently replaced by Chromium.
            if (
                getattr(self, 'engine_orbita_check', None) is not None
                and self.engine_orbita_check.isChecked()
                and orbita_installation_status() != 'installed'
            ):
                missing_browsers.append('orbita')
            if missing_browsers:
                self.log_manager.log(
                    'Cannot start: missing browser components: '
                    + ', '.join(missing_browsers) + '.',
                    'WARNING',
                )
                self._show_missing_browsers_dialog(missing_browsers)
                self.start_btn.setEnabled(True)
                return
            # Never start a second run while one is active (P3-7): a second
            # invocation used to overwrite automation_thread/worker and
            # orphan the first run's thread and browsers.
            if self.automation_worker is not None and getattr(self.automation_worker, 'running', False):
                self.log_manager.log('Automation is already running — ignoring duplicate start request.', 'WARNING')
                return
            if self.automation_thread is not None and self.automation_thread.isRunning():
                self.log_manager.log('Automation thread is still running — ignoring duplicate start request.', 'WARNING')
                return
            # Security checks
            if SECURITY_AVAILABLE and self.security_manager:
                # Rate limiting check
                if self.rate_limiter and not self.rate_limiter.is_allowed():
                    wait_time = int(self.rate_limiter.get_wait_time())
                    QMessageBox.warning(
                        self,
                        'Warning',
                        f"Too many automation starts. Please wait {wait_time} seconds before trying again.\n\n"
                        "This limit helps protect against abuse and ensures system stability."
                    )
                    self.start_btn.setEnabled(True)
                    return
            
            # Check if RPA mode is enabled
            rpa_mode_enabled = self.enable_rpa_mode.isChecked()
            
            # Auto-enable RPA mode if workflow steps exist but RPA mode is not enabled
            if not rpa_mode_enabled and self.workflow_steps:
                reply = QMessageBox.question(
                    self, 'Enable RPA Mode?',
                    'You have workflow steps in the RPA Script Creator but RPA Mode is not enabled.\n\n'
                    'Would you like to enable RPA Mode to execute your workflow steps?',
                    QMessageBox.Yes | QMessageBox.No
                )
                
                if reply == QMessageBox.Yes:
                    self.enable_rpa_mode.setChecked(True)
                    rpa_mode_enabled = True
                else:
                    # User chose not to enable RPA mode, continue with normal mode
                    pass

            # One shared base config for both modes (P3-8): RPA runs used to
            # omit keys normal mode sets (selected_browser_engines,
            # random_ad_clicking_enabled, ad_selectors, content_ratio,
            # visit_type, ...), which the worker indexes directly. Each
            # branch below only adds/overrides its mode-specific keys.
            base_config = {
                'number_of_browsers': self.get_selected_browser_count(),
                # D1 (spec §7): max same-proxy retries per slot (GUI spinbox).
                'max_same_proxy_retries': self.max_same_proxy_retries_spin.value(),
                'zoom_out_percent': self.zoom_level_combo.currentData(),
                'auto_grid_layout': self.grid_view_check.isChecked(),
                'enable_smart_tiling': self.grid_view_check.isChecked(),
                'compact_window_width': COMPACT_WINDOW_WIDTH_DEFAULT,
                'compact_window_height': COMPACT_WINDOW_HEIGHT_DEFAULT,
                'window_spacing': WINDOW_SPACING_DEFAULT,
                'grid_margin': GRID_MARGIN_DEFAULT,
                'auto_zoom': AUTO_ZOOM_DEFAULT,
                'proxy_enabled': self.proxy_enabled_check.isChecked(),
                'proxy_list': self.proxy_list_input.toPlainText(),
                'headless': False,  # Always visible
                'platforms': self._selected_devices(),
                'imported_useragents': self.imported_useragents,
                'imported_cookies': self.imported_cookies,
                'content_ratio': self.content_ratio_input.value(),
                'visit_type': 'direct',
                'url_list': [],
                'random_time_enabled': self.random_time_enabled.isChecked(),
                'stay_time': self.stay_time_input.value(),
                'min_time_spend': self.min_time_input.value(),
                'max_time_spend': self.max_time_input.value(),
                'random_ad_clicking_enabled': self.enable_random_ad_clicking.isChecked(),
                'random_click_ratio': self.random_click_ratio_slider.value(),
                'ad_selectors': self._get_ad_selector_data_from_widget(),
                'selected_browser_engines': [
                    e for e, chk in [
                        ('Chromium', self.engine_chromium_check),
                        ('Firefox', self.engine_firefox_check),
                        ('Orbita', self.engine_orbita_check),
                    ] if chk.isChecked()
                ] or ['Chromium'],  # Fall back to Chromium when nothing selected
                'referral_sources': [],
                'utm_campaign': '',
                'utm_medium': 'social',
                'utm_term': '',
                'utm_content': '',
                'search_keyword': '',
                'target_domain': '',
                'search_engine': 'Google',
                'enable_interaction': self.enable_interaction.isChecked(),
                'enable_extra_pages': self.enable_extra_pages.isChecked(),
                'max_pages': self.max_pages_input.value(),
                'scroll_depth': self.scroll_depth_input.value(),
                'enable_mouse_movement': self.enable_mouse_movement.isChecked(),
                'enable_idle_pauses': self.enable_idle_pauses.isChecked(),
                'enable_consent': self.enable_consent.isChecked(),
                'enable_popups': self.enable_popups.isChecked(),
                'enable_text_highlight': self.enable_text_highlight.isChecked(),
                'high_cpc_enabled': False,
                'high_cpc_url': '',
                'high_cpc_target': '',
                'high_cpc_stay_time': 0,
            }
            
            if rpa_mode_enabled:
                # RPA Mode: Only RPA script and proxy are used
                # Sync visual workflow builder to JSON editor before reading the script
                # This ensures that any steps added via the visual builder are included
                self.sync_visual_to_json()
                
                rpa_script_text = self.script_editor.toPlainText().strip()
                if not rpa_script_text:
                    QMessageBox.warning(self, 'Check input', 'RPA Mode is enabled but no RPA script is provided.\n\nPlease add actions to workflow steps in the RPA Script Creator tab or enter a script in the JSON Editor.')
                    self.start_btn.setEnabled(True)
                    return
                
                # Validate and normalize RPA script JSON
                try:
                    raw_script = json.loads(rpa_script_text)

                    # M1: validate like save/load do — a builder-default
                    # step (empty selector / missing condition) must fail
                    # here with a clear 'Check input' warning instead of
                    # reaching the generic start handler.
                    validate_rpa_script_data(raw_script)

                    # Normalize the script to handle different formats
                    rpa_script = normalize_rpa_script(raw_script)
                    
                    if 'steps' not in rpa_script or not isinstance(rpa_script['steps'], list):
                        QMessageBox.warning(self, 'Check input', 'RPA script must contain a "steps" array.\n\nAdd a "steps" array to the script, then try again.')
                        self.start_btn.setEnabled(True)
                        return
                    
                    if len(rpa_script['steps']) == 0:
                        QMessageBox.warning(self, 'Check input', 'RPA script has no steps to execute.\n\nAdd at least one step in the RPA Script Creator, then try again.')
                        self.start_btn.setEnabled(True)
                        return
                        
                except json.JSONDecodeError as e:
                    QMessageBox.warning(self, 'Check input', f'RPA script has invalid JSON syntax: {str(e)}\n\nFix the JSON syntax, then try again.')
                    self.start_btn.setEnabled(True)
                    return
                except ValueError as e:
                    QMessageBox.warning(self, 'Check input', f'RPA script is invalid: {e}\n\nFix the script in the RPA Script Creator, then try again.')
                    self.start_btn.setEnabled(True)
                    return
                
                # RPA mode inherits every shared key from base_config and
                # only adds its script (P3-8).
                config = {
                    **base_config,
                    'rpa_mode': True,
                    'rpa_script': rpa_script,
                }
                
                self.log_manager.log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
                self.log_manager.log('RPA Mode Enabled - All other features disabled')
                self.log_manager.log('Only RPA script and proxy settings are active')
                self.log_manager.log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')
                
            else:
                # Normal Mode: Standard automation
                # Get visit type first to determine what validation is needed
                visit_type = 'direct'
                if self.visit_referral_radio.isChecked():
                    visit_type = 'referral'
                elif self.visit_search_radio.isChecked():
                    visit_type = 'search'
                elif self.visit_high_cpc_radio.isChecked():
                    visit_type = 'high_cpc'
                
                # Check if HIGH CPC/CPM Mode is enabled (via radio button)
                high_cpc_enabled = (visit_type == 'high_cpc')
                
                # Validate search keyword and target domain if search type is selected
                if visit_type == 'search':
                    keyword = self.search_keyword_input.text().strip()
                    target_domain = self.target_domain_input.text().strip()
                    search_engine = self.search_engine_combo.currentText()  # Get selected search engine
                    if not keyword:
                        QMessageBox.warning(self, 'Check input', 'Please enter a search keyword for Search Visit type')
                        self.start_btn.setEnabled(True)
                        return
                    if not target_domain:
                        QMessageBox.warning(self, 'Check input', 'Please enter a target domain for Search Visit type')
                        self.start_btn.setEnabled(True)
                        return
                    # For search visits, we don't need target URLs since we use keyword + target domain
                    url_list = [target_domain]  # Use target domain as the URL list
                elif high_cpc_enabled:
                    # Validate HIGH CPC/CPM Mode fields (L8: the shared
                    # URL validator, not just a non-empty check — a
                    # typo'd URL used to fail only at runtime in goto).
                    high_cpc_url = normalize_url(self.high_cpc_url_input.text())
                    high_cpc_target = normalize_url(self.high_cpc_target_input.text())
                    if not high_cpc_url:
                        QMessageBox.warning(self, 'Check input', 'Please enter a valid High CPC Website URL for HIGH CPC/CPM Visit type')
                        self.start_btn.setEnabled(True)
                        return
                    if not high_cpc_target:
                        QMessageBox.warning(self, 'Check input', 'Please enter a valid Target Domain URL for HIGH CPC/CPM Visit type')
                        self.start_btn.setEnabled(True)
                        return
                    # For HIGH CPC/CPM Mode, we don't need target URLs since we use HIGH CPC settings
                    # The target domain is provided in HIGH CPC settings instead
                    url_list = []  # Empty list - not needed for HIGH CPC mode
                else:
                    # For direct and referral visits, we need target URLs
                    # Validate inputs - collect URLs from list widget
                    url_list = []
                    for i in range(self.url_list_widget.count()):
                        url = self.url_list_widget.item(i).text().strip()
                        if url:
                            url_list.append(url)
                    
                    # If no URLs in list, check input field (L1: the
                    # same shared validator Add uses — the old fallback
                    # took the raw text with no validation at all).
                    if not url_list:
                        raw_url = self.url_input.text().strip()
                        if raw_url:
                            url = normalize_url(raw_url)
                            if url is None:
                                QMessageBox.warning(self, 'Check input', 'Please enter a valid target URL (e.g. https://example.com or http://localhost:8080).')
                                self.start_btn.setEnabled(True)
                                return
                            url_list.append(url)
                    
                    if not url_list:
                        QMessageBox.warning(self, 'Check input', 'Please enter at least one target URL')
                        self.start_btn.setEnabled(True)
                        return
                
                # Collect referral sources if referral type is selected
                referral_sources = []
                utm_campaign = ''
                utm_medium = 'social'
                utm_term = ''
                utm_content = ''
                
                if visit_type == 'referral':
                    # Collect selected platforms
                    if self.referral_facebook.isChecked():
                        referral_sources.append('facebook')
                    if self.referral_google.isChecked():
                        referral_sources.append('google')
                    if self.referral_twitter.isChecked():
                        referral_sources.append('twitter')
                    if self.referral_telegram.isChecked():
                        referral_sources.append('telegram')
                    if self.referral_instagram.isChecked():
                        referral_sources.append('instagram')
                    if self.referral_reddit.isChecked():
                        referral_sources.append('reddit')
                    if self.referral_linkedin.isChecked():
                        referral_sources.append('linkedin')
                    if self.referral_pinterest.isChecked():
                        referral_sources.append('pinterest')
                    if self.referral_youtube.isChecked():
                        referral_sources.append('youtube')
                    if self.referral_tiktok.isChecked():
                        referral_sources.append('tiktok')
                    if self.referral_whatsapp.isChecked():
                        referral_sources.append('whatsapp')
                    if self.referral_snapchat.isChecked():
                        referral_sources.append('snapchat')
                    if self.referral_discord.isChecked():
                        referral_sources.append('discord')
                    if self.referral_medium.isChecked():
                        referral_sources.append('medium')
                    if self.referral_quora.isChecked():
                        referral_sources.append('quora')
                    if self.referral_tumblr.isChecked():
                        referral_sources.append('tumblr')
                    if self.referral_vk.isChecked():
                        referral_sources.append('vk')
                    if self.referral_weibo.isChecked():
                        referral_sources.append('weibo')
                    if self.referral_line.isChecked():
                        referral_sources.append('line')
                    
                    if not referral_sources:
                        QMessageBox.warning(self, 'Check input', 'Please select at least one referral source')
                        self.start_btn.setEnabled(True)
                        return
                    
                    # Collect UTM parameters
                    utm_campaign = self.utm_campaign_input.text().strip()
                    utm_medium = self.utm_medium_combo.currentText()
                    utm_term = self.utm_term_input.text().strip()
                    utm_content = self.utm_content_input.text().strip()
                    
                    # Campaign name is optional - if not provided, basic referral traffic will be used
                    if not utm_campaign:
                        self.log_manager.log('ℹ️ No campaign name provided. Basic referral traffic will be used without UTM tracking.', 'INFO')

                
                
                # Normal mode inherits every shared key from base_config and
                # only overrides the visit-specific ones (P3-8).
                config = {
                    **base_config,
                    'rpa_mode': False,
                    'url_list': url_list,
                    # Proxy rotation removed - each browser uses fixed proxy
                    'visit_type': visit_type,
                    'search_keyword': self.search_keyword_input.text().strip() if visit_type == 'search' else '',
                    'target_domain': self.target_domain_input.text().strip() if visit_type == 'search' else '',
                    'search_engine': self.search_engine_combo.currentText() if visit_type == 'search' else 'Google',
                    'referral_sources': referral_sources,
                    'utm_campaign': utm_campaign,
                    'utm_medium': utm_medium,
                    'utm_term': utm_term,
                    'utm_content': utm_content,
                    # HIGH CPC/CPM Mode configuration
                    'high_cpc_enabled': high_cpc_enabled,
                    'high_cpc_url': self.high_cpc_url_input.text().strip(),
                    'high_cpc_target': self.high_cpc_target_input.text().strip(),
                    'high_cpc_stay_time': self.high_cpc_stay_time_input.value(),
                }
            
            # Lifecycle §1/§2 — claim the single automation slot. This
            # is the authoritative double-START gate, placed here (after
            # all config validation, before any thread exists) so a
            # rejected validation can never leave the slot claimed. It
            # also rejects a START while the previous run is still
            # stopping — worker.running is already False then, so the
            # P3-7 guards above cannot see it. automation_finished()
            # releases the slot (confirm_stopped) once the thread has
            # been joined and its browsers closed.
            _started, _start_reason = self.lifecycle.request_start()
            if not _started:
                self.log_manager.log(f'Cannot start automation: {_start_reason}.', 'WARNING')
                self.start_btn.setEnabled(True)
                return

            # Update UI
            self.start_btn.setEnabled(False)
            self.stop_btn.setEnabled(True)
            self._set_status_pill('running', '● Running…')

            # Create and start worker thread
            self._run_generation += 1
            self._run_log_start = len(getattr(self, '_log_entries', []))
            self._start_run_stats_timer()
            self.automation_thread = QThread()
            self.automation_worker = AutomationWorker(config, self.log_manager, self.lifecycle)
            
            # Configure proxy manager BEFORE starting thread
            if config['proxy_enabled']:
                if not config['proxy_list'].strip():
                    self.log_manager.log('✗ Cannot start: proxy is enabled but the Proxy List is empty — add proxies (one per line, ip:port) or uncheck "Enable Proxy".', 'ERROR')
                    QMessageBox.warning(
                        self, 'Check input',
                        'Proxy is enabled but the Proxy List is empty.\n\nAdd proxies (one per line, e.g. 127.0.0.1:8080) or uncheck "Enable Proxy".',
                    )
                    self.automation_finished()
                    return
                self.log_manager.log('Configuring proxy settings...')
                self.automation_worker.browser_manager.proxy_manager.proxy_enabled = True
                # Parse proxy list with the format selector's value
                # (Auto-detect by default — the old behaviour exactly).
                self.automation_worker.browser_manager.proxy_manager.proxy_list = \
                    self.automation_worker.browser_manager.proxy_manager.parse_proxy_list(
                        config['proxy_list'],
                        forced_format=self._current_proxy_format())
                # Tell the user WHICH lines were rejected and why
                # (line numbers + reasons only — never the raw lines,
                # which may contain passwords). Bounded to 5 entries.
                _skipped = self.automation_worker.browser_manager.proxy_manager.last_parse_errors
                if _skipped:
                    _shown = '; '.join(
                        f"line {e['line']}: {e['error']}" for e in _skipped[:5])
                    _more = f" (and {len(_skipped) - 5} more)" if len(_skipped) > 5 else ""
                    self.log_manager.log(
                        f'⚠ Skipped {len(_skipped)} malformed proxy line(s): {_shown}{_more}',
                        'WARNING')

                # §9 status lines: entries parsed, unique identities,
                # and any malformed lines skipped (the GUI counter
                # shows the per-line reasons; the log keeps the count).
                _pm_start = self.automation_worker.browser_manager.proxy_manager
                _parsed_total = len(_pm_start.proxy_list)
                self.log_manager.log(f'Proxy entries parsed: {_parsed_total}')
                self.log_manager.log(f'Unique proxies: {ProxyManager.count_unique_proxies(_pm_start.proxy_list)}')
                _malformed = getattr(_pm_start, 'last_parse_malformed', 0)
                if _malformed:
                    self.log_manager.log(f'{_malformed} proxy line(s) skipped as invalid — see the proxy counter for the reasons', 'WARNING')

                # 'Remove duplicates' backstop: the tick dedupes the
                # input text when pressed, but a paste made after the
                # tick can reintroduce repeats — dedupe the parsed
                # pool too so the setting is honoured at Start.
                if self.proxy_remove_dupes_check.isChecked():
                    _deduped = ProxyManager.deduplicate_proxies(_pm_start.proxy_list)
                    _removed = _parsed_total - len(_deduped)
                    if _removed:
                        _pm_start.proxy_list = _deduped
                        self.log_manager.log(f'Removed {_removed} duplicate proxy entr(y/ies) (first occurrence kept)')

                # Proxy mode + loop count from the proxy section.
                # Rotating loops the list for the loop count; Sticky
                # walks it once, line by line. Set before
                # initialize_queue() so the loop counter starts at 0.
                _pm = self.automation_worker.browser_manager.proxy_manager
                _pm.set_proxy_mode(self.proxy_mode_combo.currentData())
                _pm.set_proxy_loop_count(self.proxy_loop_count_spin.value())

                # Initialize proxy queue for distribution
                self.automation_worker.browser_manager.proxy_manager.initialize_queue()

                proxy_count = len(self.automation_worker.browser_manager.proxy_manager.proxy_list)
                if proxy_count == 0:
                    self.log_manager.log('✗ Cannot start: proxy is enabled but no valid proxies parsed from the Proxy List — check the format (ip:port, one per line). The counter above the list shows how many lines were rejected.', 'ERROR')
                    QMessageBox.warning(
                        self, 'Check input',
                        'Proxy is enabled but none of the lines in the Proxy List could be parsed.\n\nCheck the format (ip:port, one per line) or uncheck "Enable Proxy".',
                    )
                    self.automation_finished()
                    return
                self.log_manager.log(f'✓ Proxy configuration complete: {proxy_count} proxies loaded (mode: {_pm.proxy_mode}, loops: {_pm.proxy_loop_count})')
            else:
                self.log_manager.log('Proxy disabled, using direct connection')
            
            self.automation_worker.moveToThread(self.automation_thread)
            
            # Connect signals
            self.automation_thread.started.connect(self.automation_worker.run)
            self.automation_worker.log_signal.connect(self.append_log)
            self.automation_worker.finished_signal.connect(self.automation_finished)
            
            # Start thread
            self.automation_thread.start()
            
            self.log_manager.log('Automation started from GUI')
            
        except Exception as e:
            QMessageBox.critical(self, 'Error', f'Failed to start automation: {e}\n\nCheck the Logs tab for details, then try again.')
            self.automation_finished()
    
    def _shutdown_download_workers(self) -> None:
        """Stop Downloads worker threads before the app exits.

        Quick fix: closeEvent already quits the browser-setup and
        automation threads (sweep B12 / P3-1); the Downloads panels'
        worker threads were missed, so closing the app mid-download
        aborted with "QThread: Destroyed while thread is still
        running". Only called once the close is confirmed, so a
        cancelled close leaves downloads running.
        """
        panel = getattr(self, 'downloads_panel', None)
        if panel is not None:
            try:
                panel.shutdown_workers()
            except RuntimeError:
                pass
        dialog_panel = getattr(self, '_missing_browsers_panel', None)
        if dialog_panel is not None:
            try:
                dialog_panel.shutdown_workers()
            except RuntimeError:
                pass

    def _is_run_active(self) -> bool:
        """True while an automation run is active (pill guard).

        Quick fix: the status pill must only flip to "Setup needed"
        when no run is active — never clobber the Running / Stopped /
        Error state of a live or just-finished run.
        """
        worker = getattr(self, 'automation_worker', None)
        if worker is not None and getattr(worker, 'running', False):
            return True
        thread = getattr(self, 'automation_thread', None)
        if thread is not None:
            try:
                return bool(thread.isRunning())
            except RuntimeError:
                return False
        return False

    def _set_status_pill(self, state: str, text: str) -> None:
        """Set the status pill state + text (D5, property-driven QSS).

        The QSS block keys off the dynamic 'status' property; a
        property change needs an unpolish/polish cycle to repaint.
        """
        self.status_label.setProperty('status', state)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)
        self.status_label.setText(text)

    def _set_missing_components_banner(self, visible: bool) -> None:
        """Show/hide the Control-tab missing-components banner (D10)."""
        banner = getattr(self, 'missing_components_banner', None)
        if banner is not None:
            banner.setVisible(visible)

    def _go_to_downloads(self) -> None:
        """Switch the main window to the Downloads tab (D9/D10)."""
        self.switch_content(6)
        nav_button = self.nav_button_group.button(6)
        if nav_button is not None:
            nav_button.setChecked(True)

    def _wrap_list_with_empty_state(self, list_widget, hint_text: str):
        """Wrap a QListWidget with a centred empty-state hint (D6).

        The hint overlays the list while it is empty and hides on the
        first item; model signals cover every mutation path (add,
        remove, clear, import). The hint ignores mouse events so
        drag-and-drop onto the (empty) workflow list still reaches
        the list underneath.
        """
        hint = QLabel(hint_text)
        hint.setAlignment(Qt.AlignCenter)
        hint.setWordWrap(True)
        hint.setStyleSheet('color: #64748b; font-style: italic; font-size: 12px;')
        hint.setAttribute(Qt.WA_TransparentForMouseEvents)
        stack = QStackedLayout()
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setStackingMode(QStackedLayout.StackAll)
        stack.addWidget(list_widget)
        stack.addWidget(hint)
        container = QWidget()
        container.setLayout(stack)
        container.setSizePolicy(list_widget.sizePolicy())
        container.setMinimumHeight(list_widget.minimumHeight())
        container.setMaximumHeight(list_widget.maximumHeight())

        def _refresh_hint(*_args):
            if not isValid(list_widget) or not isValid(hint):
                return  # view already destroyed during teardown; nothing to update
            hint.setVisible(list_widget.count() == 0)

        model = list_widget.model()
        model.rowsInserted.connect(_refresh_hint)
        model.rowsRemoved.connect(_refresh_hint)
        model.modelReset.connect(_refresh_hint)
        _refresh_hint()
        return container

    def _log_level_visible(self, level: str) -> bool:
        """Whether a log level passes the Logs-tab filter (D7)."""
        current = getattr(self, '_log_filter', 'ALL')
        if current == 'ALL':
            return True
        if current == 'INFO':
            return level in ('INFO', 'DEBUG')
        return level == current

    def _set_log_filter(self, level: str) -> None:
        """Switch the Logs-tab level filter and re-render (D7)."""
        self._log_filter = level
        for button in self.log_filter_group.buttons():
            button.setProperty('primary', button.isChecked())
            button.style().unpolish(button)
            button.style().polish(button)
        self.log_display.clear()
        for entry_level, entry_html in getattr(self, '_log_entries', []):
            if self._log_level_visible(entry_level):
                self.log_display.append(entry_html)
        scrollbar = self.log_display.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def stop_automation(self):
        """Stop the automation process."""
        # Sweep B5: Stop is single-shot — disable it on the first click
        # so mashing it cannot re-arm the watchdog and reset the 30 s
        # cap indefinitely. It is re-enabled only by automation_finished
        # / the stop timeout.
        if not getattr(self, 'stop_btn', None) or not self.stop_btn.isEnabled():
            return
        if self.automation_worker:
            # Lifecycle §2 — move RUNNING/STARTING -> STOPPING. A second
            # Stop while already stopping is rejected here (the B5
            # single-shot disable above already prevents it from the
            # button; this covers programmatic calls) so the watchdog is
            # never re-armed. Stop is never *blocked* by this gate: if
            # the lifecycle says IDLE while a worker demonstrably
            # exists, the worker is still stopped below.
            _stop_ok, _stop_reason = self.lifecycle.request_stop()
            if not _stop_ok and self.lifecycle.phase == self.lifecycle.STOPPING:
                self.log_manager.log(f'Stop request ignored: {_stop_reason}.', 'WARNING')
                return
            if not _stop_ok:
                self.log_manager.log(f'Stop lifecycle note: {_stop_reason} — proceeding with stop anyway.', 'WARNING')
            self.stop_btn.setEnabled(False)
            self.automation_worker.stop()
            self.append_log('Stop requested...')
            # If the worker never finishes, automation_finished never fires
            # and Start would stay disabled forever — arm a fallback (P3-7).
            self._stop_timeout_attempts = 0
            self._stop_armed_thread = self.automation_thread
            self._stop_generation = self._run_generation
            _generation = self._run_generation
            QTimer.singleShot(5000, lambda: self._on_stop_timeout(_generation))

    def _on_stop_timeout(self, generation=None):
        """UI fallback: re-enable Start once the old run has really stopped.

        Never re-enable Start while the old automation thread is still
        running: a new run would open N more browsers on top of the old
        run's windows. Re-arm the timer while the thread is alive (up to
        30 s); after that, keep Start disabled and tell the user to
        restart the app rather than risk a duplicate run.

        Sweep B5: a timer armed for an older run generation does
        nothing — if the worker finished normally, automation_finished
        already set the pill to "● Ready" (and bumped the generation),
        and this timer must not overwrite it with "● Stopped".
        """
        if generation is not None and generation != getattr(self, '_run_generation', None):
            return
        thread = getattr(self, 'automation_thread', None)
        armed = getattr(self, '_stop_armed_thread', None)
        if thread is not None and thread is not armed:
            # A new run started after this timeout was armed — the
            # timer is stale; the new run owns the pill now.
            return
        if thread is not None and thread.isRunning():
            attempts = getattr(self, '_stop_timeout_attempts', 0) + 1
            self._stop_timeout_attempts = attempts
            if attempts < 6:
                self.log_manager.log(
                    'Stop is still in progress — waiting for the previous run to finish before Start can be used again.',
                    'WARNING',
                )
                QTimer.singleShot(5000, lambda: self._on_stop_timeout(generation))
                return
            self.log_manager.log(
                'Stop timed out after 30 seconds — the previous run is still stopping. '
                'Restart the app before starting again; Start stays disabled to avoid a duplicate run.',
                'WARNING',
            )
            self._set_status_pill('error', '● Stop timed out — restart the app')
            return
        self._stop_timeout_attempts = 0
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self._set_status_pill('stopped', '● Stopped')

    def automation_finished(self, outcome: str = 'clean', message: str = ''):
        """Handle automation completion.

        Sweep B14: the pill reflects the run outcome — a run that died
        on error shows an error pill, a stopped run shows Stopped, and
        only a clean finish shows Ready. Bumping the run generation
        here also disarms any pending stop-timeout timer (B5).
        """
        self._run_generation += 1
        self._stop_run_stats_timer()
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        if outcome == 'error':
            self._set_status_pill('error', f'● Error — {message[:80]}' if message else '● Error')
        elif outcome == 'stopped':
            self._set_status_pill('stopped', '● Stopped')
        else:
            self._set_status_pill('ready', '● Ready')
        self._update_run_stats()

        if self.automation_thread:
            self.automation_thread.quit()
            # Never block the GUI thread forever (P3-2): give the worker
            # 5 s to exit, then terminate as a last resort.
            if not self.automation_thread.wait(5000):
                self.log_manager.log(
                    'Automation thread did not stop within 5 seconds — terminating it.',
                    'WARNING',
                )
                self.automation_thread.terminate()
                self.automation_thread.wait(2000)
                # A terminated thread cannot close its browsers — they
                # would stay open as orphans and inflate the next run's
                # count. Close them by profile directory now.
                orphaned = BrowserManager.close_orphaned_browsers()
                if orphaned:
                    self.log_manager.log(
                        f'Closed {orphaned} browser process(es) orphaned by the terminated run.',
                        'WARNING',
                    )
            self.automation_thread = None

        self.automation_worker = None
        # Lifecycle §2: the run is fully over only now — the worker
        # thread has been joined above and its browsers closed in the
        # worker's own shutdown — so release the single automation slot
        # and let the next START be accepted. Idempotent: a second call
        # (direct call + finished signal) is a no-op once IDLE.
        self.lifecycle.confirm_stopped()

    def _start_run_stats_timer(self) -> None:
        """Start the 2 s live-counter refresh for the Control tab (B14)."""
        self._stop_run_stats_timer()
        self._run_stats_timer = QTimer(self)
        self._run_stats_timer.setInterval(2000)
        self._run_stats_timer.timeout.connect(self._update_run_stats)
        self._run_stats_timer.start()
        self._update_run_stats()

    def _stop_run_stats_timer(self) -> None:
        timer = getattr(self, '_run_stats_timer', None)
        if timer is not None:
            timer.stop()
            self._run_stats_timer = None

    def _update_run_stats(self) -> None:
        """Refresh the Control-tab live counter (sweep B14).

        Browsers running comes from the worker's live context list;
        completed / errors are counted from this run's log entries
        (completed = "completed successfully" lines, errors = ERROR
        lines since the run started).
        """
        label = getattr(self, 'run_stats_label', None)
        if label is None:
            return
        worker = getattr(self, 'automation_worker', None)
        if worker is None:
            label.setText('No run active.')
            return
        browsers = len(getattr(worker, 'active_browsers', []) or [])
        entries = getattr(self, '_log_entries', [])[getattr(self, '_run_log_start', 0):]
        completed = sum(1 for _level, html_text in entries
                        if 'completed successfully' in re.sub(r'<[^>]+>', '', html_text).lower())
        errors = sum(1 for level, _html_text in entries if level == 'ERROR')
        label.setText(
            f'Browsers running: {browsers}  •  '
            f'Profiles completed: {completed}  •  Errors: {errors}')

    def append_log(self, log_entry: str):
        """Append log to display with color coding."""
        # Readable on the white log background (P3-3): level colors are
        # the app tokens now (R25 S5) — ERROR danger, WARNING amber,
        # INFO go-green, DEBUG slate-grey.
        level_colors = {
            'ERROR': '#dc2626',
            'WARNING': '#b45309',
            'DEBUG': '#64748b',
            'INFO': '#15803d',
        }
        # Match the level marker only at the start of the entry (after the
        # '[timestamp] ' prefix) — not a '[INFO]' substring inside user
        # content later in the message (P3-22).
        level = 'INFO'
        rest = log_entry
        if rest.startswith('['):
            closing = rest.find(']')
            if closing != -1:
                rest = rest[closing + 1:].lstrip()
        for candidate in level_colors:
            if rest.startswith(f'[{candidate}]'):
                level = candidate
                break

        escaped_entry = html.escape(log_entry).replace('\n', '<br>')
        colored_log = (
            f'<span style="color: {level_colors[level]};">'
            f'{escaped_entry}</span>'
        )
        # Keep the entry for the Logs-tab level filter (D7): a filter
        # toggle re-renders from this list instead of re-reading the UI.
        entries = getattr(self, '_log_entries', None)
        if entries is None:
            entries = self._log_entries = []
        entries.append((level, colored_log))
        if len(entries) > 5000:
            del entries[:len(entries) - 5000]
        if not self._log_level_visible(level):
            return
        scrollbar = self.log_display.verticalScrollBar()
        should_follow = scrollbar.value() >= scrollbar.maximum() - 12
        self.log_display.append(colored_log)
        
        if should_follow:
            scrollbar.setValue(scrollbar.maximum())
    
    def export_logs(self):
        """Export the currently filtered log entries to a file (sweep B13)."""
        entries = getattr(self, '_log_entries', [])
        visible = [(level, html_text) for level, html_text in entries
                   if self._log_level_visible(level)]
        if not visible:
            QMessageBox.information(self, 'Export Logs', 'There are no log entries to export.')
            return
        file_path, _ = QFileDialog.getSaveFileName(
            self, 'Export Logs', 'humanexbot-logs.txt',
            'Text Files (*.txt);;All Files (*)',
        )
        if not file_path:
            return
        try:
            lines = []
            for _level, html_text in visible:
                plain = re.sub(r'<[^>]+>', '', html_text)
                lines.append(html.unescape(plain))
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write('\n'.join(lines) + '\n')
            QMessageBox.information(
                self, 'Export Logs',
                f'Exported {len(lines)} log entr{"y" if len(lines) == 1 else "ies"} to:\n{file_path}')
        except OSError as exc:
            QMessageBox.critical(self, 'Export Logs', f'Could not write the log file:\n{exc}')

    def clear_logs(self):
        """Clear log display."""
        self.log_display.clear()
        self._log_entries = []
        self.log_manager.clear_logs()
    
    def save_script(self):
        """Save RPA script to file."""
        try:
            script_text = self.script_editor.toPlainText()
            if not script_text:
                QMessageBox.warning(self, 'Warning', 'No script to save.\n\nAdd steps in the RPA Script Creator first, then save.')
                return
            
            # Validate JSON and the basic script shape before writing it.
            raw_data = json.loads(script_text)
            validate_rpa_script_data(raw_data)

            # Normalize before writing so save/load round-trip is consistent
            # (load_script normalizes on read; a raw save would drift).
            script_text = json.dumps(normalize_rpa_script(raw_data), indent=2)
            
            file_path, _ = QFileDialog.getSaveFileName(
                self, 'Save Script', '', 'JSON Files (*.json)'
            )
            
            if file_path:
                with open(file_path, 'w', encoding='utf-8') as f:
                    f.write(script_text)
                QMessageBox.information(self, 'Done', 'Script saved successfully')
                
        except json.JSONDecodeError as e:
            QMessageBox.critical(self, 'Check input', f'Invalid JSON: {e}\n\nFix the JSON syntax, then save again.')
        except Exception as e:
            QMessageBox.critical(self, 'Error', f'Failed to save script: {e}\n\nCheck the file location and try again.')
    
    def load_script(self):
        """Load RPA script from file with normalization support."""
        try:
            file_path, _ = QFileDialog.getOpenFileName(
                self, 'Load Script', '', 'JSON Files (*.json)'
            )
            
            if file_path:
                with open(file_path, 'r', encoding='utf-8-sig') as f:
                    script_text = f.read()
                
                # Parse JSON
                raw_data = json.loads(script_text)
                
                validate_rpa_script_data(raw_data)

                # Normalize the script to internal format
                normalized_script = normalize_rpa_script(raw_data)
                
                # Convert normalized script back to JSON string
                normalized_text = json.dumps(normalized_script, indent=2)
                
                # Set the normalized JSON text (this will trigger sync_json_to_visual via textChanged signal)
                self.script_editor.setPlainText(normalized_text)
                
                QMessageBox.information(self, 'Done', 
                    f'Script loaded and normalized successfully!\n'
                    f'Loaded {len(normalized_script["steps"])} action(s) into workflow.')
                
        except json.JSONDecodeError as e:
            QMessageBox.critical(self, 'Check input', f'Invalid JSON: {e}\n\nFix the JSON syntax, then load again.')
        except Exception as e:
            QMessageBox.critical(self, 'Error', f'Failed to load script: {e}\n\nCheck the file and try again.')
    
    # ========================================================================
    # VISUAL BUILDER METHODS
    # ========================================================================
    
    def add_workflow_step(self):
        """Add a step from toolbox to workflow."""
        current_item = self.action_toolbox.currentItem()
        if not current_item:
            QMessageBox.warning(self, 'Warning', 'Please select an action from the toolbox')
            return
        
        action_name = current_item.text()
        step_type = self.action_to_step_type(action_name)
        
        # Create step with UUID
        step = {
            'id': str(uuid.uuid4()),
            'type': step_type,
            'config': self.get_default_config(step_type)
        }
        
        self.workflow_steps.append(step)
        
        # Add to visual list
        display_text = f"{action_name}"
        list_item = QListWidgetItem(display_text)
        list_item.setData(Qt.UserRole, step['id'])
        self.workflow_list.addItem(list_item)
        
        # Sync to JSON
        self.sync_visual_to_json()
    
    def remove_workflow_step(self):
        """Remove selected step from workflow."""
        current_row = self.workflow_list.currentRow()
        if current_row < 0:
            QMessageBox.warning(self, 'Warning', 'Please select a step to remove')
            return
        
        # Remove from list and data
        item = self.workflow_list.takeItem(current_row)
        step_id = item.data(Qt.UserRole)
        
        self.workflow_steps = [s for s in self.workflow_steps if s['id'] != step_id]
        
        # Clear configuration panel
        self.clear_step_config()
        
        # Sync to JSON
        self.sync_visual_to_json()
    
    def clear_workflow(self):
        """Clear all workflow steps."""
        reply = QMessageBox.question(
            self, 'Confirm Clear',
            'Are you sure you want to clear all workflow steps?',
            QMessageBox.Yes | QMessageBox.No
        )
        
        if reply == QMessageBox.Yes:
            self.workflow_list.clear()
            self.workflow_steps = []
            self.clear_step_config()
            self.sync_visual_to_json()
    
    def on_workflow_item_clicked(self, item):
        """Handle workflow item click to show configuration."""
        step_id = item.data(Qt.UserRole)
        step = next((s for s in self.workflow_steps if s['id'] == step_id), None)
        
        if step:
            self.show_step_config(step)
    
    def show_step_config(self, step: Dict[str, Any]):
        """Show configuration panel for selected step."""
        # H2: resolve the live step by id — a JSON sync may have rebuilt
        # the workflow since this panel's step object was captured.
        step_id = step.get('id') if isinstance(step, dict) else None
        if step_id is not None:
            step = next(
                (s for s in self.workflow_steps if s.get('id') == step_id),
                step,
            )
        self.clear_step_config()
        
        step_type = step['type']
        config = step.get('config', {})
        
        # Add configuration fields based on step type
        if step_type == 'navigate':
            # Access Website configuration
            url_input = QLineEdit(config.get('url', ''))
            url_input.textChanged.connect(lambda text: self.update_step_config(step, 'url', text))
            self.step_config_layout.addRow('Access URL:', url_input)
            
            timeout_input = QSpinBox()
            timeout_input.setRange(1000, 120000)
            timeout_input.setValue(config.get('timeout', 30000))
            timeout_input.valueChanged.connect(lambda val: self.update_step_config(step, 'timeout', val))
            self.step_config_layout.addRow('Timeout (ms):', timeout_input)
        
        elif step_type == 'wait':
            # Time configuration
            mode_combo = QComboBox()
            mode_combo.addItems(['Fixed', 'Random'])
            mode_combo.setCurrentText(config.get('mode', 'Fixed'))
            # Rebuild the panel when the mode changes so Max Duration
            # appears as soon as Random is selected (P3-12).
            mode_combo.currentTextChanged.connect(
                lambda text: (self.update_step_config(step, 'mode', text),
                              self.show_step_config(step))
            )
            self.step_config_layout.addRow('Timeout Waiting:', mode_combo)
            
            duration_input = QSpinBox()
            duration_input.setRange(100, 60000)
            duration_input.setValue(config.get('duration', 2000))
            duration_input.valueChanged.connect(lambda val: self.update_step_config(step, 'duration', val))
            self.step_config_layout.addRow('Duration (ms):', duration_input)
            
            if config.get('mode', 'Fixed') == 'Random':
                max_duration_input = QSpinBox()
                max_duration_input.setRange(100, 60000)
                max_duration_input.setValue(config.get('max_duration', 5000))
                max_duration_input.valueChanged.connect(lambda val: self.update_step_config(step, 'max_duration', val))
                self.step_config_layout.addRow('Max Duration (ms):', max_duration_input)
        
        elif step_type == 'scroll':
            # Scroll configuration with type, position and speed
            scroll_type_combo = QComboBox()
            scroll_type_combo.addItems(['Smooth', 'Auto'])
            scroll_type_combo.setCurrentText(config.get('scroll_type', 'Smooth'))
            scroll_type_combo.currentTextChanged.connect(lambda text: self.update_step_config(step, 'scroll_type', text))
            self.step_config_layout.addRow('Scroll Type:', scroll_type_combo)
            
            # Position option (Top, Intermediate, Bottom)
            position_combo = QComboBox()
            position_combo.addItems(['Top', 'Intermediate', 'Bottom'])
            position_combo.setCurrentText(config.get('position', 'Intermediate'))
            position_combo.currentTextChanged.connect(lambda text: self.update_step_config(step, 'position', text))
            self.step_config_layout.addRow('Position:', position_combo)
            
            depth_input = QSpinBox()
            depth_input.setRange(0, 100)
            depth_input.setValue(config.get('depth', 50))
            depth_input.valueChanged.connect(lambda val: self.update_step_config(step, 'depth', val))
            self.step_config_layout.addRow('Depth (%):', depth_input)
            
            min_speed_input = QSpinBox()
            min_speed_input.setRange(50, 2000)
            min_speed_input.setValue(config.get('min_speed', 100))
            min_speed_input.valueChanged.connect(lambda val: self.update_step_config(step, 'min_speed', val))
            self.step_config_layout.addRow('Min Scroll Speed (ms):', min_speed_input)
            
            max_speed_input = QSpinBox()
            max_speed_input.setRange(50, 2000)
            max_speed_input.setValue(config.get('max_speed', 500))
            max_speed_input.valueChanged.connect(lambda val: self.update_step_config(step, 'max_speed', val))
            self.step_config_layout.addRow('Max Scroll Speed (ms):', max_speed_input)
        
        elif step_type == 'click':
            selector_input = QLineEdit(config.get('selector', ''))
            selector_input.textChanged.connect(lambda text: self.update_step_config(step, 'selector', text))
            self.step_config_layout.addRow('Selector:', selector_input)
        
        elif step_type == 'input':
            selector_input = QLineEdit(config.get('selector', ''))
            selector_input.textChanged.connect(lambda text: self.update_step_config(step, 'selector', text))
            self.step_config_layout.addRow('Selector:', selector_input)
            
            text_input = QLineEdit(config.get('text', ''))
            text_input.textChanged.connect(lambda text: self.update_step_config(step, 'text', text))
            self.step_config_layout.addRow('Text:', text_input)
        
        elif step_type == 'if':
            # Statement If configuration — structured condition (see
            # ScriptExecutor._evaluate_condition). The old free-text
            # 'condition' field held Playwright code, which is never
            # evaluated; a legacy value is still honoured as an
            # element-exists check on the selector it names.
            condition_type_combo = QComboBox()
            condition_type_combo.addItems(['element_exists', 'text_contains', 'url_contains', 'title_contains'])
            condition_type_combo.setCurrentText(config.get('condition_type', 'element_exists'))
            condition_type_combo.currentTextChanged.connect(lambda text: self.update_step_config(step, 'condition_type', text))
            self.step_config_layout.addRow('Condition Type:', condition_type_combo)

            condition_value_input = QLineEdit(config.get('condition_value', ''))
            condition_value_input.setPlaceholderText('Text / URL fragment to look for')
            condition_value_input.textChanged.connect(lambda text: self.update_step_config(step, 'condition_value', text))
            self.step_config_layout.addRow('Condition Value:', condition_value_input)

            condition_selector_input = QLineEdit(config.get('condition_selector', ''))
            condition_selector_input.setPlaceholderText('CSS selector (element_exists / text_contains)')
            condition_selector_input.textChanged.connect(lambda text: self.update_step_config(step, 'condition_selector', text))
            self.step_config_layout.addRow('Condition Selector:', condition_selector_input)

            if config.get('condition'):
                legacy_note = QLabel(f"Legacy condition {config.get('condition')!r} is still honoured as an element-exists check; the fields above take precedence when set.")
                legacy_note.setWordWrap(True)
                self.step_config_layout.addRow('Note:', legacy_note)

            nested_note = QLabel('Then/else steps (then_steps / else_steps) are edited in the JSON editor.')
            nested_note.setWordWrap(True)
            self.step_config_layout.addRow('Nested Steps:', nested_note)
        
        elif step_type == 'forLoopElements':
            # For Loop Elements configuration
            selector_input = QLineEdit(config.get('selector', ''))
            selector_input.setPlaceholderText('CSS selector for elements')
            selector_input.textChanged.connect(lambda text: self.update_step_config(step, 'selector', text))
            self.step_config_layout.addRow('Selector:', selector_input)
            
            max_items_input = QSpinBox()
            max_items_input.setRange(1, 1000)
            max_items_input.setValue(config.get('max_items', 10))
            max_items_input.valueChanged.connect(lambda val: self.update_step_config(step, 'max_items', val))
            self.step_config_layout.addRow('Max Items:', max_items_input)

            nested_note = QLabel('Nested steps (steps) run once per matched element — edit them in the JSON editor. A click/input step with no selector acts on the current element. Capped at 50 elements per run.')
            nested_note.setWordWrap(True)
            self.step_config_layout.addRow('Nested Steps:', nested_note)
        
        elif step_type == 'forLoopTimes':
            # For Loop Times configuration
            iterations_input = QSpinBox()
            iterations_input.setRange(1, 1000)
            iterations_input.setValue(config.get('iterations', 5))
            iterations_input.valueChanged.connect(lambda val: self.update_step_config(step, 'iterations', val))
            self.step_config_layout.addRow('Iterations:', iterations_input)

            nested_note = QLabel('Nested steps (steps) repeat once per iteration — edit them in the JSON editor. Capped at 100 iterations per run.')
            nested_note.setWordWrap(True)
            self.step_config_layout.addRow('Nested Steps:', nested_note)
        
        elif step_type == 'while':
            # While Loop configuration — structured condition (see
            # ScriptExecutor._evaluate_condition); the old free-text
            # 'condition' field held Playwright code, which is never
            # evaluated.
            condition_type_combo = QComboBox()
            condition_type_combo.addItems(['element_exists', 'text_contains', 'url_contains', 'title_contains'])
            condition_type_combo.setCurrentText(config.get('condition_type', 'element_exists'))
            condition_type_combo.currentTextChanged.connect(lambda text: self.update_step_config(step, 'condition_type', text))
            self.step_config_layout.addRow('Condition Type:', condition_type_combo)

            condition_value_input = QLineEdit(config.get('condition_value', ''))
            condition_value_input.setPlaceholderText('Text / URL fragment to look for')
            condition_value_input.textChanged.connect(lambda text: self.update_step_config(step, 'condition_value', text))
            self.step_config_layout.addRow('Condition Value:', condition_value_input)

            condition_selector_input = QLineEdit(config.get('condition_selector', ''))
            condition_selector_input.setPlaceholderText('CSS selector (element_exists / text_contains)')
            condition_selector_input.textChanged.connect(lambda text: self.update_step_config(step, 'condition_selector', text))
            self.step_config_layout.addRow('Condition Selector:', condition_selector_input)

            max_iterations_input = QSpinBox()
            max_iterations_input.setRange(1, 1000)
            max_iterations_input.setValue(config.get('max_iterations', 10))
            max_iterations_input.valueChanged.connect(lambda val: self.update_step_config(step, 'max_iterations', val))
            self.step_config_layout.addRow('Max Iterations:', max_iterations_input)

            timeout_input = QSpinBox()
            timeout_input.setRange(1000, 600000)
            timeout_input.setValue(config.get('timeout', 60000))
            timeout_input.valueChanged.connect(lambda val: self.update_step_config(step, 'timeout', val))
            self.step_config_layout.addRow('Timeout (ms):', timeout_input)

            if config.get('condition'):
                legacy_note = QLabel(f"Legacy condition {config.get('condition')!r} is still honoured as an element-exists check; the fields above take precedence when set.")
                legacy_note.setWordWrap(True)
                self.step_config_layout.addRow('Note:', legacy_note)

            nested_note = QLabel('Nested steps (steps) repeat while the condition holds — edit them in the JSON editor. Capped at 100 iterations and the timeout above per run.')
            nested_note.setWordWrap(True)
            self.step_config_layout.addRow('Nested Steps:', nested_note)

        elif step_type == 'newPage':
            info = QLabel('Opens a new blank tab in the browser. No settings needed.')
            info.setWordWrap(True)
            self.step_config_layout.addRow('New Tab:', info)

        elif step_type == 'closePage':
            info = QLabel('Closes the current page. No settings needed.')
            info.setWordWrap(True)
            self.step_config_layout.addRow('Close Page:', info)

        elif step_type == 'refresh':
            info = QLabel('Reloads the current page. No settings needed.')
            info.setWordWrap(True)
            self.step_config_layout.addRow('Refresh:', info)

        elif step_type == 'closeTab':
            info = QLabel('Closes the current tab. No settings needed.')
            info.setWordWrap(True)
            self.step_config_layout.addRow('Close Tab:', info)

        elif step_type == 'break':
            info = QLabel('Exits the innermost loop. No settings needed.')
            info.setWordWrap(True)
            self.step_config_layout.addRow('Exit Loop:', info)

        elif step_type == 'quitBrowser':
            info = QLabel('Closes the browser and ends the RPA run. No settings needed.')
            info.setWordWrap(True)
            self.step_config_layout.addRow('Quit Browser:', info)

        else:
            info = QLabel('No settings available for this step type.')
            info.setWordWrap(True)
            self.step_config_layout.addRow('Info:', info)
    
    def update_step_config(self, step: Dict[str, Any], key: str, value: Any):
        """Update step configuration."""
        # H2: the panel closes over a step dict that sync_json_to_visual
        # may have rebuilt — resolve the live step by id so edits land on
        # the step the workflow actually holds, not an orphaned dict.
        live_step = step
        step_id = step.get('id') if isinstance(step, dict) else None
        if step_id is not None:
            live_step = next(
                (s for s in self.workflow_steps if s.get('id') == step_id),
                step,
            )
        if 'config' not in live_step:
            live_step['config'] = {}
        live_step['config'][key] = value
        
        # Sync to JSON
        self.sync_visual_to_json()
    
    def clear_step_config(self):
        """Clear step configuration panel."""
        while self.step_config_layout.count():
            child = self.step_config_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
    
    def sync_visual_to_json(self):
        """Sync visual builder to JSON editor."""
        if self.syncing:
            return
        
        self.syncing = True
        
        try:
            # Build JSON from workflow steps
            script = {
                'name': 'Visual Builder Script',
                'description': 'Generated from visual builder',
                'steps': []
            }
            
            for step in self.workflow_steps:
                step_json = {'type': step['type']}
                step_json.update(step.get('config', {}))
                script['steps'].append(step_json)
            
            # Update JSON editor
            json_text = json.dumps(script, indent=2)
            self.script_editor.setPlainText(json_text)
        
        finally:
            self.syncing = False
    
    def _on_script_text_changed(self):
        """Debounce JSON-editor syncing (P3-10).

        Rebuilding the visual builder on every keystroke loses selection
        and config-panel state, so wait 400 ms after the last keystroke.
        """
        # H2: a programmatic setPlainText (from sync_visual_to_json) must
        # not arm the reverse sync — without this guard every config edit
        # rebuilds the workflow 400 ms later and orphans the panel.
        if self.syncing:
            return
        from PySide6.QtCore import QTimer
        timer = getattr(self, '_json_sync_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self.sync_json_to_visual)
            self._json_sync_timer = timer
        timer.start(400)

    def _set_script_sync_error(self, message: Optional[str]):
        """Show (or clear) the inline JSON-sync error under the editor.

        M5: a failed JSON → visual sync must be visible, not a silent
        ``pass`` that leaves a stale builder on screen.
        """
        self._json_sync_failed = message is not None
        label = getattr(self, 'script_sync_status', None)
        if label is None:
            return
        if message:
            label.setText(f'⚠ {message}')
            label.setStyleSheet('color: #b91c1c; font-weight: bold;')
        else:
            label.setText('')
            label.setStyleSheet('')

    def sync_json_to_visual(self):
        """Sync JSON editor to visual builder with normalization support."""
        if self.syncing:
            return
        
        self.syncing = True
        
        try:
            json_text = self.script_editor.toPlainText().strip()
            if not json_text:
                # M4: an emptied editor clears the workflow — otherwise
                # Start re-syncs the stale steps back and runs a script
                # the user just deleted.
                self.workflow_list.clear()
                self.workflow_steps = []
                self.clear_step_config()
                self._set_script_sync_error(None)
                return
            
            # Parse JSON
            raw_data = json.loads(json_text)
            
            # Normalize the script (handles different formats)
            normalized_script = normalize_rpa_script(raw_data)
            steps = normalized_script.get('steps', [])
            
            # Clear and rebuild workflow, reusing the existing id for any
            # step whose type + config did not change (P3-10) so selection
            # and config-panel state survive a sync.
            previous_ids_by_key: Dict[str, List[str]] = {}
            for old_step in self.workflow_steps:
                old_key = json.dumps(
                    {'type': old_step.get('type'), 'config': old_step.get('config', {})},
                    sort_keys=True, default=str,
                )
                previous_ids_by_key.setdefault(old_key, []).append(old_step.get('id', ''))
            selected_id = None
            current_item = self.workflow_list.currentItem()
            if current_item is not None:
                selected_id = current_item.data(Qt.UserRole)
            self.workflow_list.clear()
            self.workflow_steps = []
            
            for step_data in steps:
                step_type = step_data.get('type', '')
                
                # Reuse the previous id for an unchanged step; mint a fresh
                # UUID only for genuinely new steps.
                step_config = {k: v for k, v in step_data.items() if k != 'type'}
                step_key = json.dumps(
                    {'type': step_type, 'config': step_config},
                    sort_keys=True, default=str,
                )
                reused_ids = previous_ids_by_key.get(step_key)
                step_id = reused_ids.pop(0) if reused_ids else str(uuid.uuid4())
                step = {
                    'id': step_id,
                    'type': step_type,
                    'config': step_config
                }
                
                self.workflow_steps.append(step)
                
                # Add to visual list
                action_name = self.step_type_to_action(step_type)
                display_text = f"{action_name}"
                list_item = QListWidgetItem(display_text)
                list_item.setData(Qt.UserRole, step['id'])
                self.workflow_list.addItem(list_item)

            if selected_id is not None:
                for row in range(self.workflow_list.count()):
                    if self.workflow_list.item(row).data(Qt.UserRole) == selected_id:
                        self.workflow_list.setCurrentRow(row)
                        break
                # H2: re-show the panel for the selected step so its fields
                # track the rebuilt workflow instead of the orphaned step
                # object the panel previously closed over.
                selected_step = next(
                    (s for s in self.workflow_steps if s.get('id') == selected_id),
                    None,
                )
                if selected_step is not None:
                    self.show_step_config(selected_step)
            
            # Update JSON editor with normalized format (only if it changed)
            normalized_text = json.dumps(normalized_script, indent=2)
            if normalized_text != json_text:
                # Temporarily set syncing to False to update the editor
                self.syncing = False
                self.script_editor.setPlainText(normalized_text)
                self.syncing = True
            self._set_script_sync_error(None)

        except json.JSONDecodeError as e:
            # M5: never fail silently — show the error inline so the
            # visual builder is visibly stale instead of trusted.
            self._set_script_sync_error(f'Invalid JSON: {e}')
        except Exception as e:
            self._set_script_sync_error(f'Could not sync JSON to visual builder: {e}')
        
        finally:
            self.syncing = False
    
    def force_sync(self):
        """Force synchronization between the JSON editor and the visual builder.

        M5: a pending debounced JSON edit is flushed FIRST (sync JSON →
        visual) so clicking Sync within the 400 ms window cannot overwrite
        the just-typed JSON with the stale visual workflow. If that JSON is
        invalid, the visual builder is left untouched.
        """
        timer = getattr(self, '_json_sync_timer', None)
        if timer is not None and timer.isActive():
            timer.stop()
            self.sync_json_to_visual()
        if getattr(self, '_json_sync_failed', False):
            QMessageBox.warning(
                self, 'Check input',
                'The JSON editor has an error (see the message under the '
                'editor). Fix it first — the visual builder was not '
                'overwritten.'
            )
            return
        # Sync visual to JSON
        self.sync_visual_to_json()
        QMessageBox.information(self, 'Done', 'Visual builder synced to JSON editor')
    
    def action_to_step_type(self, action_name: str) -> str:
        """Convert action name to step type. Handles both old and new action names."""
        # Remove emoji prefix for matching
        clean_name = action_name.split(' ', 1)[1] if ' ' in action_name else action_name
        
        mapping = {
            # New names
            'New Tab': 'newPage',
            'Access Website': 'navigate',
            'Time': 'wait',
            'Scroll': 'scroll',
            'Click Element': 'click',
            'Input Text': 'input',
            'Close Page': 'closePage',
            'Refresh Webpage': 'refresh',
            'Close Tab': 'closeTab',
            'Statement If': 'if',
            'For Loop Elements': 'forLoopElements',
            'For Loop Times': 'forLoopTimes',
            'While Loop': 'while',
            'Exit Loop': 'break',
            'Quit Browser': 'quitBrowser',
            # Old names for backward compatibility
            'New Page': 'newPage',
            'Open Page': 'newPage',
            'Navigate': 'navigate',
            'Wait': 'wait',
        }
        return mapping.get(clean_name, 'unknown')
    
    def step_type_to_action(self, step_type: str) -> str:
        """Convert step type to action name."""
        mapping = {
            'newPage': 'New Tab',
            'navigate': 'Access Website',
            'wait': 'Time',
            'scroll': 'Scroll',
            'click': 'Click Element',
            'input': 'Input Text',
            'closePage': 'Close Page',
            'refresh': 'Refresh Webpage',
            'closeTab': 'Close Tab',
            'if': 'Statement If',
            'forLoopElements': 'For Loop Elements',
            'forLoopTimes': 'For Loop Times',
            'while': 'While Loop',
            'break': 'Exit Loop',
            'quitBrowser': 'Quit Browser'
        }
        return mapping.get(step_type, step_type)
    
    def get_default_config(self, step_type: str) -> Dict[str, Any]:
        """Get default configuration for step type."""
        defaults = {
            'navigate': {'url': 'https://example.com', 'timeout': 30000},
            'wait': {'duration': 2000, 'mode': 'Fixed', 'min_duration': 2000, 'max_duration': 5000},
            'scroll': {'depth': 50, 'scroll_type': 'Smooth', 'min_speed': 100, 'max_speed': 500},
            'click': {'selector': ''},
            'input': {'selector': '', 'text': ''},
            # Condition/loop steps: nested step lists (then_steps /
            # else_steps / steps) are edited in the JSON editor; the
            # panels below edit the condition / count fields.
            'if': {'condition_type': 'element_exists', 'condition_value': '', 'condition_selector': '', 'then_steps': [], 'else_steps': []},
            'forLoopElements': {'selector': '', 'max_items': 10, 'steps': []},
            'forLoopTimes': {'iterations': 5, 'steps': []},
            'while': {'condition_type': 'element_exists', 'condition_value': '', 'condition_selector': '', 'max_iterations': 10, 'timeout': 60000, 'steps': []}
        }
        return defaults.get(step_type, {})
    
    def import_useragents(self):
        """Import user agents from a text file."""
        try:
            file_path, _ = QFileDialog.getOpenFileName(
                self,
                'Import User Agents',
                '',
                'Text Files (*.txt);;All Files (*)'
            )
            
            if file_path:
                # R24 F4: refuse oversized files (same 5 MB cap as the
                # proxy import) instead of reading an unbounded file
                # into memory on the GUI thread.
                if os.path.getsize(file_path) > 5 * 1024 * 1024:
                    raise ValueError('User agent file is larger than 5 MB.')
                with open(file_path, 'r', encoding='utf-8-sig') as f:
                    useragents = [line.strip() for line in f if line.strip()]
                
                if useragents:
                    self.imported_useragents = useragents
                    self.useragent_file_label.setText(f'{len(useragents)} user agents loaded')
                    self.useragent_file_label.setStyleSheet('color: #15803d; font-weight: bold;')
                    self.log_manager.log(f'✓ Imported {len(useragents)} user agents from {file_path}')
                    QMessageBox.information(self, 'Done', f'Successfully imported {len(useragents)} user agents!')
                else:
                    QMessageBox.warning(self, 'Check input', 'The selected file contains no user agents.\n\nChoose a file with at least one user agent.')
        except Exception as e:
            QMessageBox.critical(self, 'Error', f'Failed to import user agents: {str(e)}\n\nCheck the file and try again.')
            self.log_manager.log(f'Failed to import user agents: {str(e)}', 'ERROR')
    
    def clear_useragents(self):
        """Clear imported user agents."""
        if self.imported_useragents:
            reply = QMessageBox.question(
                self,
                'Confirm Clear',
                f'Clear {len(self.imported_useragents)} imported user agents?',
                QMessageBox.Yes | QMessageBox.No
            )
            
            if reply == QMessageBox.Yes:
                self.imported_useragents = []
                self.useragent_file_label.setText('No file selected')
                self.useragent_file_label.setObjectName('hintLabel')
                self.log_manager.log('✓ Cleared imported user agents')
                QMessageBox.information(self, 'Done', 'User agents cleared successfully!')
        else:
            QMessageBox.information(self, 'Done', 'No user agents to clear.')
    
    def import_cookies(self):
        """Import cookies from a JSON file or a Netscape cookies.txt file.

        The imported cookies are stored in the SHARED list (updated in
        place, never rebound) — the automation worker and every browser
        context read that same list object, so an import applies to
        every browser started after the import, in all modes. Invalid
        or expired entries are skipped with a count, never a crash.
        """
        try:
            file_path, _ = QFileDialog.getOpenFileName(
                self,
                'Import Cookies',
                '',
                'JSON Files (*.json);;Netscape Cookies (*.txt);;All Files (*)'
            )

            if file_path:
                # R24 F4: same 5 MB cap as the proxy import — a huge
                # cookies export must not freeze the GUI with an
                # unbounded read + json.loads.
                if os.path.getsize(file_path) > 5 * 1024 * 1024:
                    raise ValueError('Cookie file is larger than 5 MB.')
                with open(file_path, 'r', encoding='utf-8-sig') as f:
                    raw_text = f.read()

                skipped = 0
                if _looks_like_netscape_cookies(raw_text):
                    raw_cookies, netscape_skipped = parse_netscape_cookies(raw_text)
                    cookies, skipped = normalize_playwright_cookies(raw_cookies)
                    skipped += netscape_skipped
                else:
                    raw_cookies = json.loads(raw_text)
                    cookies, skipped = normalize_playwright_cookies(raw_cookies)

                if cookies:
                    # Update IN PLACE: the worker/browser manager hold a
                    # reference to this same list object, so the new
                    # cookies are visible to every browser started after
                    # this import. Rebinding (self.imported_cookies = ...)
                    # would leave the manager pointing at the old list.
                    self.imported_cookies[:] = cookies
                    domains = _cookie_domains(cookies)
                    self._set_cookies_file_label(
                        f'{len(cookies)} cookies loaded ({len(domains)} domain(s))',
                        loaded=True,
                    )
                    self._cache_imported_cookies()
                    skipped_msg = f' ({skipped} invalid/expired skipped)' if skipped else ''
                    self.log_manager.log(
                        f'✓ Imported {len(cookies)} cookies from {file_path} '
                        f'for {len(domains)} domain(s){skipped_msg} — they '
                        'will be applied to every browser started from now on'
                    )
                    QMessageBox.information(
                        self, 'Done',
                        f'Successfully imported {len(cookies)} cookies '
                        f'for {len(domains)} domain(s){skipped_msg}!\n\n'
                        'They will be applied to every browser the bot '
                        'starts from now on.'
                    )
                else:
                    QMessageBox.warning(self, 'Check input', 'No valid cookies found in selected file.\n\nChoose a file with valid cookies.')
        except json.JSONDecodeError as e:
            QMessageBox.critical(self, 'Check input', f'Invalid JSON format: {str(e)}\n\nFix the file format, then try again.')
            self.log_manager.log(f'Failed to import cookies (invalid JSON): {str(e)}', 'ERROR')
        except Exception as e:
            QMessageBox.critical(self, 'Error', f'Failed to import cookies: {str(e)}\n\nCheck the file and try again.')
            self.log_manager.log(f'Failed to import cookies: {str(e)}', 'ERROR')
    def clear_cookies(self):
        """Clear imported cookies."""
        if self.imported_cookies:
            reply = QMessageBox.question(
                self,
                'Confirm Clear',
                f'Clear {len(self.imported_cookies)} imported cookies?',
                QMessageBox.Yes | QMessageBox.No
            )
            
            if reply == QMessageBox.Yes:
                del self.imported_cookies[:]
                self._set_cookies_file_label('No file selected', loaded=False)
                self._cache_imported_cookies()
                self.log_manager.log('✓ Cleared imported cookies — browsers started from now on will run without them')
                QMessageBox.information(self, 'Done', 'Cookies cleared successfully!')
        else:
            QMessageBox.information(self, 'Info', 'No cookies to clear.')

    def download_cookies(self):
        """Download currently loaded cookies as JSON."""
        if not self.imported_cookies:
            QMessageBox.information(self, 'Warning', 'No cookies available to download.\n\nImport cookies first, then try downloading.')
            return

        try:
            default_name = f'cookies_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
            file_path, _ = QFileDialog.getSaveFileName(
                self,
                'Download Cookies',
                default_name,
                'JSON Files (*.json);;All Files (*)'
            )

            if not file_path:
                return

            # PLAINTEXT BY DESIGN: this is a user-requested export, so the
            # file is plain JSON (unlike the encrypted on-disk cache).
            # Session cookies in it can hijack the imported sessions —
            # store it securely and delete it when done.
            self.log_manager.log(
                'Exported cookies file is plaintext JSON — anyone who can '
                'read it can hijack these sessions. Store it securely and '
                'delete it when done.',
                'WARNING'
            )

            with open(file_path, 'w', encoding='utf-8') as f:
                json.dump(self.imported_cookies, f, indent=2, ensure_ascii=False)

            domains = _cookie_domains(self.imported_cookies)
            self.log_manager.log(
                f'✓ Downloaded {len(self.imported_cookies)} cookies '
                f'for {len(domains)} domain(s) to {file_path}'
            )
            QMessageBox.information(
                self, 'Done',
                f'Cookies downloaded successfully to:\n{file_path}\n\n'
                f'{len(self.imported_cookies)} cookies for {len(domains)} domain(s).\n\n'
                'This file is plaintext — anyone who can read it can hijack '
                'these sessions. Store it securely and delete it when done.'
            )
        except Exception as e:
            QMessageBox.critical(self, 'Error', f'Failed to download cookies: {str(e)}\n\nTry choosing a different location.')
            self.log_manager.log(f'Failed to download cookies: {str(e)}', 'ERROR')

    def _set_cookies_file_label(self, text: str, loaded: bool):
        """Update cookies file label styling."""
        self.cookies_file_label.setText(text)
        if loaded:
            self.cookies_file_label.setStyleSheet('color: #15803d; font-weight: bold;')
        else:
            self.cookies_file_label.setObjectName('hintLabel')

    def _cache_imported_cookies(self):
        """Cache cookies on disk (encrypted) for automatic restore.

        The cache file holds an encrypted blob (security_manager:
        magic b'HXB1' + version byte + Fernet token, keyed by the
        DPAPI-bound master key on Windows - v2; older v1 blobs were
        keyed by HWID + per-install PBKDF2 salt), written with
        owner-only permissions (0o600 on POSIX). If encryption is
        unavailable (security manager missing or cryptography package
        missing) nothing is written - a plaintext cache is never
        created - and False is returned; the cookies stay in memory
        for this session only. An empty cookie list deletes the cache
        file. Returns True when the cache was written (or deleted) as
        requested.
        """
        try:
            if self.imported_cookies:
                payload = json.dumps(
                    self.imported_cookies, ensure_ascii=False
                ).encode('utf-8')
                encrypted = None
                security_manager = getattr(self, 'security_manager', None)
                if security_manager is not None:
                    encrypted = security_manager.encrypt_bytes(payload)
                if encrypted is None:
                    self.log_manager.log(
                        'Cookie cache not written: encryption unavailable '
                        '(security manager or cryptography package missing); '
                        'cookies will not persist across restarts',
                        'WARNING'
                    )
                    return False
                with _COOKIES_CACHE_FILE.open('wb') as f:
                    f.write(encrypted)
                try:
                    os.chmod(_COOKIES_CACHE_FILE, 0o600)
                except (OSError, NotImplementedError):
                    pass
                return True
            elif _COOKIES_CACHE_FILE.exists():
                _COOKIES_CACHE_FILE.unlink()
                return True
            return True
        except Exception as e:
            self.log_manager.log(f'Cookie cache update warning: {str(e)}', 'WARNING')
            return False

    def _load_cached_cookies(self):
        """Load cached cookies from disk if available.

        The cache file holds an encrypted blob (security_manager:
        magic b'HXB1' + version byte + Fernet token). A cache written
        by an older version as plaintext JSON is migrated once: it is
        read, loaded, and immediately re-written encrypted (see
        _cache_imported_cookies), so no plaintext copy remains on
        disk. A v1 blob (HWID + per-install salt) is likewise migrated
        once to the v2 scheme (DPAPI-bound master key) after it
        decrypts. A corrupted, truncated, or undecryptable cache is
        logged as a warning, deleted, and treated as empty - startup
        never crashes on it. If decryption is impossible right now
        (security manager or cryptography package unavailable) the
        file is left in place so a later run can still read it.
        """
        if not _COOKIES_CACHE_FILE.exists():
            return

        def _drop_cache_file() -> None:
            # Full sweep B10: missing_ok only suppresses
            # FileNotFoundError — a permission error or AV/file lock
            # raises OSError, which used to propagate out of __init__
            # into a startup crash. Deleting a bad cache is best-effort.
            try:
                _COOKIES_CACHE_FILE.unlink(missing_ok=True)
            except OSError as exc:
                self.log_manager.log(
                    f'Cached cookies load warning: could not delete the cache file: {exc}',
                    'WARNING',
                )

        try:
            with _COOKIES_CACHE_FILE.open('rb') as f:
                raw = f.read()
        except Exception as e:
            self.imported_cookies[:] = []
            self._set_cookies_file_label('No file selected', loaded=False)
            self.log_manager.log(f'Cached cookies load warning: {str(e)}', 'WARNING')
            return

        if not raw:
            self.imported_cookies[:] = []
            self._set_cookies_file_label('No file selected', loaded=False)
            self.log_manager.log(
                'Cached cookies load warning: cache file is empty; ignoring',
                'WARNING'
            )
            _drop_cache_file()
            return

        legacy_plaintext = False
        if is_encrypted_blob(raw):
            if self.security_manager is not None and CRYPTO_AVAILABLE:
                plaintext = self.security_manager.decrypt_bytes(raw)
                if plaintext is None:
                    # Truncated, corrupted, or encrypted on another
                    # install (v2: the DPAPI master key does not leave
                    # the original user + machine; v1: the HWID +
                    # per-install salt differ): unrecoverable, so drop it.
                    self.imported_cookies[:] = []
                    self._set_cookies_file_label('No file selected', loaded=False)
                    self.log_manager.log(
                        'Cached cookies load warning: encrypted cache could '
                        'not be decrypted (corrupt or from another install); '
                        'ignoring',
                        'WARNING'
                    )
                    _drop_cache_file()
                    return
            else:
                # Cannot decrypt right now; leave the file in place so
                # a later run with the security manager / cryptography
                # available can still read it.
                self.imported_cookies[:] = []
                self._set_cookies_file_label('No file selected', loaded=False)
                self.log_manager.log(
                    'Cached cookies load warning: encrypted cache cannot be '
                    'decrypted (security manager or cryptography package '
                    'unavailable); leaving it in place',
                    'WARNING'
                )
                return
        else:
            # Legacy plaintext JSON cache (pre-encryption): parse it,
            # then migrate it below by re-writing it encrypted.
            legacy_plaintext = True
            plaintext = raw

        try:
            raw_cookies = json.loads(plaintext)
            cookies, skipped = normalize_playwright_cookies(raw_cookies)
        except Exception as e:
            self.imported_cookies[:] = []
            self._set_cookies_file_label('No file selected', loaded=False)
            self.log_manager.log(f'Cached cookies load warning: {str(e)}', 'WARNING')
            _drop_cache_file()
            return

        if cookies:
            self.imported_cookies[:] = cookies
            self._set_cookies_file_label(f'{len(cookies)} cookies loaded (cache)', loaded=True)
            skipped_msg = f' ({skipped} invalid skipped)' if skipped else ''
            self.log_manager.log(f'✓ Loaded {len(cookies)} cached cookies{skipped_msg}')
            if legacy_plaintext:
                # Migrate once: overwrite the plaintext file with the
                # encrypted cache. _cache_imported_cookies() already
                # logs a warning and leaves the file untouched if
                # encryption is unavailable.
                if self._cache_imported_cookies():
                    self.log_manager.log(
                        'Migrated legacy plaintext cookie cache to encrypted format'
                    )
            elif self.security_manager is not None and CRYPTO_AVAILABLE and is_encrypted_blob(raw):
                # Round 26 (G1): migrate a v1 blob (HWID + per-install
                # salt) to the v2 scheme (DPAPI-bound master key) once.
                # migrate_blob() returns the blob unchanged when it is
                # already v2 or cannot be upgraded, and None when it
                # cannot be re-encrypted (e.g. DPAPI unavailable) - the
                # original v1 blob is kept in that case, so no data is
                # lost.
                migrated = self.security_manager.migrate_blob(raw)
                if migrated is not None and migrated != raw:
                    try:
                        with _COOKIES_CACHE_FILE.open('wb') as f:
                            f.write(migrated)
                        try:
                            os.chmod(_COOKIES_CACHE_FILE, 0o600)
                        except (OSError, NotImplementedError):
                            pass
                        self.log_manager.log(
                            'Migrated cookie cache to the device-bound (DPAPI) encryption scheme'
                        )
                    except Exception as e:
                        self.log_manager.log(
                            f'Cookie cache migration warning: {str(e)}',
                            'WARNING'
                        )
        else:
            self.imported_cookies[:] = []
            self._set_cookies_file_label('No file selected', loaded=False)
            _drop_cache_file()
    
    # ========================================================================
    # AD SELECTORS HELPERS
    # ========================================================================

    def _load_ad_selectors_settings(self) -> List[Dict[str, Any]]:
        """Load ad selector list from bot_settings.json, or return the factory default."""
        try:
            if _BOT_SETTINGS_FILE.exists():
                with open(_BOT_SETTINGS_FILE, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                stored = data.get('ad_selectors')
                if isinstance(stored, list) and stored:
                    # Validate each entry
                    validated = [
                        {'selector': str(e['selector']), 'enabled': bool(e.get('enabled', True))}
                        for e in stored
                        if isinstance(e, dict) and 'selector' in e
                    ]
                    if validated:
                        return validated
        except Exception:
            pass
        return [dict(e) for e in AD_SELECTORS]

    def _save_ad_selectors_settings(self):
        """Persist the current ad selector list (with checked state) to bot_settings.json."""
        try:
            # Load existing settings so we don't overwrite unrelated keys
            existing: Dict[str, Any] = {}
            if _BOT_SETTINGS_FILE.exists():
                try:
                    with open(_BOT_SETTINGS_FILE, 'r', encoding='utf-8') as fh:
                        existing = json.load(fh)
                except Exception:
                    pass
            existing['ad_selectors'] = self._get_ad_selector_data_from_widget()
            with open(_BOT_SETTINGS_FILE, 'w', encoding='utf-8') as fh:
                json.dump(existing, fh, indent=2)
        except Exception as e:
            self.log_manager.log(f'Could not save ad selector settings: {e}', 'WARNING')

    def _load_grid_view_setting(self) -> bool:
        """Load the saved Grid View preference, defaulting to on.

        Reuses bot_settings.json like the ad-selector settings; a missing
        or unreadable file falls back to ENABLE_SMART_TILING_DEFAULT so
        existing behaviour is unchanged.
        """
        try:
            if _BOT_SETTINGS_FILE.exists():
                with open(_BOT_SETTINGS_FILE, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                stored = data.get('grid_view')
                if isinstance(stored, bool):
                    return stored
        except Exception:
            pass
        return ENABLE_SMART_TILING_DEFAULT

    def _save_grid_view_setting(self, _checked: bool = False) -> None:
        """Persist the Grid View checkbox state to bot_settings.json."""
        try:
            existing: Dict[str, Any] = {}
            if _BOT_SETTINGS_FILE.exists():
                try:
                    with open(_BOT_SETTINGS_FILE, 'r', encoding='utf-8') as fh:
                        existing = json.load(fh)
                except Exception:
                    pass
            existing['grid_view'] = bool(self.grid_view_check.isChecked())
            with open(_BOT_SETTINGS_FILE, 'w', encoding='utf-8') as fh:
                json.dump(existing, fh, indent=2)
        except Exception as e:
            self.log_manager.log(f'Could not save Grid View setting: {e}', 'WARNING')

    def _load_zoom_level_setting(self) -> int:
        """Load the saved Zoom out level, defaulting to 25%.

        Same bot_settings.json pattern as the Grid View setting; a
        missing, unreadable, or out-of-range value falls back to
        ZOOM_OUT_PERCENT_DEFAULT so existing behaviour is unchanged.
        """
        try:
            if _BOT_SETTINGS_FILE.exists():
                with open(_BOT_SETTINGS_FILE, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                stored = data.get('zoom_out_percent')
                if isinstance(stored, int) and stored in ZOOM_LEVELS:
                    return stored
        except Exception:
            pass
        return ZOOM_OUT_PERCENT_DEFAULT

    def _save_zoom_level_setting(self, _index: int = 0) -> None:
        """Persist the Zoom out level combo selection to bot_settings.json."""
        try:
            existing: Dict[str, Any] = {}
            if _BOT_SETTINGS_FILE.exists():
                try:
                    with open(_BOT_SETTINGS_FILE, 'r', encoding='utf-8') as fh:
                        existing = json.load(fh)
                except Exception:
                    pass
            existing['zoom_out_percent'] = int(self.zoom_level_combo.currentData())
            with open(_BOT_SETTINGS_FILE, 'w', encoding='utf-8') as fh:
                json.dump(existing, fh, indent=2)
        except Exception as e:
            self.log_manager.log(f'Could not save Zoom out level setting: {e}', 'WARNING')

    # ========================================================================
    # DEVICE / ENGINE / CUSTOM-EXECUTABLE SETTINGS HELPERS
    # ========================================================================

    def _save_bot_setting(self, key: str, value: Any) -> None:
        """Write one key into bot_settings.json, keeping the other keys."""
        try:
            existing: Dict[str, Any] = {}
            if _BOT_SETTINGS_FILE.exists():
                try:
                    with open(_BOT_SETTINGS_FILE, 'r', encoding='utf-8') as fh:
                        existing = json.load(fh)
                except Exception:
                    pass
            existing[key] = value
            with open(_BOT_SETTINGS_FILE, 'w', encoding='utf-8') as fh:
                json.dump(existing, fh, indent=2)
        except Exception as e:
            log_manager = getattr(self, 'log_manager', None)
            if log_manager is not None:
                log_manager.log(f'Could not save {key} setting: {e}', 'WARNING')

    def _load_bot_setting(self, key: str, default: Any) -> Any:
        """Read one key from bot_settings.json, or the default."""
        try:
            if _BOT_SETTINGS_FILE.exists():
                with open(_BOT_SETTINGS_FILE, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                if key in data:
                    return data[key]
        except Exception:
            pass
        return default

    def _load_device_selection(self) -> List[str]:
        """Saved device selection, defaulting to Desktop only.

        Validated against the three known devices; an empty or invalid
        stored value falls back to ['desktop'] so at least one device
        is always selected.
        """
        stored = self._load_bot_setting('devices', ['desktop'])
        if isinstance(stored, list):
            selected = [str(item) for item in stored
                        if str(item) in ('desktop', 'android', 'tablet')]
            if selected:
                return selected
        return ['desktop']

    def _save_device_selection(self) -> None:
        self._save_bot_setting('devices', self._selected_devices())

    def _on_device_check_toggled(self, _checked: bool = False) -> None:
        """Keep at least one device selected, then persist the choice."""
        checks = (self.device_desktop_check, self.device_android_check,
                  self.device_tablet_check)
        if not any(check.isChecked() for check in checks):
            # The user just unchecked the last one — put it back.
            sender = self.sender()
            if sender is not None and hasattr(sender, 'setChecked'):
                sender.setChecked(True)
                return
        self._save_device_selection()

    def _selected_devices(self) -> List[str]:
        """Currently checked devices, in Desktop/Android/Tablet order."""
        selected = [
            key for key, check in [
                ('desktop', self.device_desktop_check),
                ('android', self.device_android_check),
                ('tablet', self.device_tablet_check),
            ] if check.isChecked()
        ]
        return selected or ['desktop']

    def _load_engine_selection(self) -> List[str]:
        """Saved engine selection, defaulting to Chromium only."""
        stored = self._load_bot_setting('selected_browser_engines', ['Chromium'])
        if isinstance(stored, list):
            selected = [str(item) for item in stored
                        if str(item) in ('Chromium', 'Firefox', 'Orbita')]
            if selected:
                return selected
        return ['Chromium']

    def _save_engine_selection(self, _checked: bool = False) -> None:
        selected = [
            name for name, check in [
                ('Chromium', self.engine_chromium_check),
                ('Firefox', self.engine_firefox_check),
                ('Orbita', self.engine_orbita_check),
            ] if check.isChecked()
        ]
        self._save_bot_setting('selected_browser_engines', selected or ['Chromium'])

    def _get_ad_selector_data_from_widget(self) -> List[Dict[str, Any]]:
        """Read current selector list + checked state from the QListWidget."""
        result = []
        for i in range(self.ad_selectors_list.count()):
            item = self.ad_selectors_list.item(i)
            result.append({
                'selector': item.text(),
                'enabled': item.checkState() == Qt.Checked,
            })
        return result

    # ── Button slots for Ad Selectors ──────────────────────────────────────

    def _ad_selector_add(self):
        """Open an input dialog, add a new selector (checked by default)."""
        from PySide6.QtWidgets import QInputDialog
        text, ok = QInputDialog.getText(
            self, 'Add Ad Selector', 'Enter CSS selector:',
        )
        if not ok:
            return
        selector = text.strip()
        if not selector:
            return
        # L7: validate the selector before accepting it — an invalid
        # selector would raise on every later scan. No browser page
        # exists at Add time, so this is a structural check only.
        if not _is_valid_css_selector(selector):
            QMessageBox.warning(
                self, 'Invalid selector',
                'That CSS selector looks invalid (unbalanced brackets, '
                'parens or quotes).\n\nIt was not added — fix it and try again.'
            )
            return
        # Check for duplicates
        for i in range(self.ad_selectors_list.count()):
            if self.ad_selectors_list.item(i).text() == selector:
                QMessageBox.information(self, 'Check input', 'This selector already exists.\n\nUse a different selector or edit the existing one.')
                return
        item = QListWidgetItem(selector)
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
        item.setCheckState(Qt.Checked)
        self.ad_selectors_list.addItem(item)
        self._save_ad_selectors_settings()

    def _ad_selector_remove(self):
        """Remove currently selected items (no-op if nothing selected)."""
        selected = self.ad_selectors_list.selectedItems()
        for item in selected:
            self.ad_selectors_list.takeItem(self.ad_selectors_list.row(item))
        if selected:
            self._save_ad_selectors_settings()

    def _ad_selector_toggle_all(self):
        """If not all checked → check all.  If all checked → uncheck all."""
        count = self.ad_selectors_list.count()
        if count == 0:
            return
        all_checked = all(
            self.ad_selectors_list.item(i).checkState() == Qt.Checked
            for i in range(count)
        )
        new_state = Qt.Unchecked if all_checked else Qt.Checked
        for i in range(count):
            self.ad_selectors_list.item(i).setCheckState(new_state)
        self._save_ad_selectors_settings()

    # ========================================================================

    def closeEvent(self, event):
        """Handle application close."""
        self._save_ad_selectors_settings()
        # Full sweep B12: never destroy a running QThread — quit + wait
        # the browser-setup thread before teardown so closing the window
        # mid-check exits cleanly instead of aborting with
        # "QThread: Destroyed while thread is still running". Harmless
        # if the close is then cancelled: Retry can restart the check.
        browser_thread = getattr(self, '_browser_thread', None)
        if browser_thread is not None:
            try:
                if isValid(browser_thread) and browser_thread.isRunning():
                    browser_thread.quit()
                    if not browser_thread.wait(5000):
                        # Quick fix: quit() alone cannot stop a hung
                        # probe thread, and a still-running QThread
                        # destroyed at exit aborts with "QThread:
                        # Destroyed while thread is still running".
                        # Terminate it — Retry can restart the check.
                        browser_thread.terminate()
                        browser_thread.wait(5000)
            except RuntimeError:
                pass
        if self.automation_worker and self.automation_worker.running:
            reply = QMessageBox.question(
                self, 'Confirm Exit',
                'Automation is running. Are you sure you want to exit?',
                QMessageBox.Yes | QMessageBox.No
            )
            
            if reply == QMessageBox.Yes:
                self.stop_automation()
                # Only exit once the worker thread has actually finished
                # (P3-1): exiting immediately orphaned Playwright/Chromium
                # processes. If it does not stop in time, stay open.
                if self.automation_thread is not None:
                    self.automation_thread.quit()
                    if not self.automation_thread.wait(5000):
                        self.statusBar().showMessage(
                            'Automation did not stop within 5 seconds — close '
                            'cancelled. Press Stop and try again.',
                            10000,
                        )
                        event.ignore()
                        return
                self._shutdown_download_workers()
                event.accept()
            else:
                event.ignore()
        else:
            # Round 23: exiting with no run active used to leave
            # orphans behind (killed only at the next startup). Sweep
            # the bot-profile leftovers now so the next launch is
            # clean. Bot-profile processes only; the user's own Chrome
            # is never matched. Best-effort, never raises.
            try:
                BrowserManager.close_orphaned_browsers()
            except Exception:
                pass
            self._shutdown_download_workers()
            event.accept()



# ============================================================================
# MAIN ENTRY POINT
# ============================================================================

def main():
    """Main application entry point."""
    # UTF-8 first: Windows defaults stdout/stderr to cp1252, which
    # cannot encode the emoji in log messages (see
    # _configure_utf8_output). Must run before any logging setup.
    _configure_utf8_output()
    configure_browser_environment()
    base_dir = app_data_path()
    configure_startup_logging(base_dir)
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(resource_path('assets', 'humanex_bot_v5.ico'))))
    instance_lock = SingleInstance()
    if not instance_lock.acquire():
        logging.info("startup_lock_acquired=false")
        QMessageBox.warning(
            None,
            "Warning",
            "HumanexBot is already running.\n\nOnly one HumanexBot window can run at a time.",
        )
        return
    app.aboutToQuit.connect(instance_lock.release)
    # Round 17: close browsers orphaned by a previous run BEFORE
    # anything user-facing appears. Round 14 placed this after the
    # license dialog, so orphans stayed visible for the whole dialog
    # lifetime — seconds with a saved key, indefinitely without one —
    # and looked like the new process had opened Chromes before the
    # GUI. Best-effort, never raises; the user's own Chrome is never
    # touched (the killer only matches the bot's own profiles folder
    # in the command line). The count is captured here; the status-bar
    # message after AppGUI() is built still uses it.
    orphaned = 0
    orphan_error = ""
    orphan_uninspectable = 0
    try:
        orphan_detail = BrowserManager.close_orphaned_browsers_detailed()
        orphaned = int(orphan_detail["killed"])
        orphan_error = str(orphan_detail.get("error") or "")
        orphan_uninspectable = int(orphan_detail.get("uninspectable") or 0)
    except Exception:
        orphaned = 0
        orphan_error = "cleanup raised"
    logging.info("startup_lock_acquired=true")
    logging.info("startup_orphan_cleanup_closed=%d", orphaned)
    if orphan_error:
        # The old code logged closed=0 here too, so a failed cleanup
        # was indistinguishable from "no orphans" — and a missed
        # orphan then sat next to the GUI looking like Chrome had
        # just opened at startup. Say so plainly instead.
        logging.info("startup_orphan_cleanup_error=%s", orphan_error)
    if orphan_uninspectable:
        logging.info(
            "startup_orphan_cleanup_uninspectable=%d "
            "(chrome/firefox processes whose command line could not be read — left alone, never killed blind)",
            orphan_uninspectable,
        )
    # Round 23: Stop-Process is fire-and-forget — the killed windows
    # take ~0.5–2 s to die, and the GUI used to appear while they were
    # still on screen (looked like Chrome opening before the GUI).
    # Always verify the desktop is actually clear before showing
    # anything: the old code only waited when the kill count parsed
    # above zero, so a miscounted kill left a dying window visible.
    # 5 s max — a Chromium with many child processes can take longer
    # than 3 s to exit.
    try:
        still_there = BrowserManager.wait_for_orphans_gone_sync(timeout=5.0)
    except Exception:
        still_there = 0
    if still_there:
        logging.info("startup_orphan_cleanup_wait_remaining=%d", still_there)
    # Proof for the terminal: no code path between here and app.exec()
    # launches a browser — only the Start/Stop buttons do (see
    # start_automation / stop_automation). If a Chrome window is
    # visible next to the GUI, it is a leftover the cleanup above
    # could not kill (see the counts above), not a fresh launch.
    # The lifecycle guard enforces this structurally too:
    # BrowserManager.create_context refuses to open a window unless a
    # run is active (APP_LIFECYCLE.browser_launch_allowed()).
    logging.info("startup_no_browser_launched=true")
    logging.info("startup_lifecycle_guard=armed (browser launch requires an active run)")

    # Authorization is the first user-facing gate. No browser check,
    # dashboard construction, or automation object is created before it.
    activation = ActivationDialog(
        logo_path=resource_path('assets', 'humanex_bot_v5.svg'),
        icon_path=resource_path('assets', 'humanex_bot_v5.ico'),
        license_config_path=app_data_path("license_config.json"),
    )
    if activation.exec() != QDialog.DialogCode.Accepted:
        logging.info("startup_result=activation_not_authorized")
        instance_lock.release()
        return
    logging.info("startup_result=activation_authorized")
    # Log startup success only once activation actually succeeded (P3-22):
    # previously this ran before the dialog result, so a rejected
    # activation was still logged as a successful startup.
    log_startup_status(True, True)

    # Set application style
    app.setStyle('Fusion')
    
    # One consistent premium LIGHT palette (P3-6). The old palette was dark
    # (Window #050805, white text) while every stylesheet uses light
    # backgrounds, so plain labels rendered white-on-light and unreadable.
    # Light window #f8fafc, dark text #1f2937, single teal accent #0f766e —
    # the same accent the main-window stylesheet now uses.
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(248, 250, 252))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(31, 41, 55))
    palette.setColor(QPalette.ColorRole.Base, QColor(255, 255, 255))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(241, 245, 249))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(255, 255, 255))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(26, 29, 33))
    palette.setColor(QPalette.ColorRole.Text, QColor(26, 29, 33))
    palette.setColor(QPalette.ColorRole.Button, QColor(255, 255, 255))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(26, 29, 33))
    palette.setColor(QPalette.ColorRole.BrightText, QColor(185, 28, 28))
    palette.setColor(QPalette.ColorRole.Link, QColor(15, 118, 110))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(15, 118, 110))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    app.setPalette(palette)
    
    # Create and show main window
    window = AppGUI(
        license_expires_at=getattr(activation, 'verified_expires_at', None)
    )
    window.show()
    # §9 status lines: the GUI log the user sees starts here, so
    # startup is visible in the Logs tab as well as the log file.
    window.log_manager.log('Application initialized')
    window.log_manager.log('GUI ready')
    if orphaned:
        window.statusBar().showMessage(
            f"✓ Closed {orphaned} leftover browser process(es) from a previous "
            "run. Checking required browser components. You can continue "
            "configuring the bot."
        )
    else:
        window.statusBar().showMessage(
            "Checking required browser components. You can continue configuring the bot."
        )
    window.start_btn.setEnabled(False)
    window.start_btn.setToolTip(
        'Browser components are missing. Download them from the "Downloads" '
        "section in the sidebar."
    )

    browser_thread = QThread(window)
    browser_worker = _BrowserSetupWorker()
    browser_worker.moveToThread(browser_thread)
    browser_thread.started.connect(browser_worker.run)

    browser_worker.status.connect(window.handle_browser_status)
    browser_worker.finished.connect(window.handle_browser_setup)
    browser_worker.finished.connect(browser_thread.quit)
    browser_worker.finished.connect(browser_worker.deleteLater)
    browser_thread.finished.connect(browser_thread.deleteLater)
    window._browser_thread = browser_thread
    window._browser_worker = browser_worker
    browser_thread.start()
    # Full sweep B3: if the check hangs (Playwright spawn has no
    # timeout), the watchdog reveals Retry after 60 s instead of
    # leaving Start disabled forever.
    window._start_browser_setup_watchdog()

    sys.exit(app.exec())


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        details = traceback.format_exc()
        print("\nApplication failed to start. Full error details:\n")
        print(details)
        # Full sweep B9: the frozen build is built with console=False,
        # so there is no console to review — show the real error in
        # the dialog and save the full traceback to a file instead of
        # the fixed text + (usually wrong) Python-version hint.
        crash_note = ""
        try:
            crash_log = app_data_path("startup-crash.log")
            crash_log.write_text(details, encoding="utf-8")
            crash_note = f"\n\nFull details were saved to:\n{crash_log}"
        except Exception:
            pass
        error_text = str(exc) or type(exc).__name__
        shown = False
        try:
            temp_app = QApplication.instance()
            owns_temp_app = False
            if temp_app is None:
                temp_app = QApplication(sys.argv)
                owns_temp_app = True
            crash_msg = QMessageBox()
            crash_msg.setIcon(QMessageBox.Critical)
            crash_msg.setWindowTitle('Startup Error')
            crash_msg.setText('The application failed to start.')
            crash_msg.setInformativeText(f"{error_text}{crash_note}")
            crash_msg.setStandardButtons(QMessageBox.Ok)
            crash_msg.exec()
            if owns_temp_app:
                temp_app.quit()
            shown = True
        except Exception:
            pass
        if not shown:
            # Qt itself is unavailable (e.g. the PySide6 import failed,
            # so QApplication does not even exist): fall back to a
            # native message box so the user still sees the error.
            try:
                if os.name == "nt":
                    import ctypes

                    ctypes.windll.user32.MessageBoxW(
                        None,
                        f"The application failed to start.\n\n{error_text}{crash_note}",
                        "Startup Error",
                        0x10,  # MB_ICONERROR
                    )
            except Exception:
                pass
        sys.exit(1)