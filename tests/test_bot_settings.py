"""Mocked functional tests for bot_settings.json durability (BUG-3).

Master-repair audit P11: ``_save_bot_setting`` wrote bot_settings.json
with a direct ``open(..., 'w')`` + ``json.dump`` (a crash mid-write left a
truncated file), and ``_load_bot_setting`` swallowed every read error with
a bare ``pass`` — so the next launch silently lost ALL persisted settings
(devices, engines, proxy format/mode, fingerprint, target URLs, ad
selectors) with no warning, no backup, no recovery.

The fix: atomic writes (temp file in the same directory + ``os.replace``,
same pattern as ``ProfileStore._save``) and corrupt-file quarantine
(``bot_settings.json.corrupt-<timestamp>`` + WARNING log, never a silent
drop), shared by all four read/write pairs on the file (generic settings,
ad selectors, grid view, zoom level).

Run with plain Python — no pytest, no Qt, no Playwright, no network:

    python3 tests/test_bot_settings.py

from the repository root. Exit 0 = all checks pass.

Method: the REAL methods are extracted from humanexbot_v5.py with ``ast``
(parse-only — the app is never imported) and executed in a namespace with
a fake ``_BOT_SETTINGS_FILE`` pointing at a temp dir, a fake log manager,
and fake widgets. Synthetic data only — no real proxies, credentials, or
browsers.
"""

import ast
import json
import logging
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_SRC = (REPO_ROOT / "humanexbot_v5.py").read_text(encoding="utf-8")

FAILURES = []


def check(name, condition, detail=""):
    """Record one check; print PASS/FAIL immediately."""
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


def extract_methods(source, class_name, method_names):
    """Return {name: source} for methods of one class."""
    tree = ast.parse(source)
    found = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name in method_names:
                        found[item.name] = ast.get_source_segment(source, item)
    missing = set(method_names) - set(found)
    if missing:
        raise AssertionError(f"methods {missing} not found in {class_name}")
    return found


def extract_constant(source, name):
    """Return the literal value of a module-level constant."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) \
                and node.target.id == name and node.value is not None:
            return ast.literal_eval(node.value)
    raise AssertionError(f"constant {name} not found")


AD_SELECTORS = extract_constant(MAIN_SRC, "AD_SELECTORS")
ENABLE_SMART_TILING_DEFAULT = extract_constant(MAIN_SRC, "ENABLE_SMART_TILING_DEFAULT")
ZOOM_OUT_PERCENT_DEFAULT = extract_constant(MAIN_SRC, "ZOOM_OUT_PERCENT_DEFAULT")
ZOOM_LEVELS = extract_constant(MAIN_SRC, "ZOOM_LEVELS")

METHOD_NAMES = [
    "_read_bot_settings",
    "_write_bot_settings",
    "_quarantine_bot_settings",
    "_save_bot_setting",
    "_load_bot_setting",
    "_load_ad_selectors_settings",
    "_save_ad_selectors_settings",
    "_load_grid_view_setting",
    "_save_grid_view_setting",
    "_load_zoom_level_setting",
    "_save_zoom_level_setting",
]
METHOD_SRC = extract_methods(MAIN_SRC, "AppGUI", METHOD_NAMES)


class FakeLogManager:
    """Records (message, level) pairs instead of touching Qt."""

    def __init__(self):
        self.records = []

    def log(self, message, level="INFO"):
        self.records.append((message, level))

    def warnings(self):
        return [m for m, level in self.records if level == "WARNING"]


class FakeCheck:
    def __init__(self, checked):
        self._checked = checked

    def isChecked(self):
        return self._checked


class FakeCombo:
    def __init__(self, data):
        self._data = data

    def currentData(self):
        return self._data


def make_holder(settings_path):
    """A minimal AppGUI stand-in with the REAL settings methods attached."""
    ns = {
        "_BOT_SETTINGS_FILE": Path(settings_path),
        "json": json,
        "os": os,
        "Path": Path,
        "datetime": datetime,
        "logging": logging,
        "Any": Any,
        "Dict": Dict,
        "List": List,
        "AD_SELECTORS": AD_SELECTORS,
        "ENABLE_SMART_TILING_DEFAULT": ENABLE_SMART_TILING_DEFAULT,
        "ZOOM_OUT_PERCENT_DEFAULT": ZOOM_OUT_PERCENT_DEFAULT,
        "ZOOM_LEVELS": ZOOM_LEVELS,
    }
    exec("\n\n".join(METHOD_SRC[name] for name in METHOD_NAMES), ns)  # noqa: S102 - test-only, extracted real code

    class Holder:
        pass

    for name in METHOD_NAMES:
        setattr(Holder, name, ns[name])
    holder = Holder()
    holder.log_manager = FakeLogManager()
    holder._ad_selector_data = [{"selector": "[id*='banner']", "enabled": True}]
    holder._get_ad_selector_data_from_widget = lambda: holder._ad_selector_data
    holder.grid_view_check = FakeCheck(True)
    holder.zoom_level_combo = FakeCombo(50)
    return holder


def fresh_dir():
    return Path(tempfile.mkdtemp(prefix="hxb-settings-test-"))


def quarantines(root):
    return sorted((root).glob("bot_settings.json.corrupt-*"))


# ---------------------------------------------------------------------------
# 1. Normal save / load round-trip
# ---------------------------------------------------------------------------
root = fresh_dir()
holder = make_holder(root / "bot_settings.json")

check("missing file: load returns default, no warning, no file created",
      holder._load_bot_setting("devices", ["desktop"]) == ["desktop"]
      and holder.log_manager.records == []
      and not (root / "bot_settings.json").exists())

holder._save_bot_setting("devices", ["desktop", "mobile"])
check("save creates a valid JSON file with the key",
      (root / "bot_settings.json").is_file()
      and json.loads((root / "bot_settings.json").read_text(encoding="utf-8"))
      == {"devices": ["desktop", "mobile"]})
check("no temp file left behind after a successful save",
      not (root / "bot_settings.json.tmp").exists())
check("load returns the saved value",
      holder._load_bot_setting("devices", ["desktop"]) == ["desktop", "mobile"])
check("load of a missing key returns the default",
      holder._load_bot_setting("proxy_mode", "rotating") == "rotating")

holder._save_bot_setting("proxy_mode", "sticky")
check("second save keeps the first key (read-modify-write)",
      json.loads((root / "bot_settings.json").read_text(encoding="utf-8"))
      == {"devices": ["desktop", "mobile"], "proxy_mode": "sticky"})
holder._save_bot_setting("devices", ["tablet"])
check("save overwrites an existing key",
      holder._load_bot_setting("devices", []) == ["tablet"]
      and holder._load_bot_setting("proxy_mode", "") == "sticky")

# Cross-helper preservation: a key saved by another helper survives a
# generic save, and vice versa.
holder._save_grid_view_setting()
check("grid-view save preserves generic keys",
      json.loads((root / "bot_settings.json").read_text(encoding="utf-8"))
      == {"devices": ["tablet"], "proxy_mode": "sticky", "grid_view": True})
holder._save_bot_setting("proxy_mode", "rotating")
check("generic save preserves the grid-view key",
      holder._load_grid_view_setting() is True)

# ---------------------------------------------------------------------------
# 2. Corrupt file: quarantine + defaults + WARNING (never silent loss)
# ---------------------------------------------------------------------------
root = fresh_dir()
holder = make_holder(root / "bot_settings.json")
corrupt_bytes = b"{not json!!!"
(root / "bot_settings.json").write_bytes(corrupt_bytes)

check("corrupt file: load returns the default",
      holder._load_bot_setting("devices", ["desktop"]) == ["desktop"])
check("corrupt file: original path is gone, one quarantine file exists",
      not (root / "bot_settings.json").exists()
      and len(quarantines(root)) == 1,
      str([p.name for p in quarantines(root)]))
check("corrupt file: quarantine preserves the original bytes",
      quarantines(root) and quarantines(root)[0].read_bytes() == corrupt_bytes)
check("corrupt file: a WARNING was logged naming the quarantine",
      len(holder.log_manager.warnings()) == 1
      and "quarantin" in holder.log_manager.warnings()[0].lower()
      and "corrupt" in holder.log_manager.warnings()[0].lower(),
      str(holder.log_manager.records))

check("second load after quarantine: default again, no second warning",
      holder._load_bot_setting("devices", ["desktop"]) == ["desktop"]
      and len(holder.log_manager.warnings()) == 1)

# A corrupt file must not be silently discarded by a save either: the old
# bytes land in quarantine and the new file holds only the new key.
(root / "bot_settings.json").write_bytes(b'{"devices": ["desk')
holder._save_bot_setting("proxy_mode", "sticky")
check("corrupt file + save: old bytes quarantined, new file has only the new key",
      len(quarantines(root)) == 2
      and quarantines(root)[1].read_bytes() == b'{"devices": ["desk'
      and json.loads((root / "bot_settings.json").read_text(encoding="utf-8"))
      == {"proxy_mode": "sticky"})
check("corrupt file + save: warning logged for the save-path quarantine",
      len(holder.log_manager.warnings()) == 2)

# Two quarantines in the same second must not overwrite each other.
root = fresh_dir()
holder = make_holder(root / "bot_settings.json")
(root / "bot_settings.json").write_bytes(b"junk-1")
holder._load_bot_setting("devices", [])
(root / "bot_settings.json").write_bytes(b"junk-2")
holder._load_bot_setting("devices", [])
check("two corrupt reads: two distinct quarantine files, both bytes kept",
      len(quarantines(root)) == 2
      and {p.read_bytes() for p in quarantines(root)} == {b"junk-1", b"junk-2"},
      str([p.name for p in quarantines(root)]))

# Valid JSON that is not an object, and an empty file, are corrupt too.
for bad_content in (b"[1, 2, 3]", b"", b'"just a string"'):
    root = fresh_dir()
    holder = make_holder(root / "bot_settings.json")
    (root / "bot_settings.json").write_bytes(bad_content)
    check(f"non-object JSON {bad_content!r}: quarantined + default returned",
          holder._load_bot_setting("devices", ["desktop"]) == ["desktop"]
          and len(quarantines(root)) == 1
          and len(holder.log_manager.warnings()) == 1)

# ---------------------------------------------------------------------------
# 3. The other three pairs on the same file
# ---------------------------------------------------------------------------
root = fresh_dir()
holder = make_holder(root / "bot_settings.json")

holder._save_ad_selectors_settings()
check("ad selectors round-trip through the shared helpers",
      holder._load_ad_selectors_settings() == holder._ad_selector_data)
holder._save_zoom_level_setting()
check("zoom level round-trip (50 saved, 50 loaded)",
      holder._load_zoom_level_setting() == 50)
holder.grid_view_check = FakeCheck(False)
holder._save_grid_view_setting()
check("grid view round-trip (False saved, False loaded)",
      holder._load_grid_view_setting() is False)
check("all three helpers share one file, keys preserved together",
      json.loads((root / "bot_settings.json").read_text(encoding="utf-8"))
      == {"ad_selectors": holder._ad_selector_data,
          "zoom_out_percent": 50, "grid_view": False})

(root / "bot_settings.json").write_bytes(b"{broken")
check("corrupt file: ad selectors fall back to the factory default",
      holder._load_ad_selectors_settings() == [dict(e) for e in AD_SELECTORS]
      and len(quarantines(root)) == 1)
check("corrupt file: grid view falls back to its default",
      holder._load_grid_view_setting() == ENABLE_SMART_TILING_DEFAULT)
check("corrupt file: zoom falls back to its default",
      holder._load_zoom_level_setting() == ZOOM_OUT_PERCENT_DEFAULT)

# ---------------------------------------------------------------------------
# 4. Static guarantees on the real source
# ---------------------------------------------------------------------------
check("no direct open(_BOT_SETTINGS_FILE, 'w') remains anywhere",
      "open(_BOT_SETTINGS_FILE, 'w')" not in MAIN_SRC)
write_src = METHOD_SRC["_write_bot_settings"]
check("atomic writer uses a same-directory temp file + os.replace",
      ".tmp" in write_src and "os.replace(tmp_path, settings_path)" in write_src)
for loader in ("_load_bot_setting", "_load_ad_selectors_settings",
               "_load_grid_view_setting", "_load_zoom_level_setting"):
    check(f"{loader} reads through the shared quarantining reader",
          "_read_bot_settings()" in METHOD_SRC[loader])
for saver in ("_save_bot_setting", "_save_ad_selectors_settings",
              "_save_grid_view_setting", "_save_zoom_level_setting"):
    check(f"{saver} writes through the shared atomic writer",
          "_write_bot_settings(existing)" in METHOD_SRC[saver])


def is_swallow(handler):
    return len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass)


swallow_free = True
for name in METHOD_NAMES:
    tree = ast.parse(METHOD_SRC[name])
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and is_swallow(node):
            # Only the documented "no saved settings yet" case may pass.
            if ast.unparse(node.type) != "FileNotFoundError":
                swallow_free = False
check("no silent except-pass remains in the settings helpers "
      "(except the documented missing-file case)",
      swallow_free)

# ---------------------------------------------------------------------------
# 5. Warning still reaches the log when no log_manager exists (stdlib fallback)
# ---------------------------------------------------------------------------
root = fresh_dir()
holder = make_holder(root / "bot_settings.json")
(root / "bot_settings.json").write_bytes(b"{broken")
del holder.log_manager

captured = []


class ListHandler(logging.Handler):
    def emit(self, record):
        captured.append(record)


handler = ListHandler(level=logging.WARNING)
logging.getLogger().addHandler(handler)
try:
    result = holder._load_bot_setting("devices", ["desktop"])
finally:
    logging.getLogger().removeHandler(handler)
check("no log_manager: corrupt load still quarantines + logs via stdlib logging",
      result == ["desktop"]
      and len(quarantines(root)) == 1
      and any("quarantin" in r.getMessage().lower() for r in captured
              if r.levelno >= logging.WARNING))

print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
    sys.exit(1)
print("All bot-settings checks passed.")
