"""Persistent multi-profile management for HumanexBot (Orbita W2).

A *profile* is a named, persistent browser identity: its own
``user_data_dir`` (cookies, local storage, session data and cache survive
restarts), its own proxy, browser settings, locale, timezone, screen
resolution and user agent. Profiles today are fresh temp dirs created per
``BrowserManager.create_context`` call; this module adds the persistent
layer on top without changing that default path.

Layout (all under the app-data folder, next to ``bot_settings.json``)::

    <app-data>/browser_profiles.json   the store (this module)
    <app-data>/profiles/<slug>-<id8>/  one persistent user-data dir per profile
    <app-data>/profiles/profile_XXXX/  the pre-existing temp dirs (unchanged)

The profile record is the agreed cross-workstream interface (see
``COORDINATION.md``)::

    {
        "version": 1,
        "id": "<uuid4 hex>",
        "name": "Work US",
        "user_data_dir": "<absolute path under <app-data>/profiles>",
        "proxy": None | <ProxyManager entry, exactly as parse_proxy_list
                       returns: {"server", "username"?, "password"?,
                       "detected_scheme"?}>,
        "browser_settings": {"engine": "Chromium", "platform": "desktop"},
        "locale": "en-US",
        "timezone": "America/New_York" | "",
        "resolution": {"width": 1920, "height": 1080} | None,
        "user_agent": "" | "<full UA string>",
        "metadata": {"created": iso, "updated": iso, "last_used": iso | None},
    }

Unknown top-level keys are preserved on import (forward compatibility for
W3/W4 fields), but ``id`` and ``user_data_dir`` are always reassigned on
import — an imported file must never dictate where on disk a profile
lives, or which id it takes.

Never two browsers, one dir
----------------------------
``ActiveProfileRegistry`` is the in-use lock: a profile is "in use" while
its browser runs. Starting an in-use profile is refused, never silently
shared. The registry is in-memory (the app is single-instance) plus a
``.active.lock`` marker file inside the profile dir carrying the owning
pid, so a crashed run's stale marker is reclaimed when its pid is dead
instead of blocking the profile forever.

This module is stdlib-only (plus ``app_runtime.app_data_path`` and
``app_runtime._process_is_running``) and has
no Qt / Playwright dependency, so it can be unit-tested on any machine.
It never imports or runs app code, never touches the network, and never
logs proxy credentials — status summaries show the proxy host only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app_runtime import _process_is_running, app_data_path

PROFILE_STORE_FILENAME = "browser_profiles.json"
PROFILE_SCHEMA_VERSION = 1
# Marker file inside a profile dir while its browser runs (registry lock).
ACTIVE_LOCK_FILENAME = ".active.lock"
# Proxy entry keys, exactly as ProxyManager.parse_proxy_list returns them.
_PROXY_ENTRY_KEYS = {"server", "username", "password", "detected_scheme"}
_PROXY_SCHEMES = ("http", "https", "socks5", "socks4")
_ENGINES = ("Chromium", "Firefox", "Orbita")
_PLATFORMS = ("desktop", "android", "tablet")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class ProfileError(ValueError):
    """Base error for profile operations (validation / state)."""


class ProfileNotFoundError(ProfileError):
    """The profile id does not exist in the store."""


class ProfileInUseError(ProfileError):
    """The profile's browser is running — the operation is refused."""


class ProfileValidationError(ProfileError):
    """The profile record (or a field of it) is invalid."""


def _utcnow_iso() -> str:
    """UTC timestamp in ISO format (metadata created/updated/last_used)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(name: str) -> str:
    """Filesystem-safe slug of a profile name ('' when nothing survives)."""
    slug = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")
    return slug[:40] or "profile"


def profile_root(data_dir: Optional[Path] = None) -> Path:
    """The profiles root — the same ``profiles/`` dir temp profiles use."""
    base = Path(data_dir) if data_dir is not None else app_data_path()
    return base / "profiles"


def _mask_proxy_server(server: str) -> str:
    """Proxy server for display: scheme + host:port, never credentials."""
    text = (server or "").strip()
    if "://" in text:
        scheme, rest = text.split("://", 1)
    else:
        scheme, rest = "", text
    if "@" in rest:
        rest = rest.rsplit("@", 1)[1]
    return f"{scheme}://{rest}" if scheme else rest


def profile_proxy_to_playwright(proxy: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    """Convert a stored profile proxy entry to a Playwright proxy config.

    The stored entry is exactly what ``ProxyManager.parse_proxy_list``
    returns (``server`` / ``username`` / ``password`` /
    ``detected_scheme``). Playwright only accepts ``server`` /
    ``username`` / ``password``, so ``detected_scheme`` is stripped.

    A scheme-less server (``detected_scheme == 'unknown'``) is passed
    through as stored — it is NOT refused here and its type is never
    guessed: callers must resolve the scheme first (the preview path
    probes it in ``BrowserManager.create_context`` via
    ``_detect_profile_proxy_scheme``; the run path resolves it in
    pre-flight, W6 §2b). Raises ValueError on any malformed entry.
    """
    if proxy is None:
        return None
    _validate_proxy_entry(proxy)
    server = str(proxy["server"]).strip()
    config: Dict[str, str] = {"server": server}
    if proxy.get("username") is not None:
        config["username"] = str(proxy["username"])
    if proxy.get("password") is not None:
        config["password"] = str(proxy["password"])
    return config


def _validate_proxy_entry(proxy: Any) -> None:
    """Validate a stored proxy entry (shape only — never the network)."""
    if not isinstance(proxy, dict):
        raise ProfileValidationError("profile proxy must be an object")
    unknown = set(proxy) - _PROXY_ENTRY_KEYS
    if unknown:
        raise ProfileValidationError(
            f"profile proxy has unknown keys: {sorted(unknown)}"
        )
    server = proxy.get("server")
    if not isinstance(server, str) or not server.strip():
        raise ProfileValidationError("profile proxy needs a non-empty 'server'")
    server = server.strip()
    if "://" in server:
        scheme, rest = server.split("://", 1)
        if scheme.lower() not in _PROXY_SCHEMES:
            raise ProfileValidationError(
                f"profile proxy scheme must be one of {_PROXY_SCHEMES}"
            )
    else:
        rest = server
    if "@" in rest:
        _auth, rest = rest.rsplit("@", 1)
    if rest.startswith("["):
        # IPv6: [addr]:port
        end = rest.find("]")
        if end == -1 or not rest[end + 1:].startswith(":"):
            raise ProfileValidationError("profile proxy has a malformed IPv6 server")
        host, port = rest[: end + 1], rest[end + 2:]
    elif rest.count(":") == 1:
        host, port = rest.split(":", 1)
    else:
        raise ProfileValidationError(
            "profile proxy server must be host:port (or scheme://host:port)"
        )
    if not host or any(ch.isspace() for ch in host):
        raise ProfileValidationError("profile proxy server has an empty/invalid host")
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        raise ProfileValidationError("profile proxy port must be numeric") from None
    if not 1 <= port_num <= 65535:
        raise ProfileValidationError("profile proxy port out of range (1-65535)")
    for key in ("username", "password"):
        if proxy.get(key) is not None and (
            not isinstance(proxy[key], str) or not proxy[key]
        ):
            raise ProfileValidationError(f"profile proxy '{key}' must be a non-empty string")
    if ("username" in proxy) != ("password" in proxy):
        raise ProfileValidationError(
            "profile proxy needs both username and password, or neither"
        )


def new_profile_record(
    name: str,
    *,
    profile_id: Optional[str] = None,
    user_data_dir: Optional[Path] = None,
    proxy: Optional[Dict[str, Any]] = None,
    browser_settings: Optional[Dict[str, Any]] = None,
    locale: str = "en-US",
    timezone: str = "",
    resolution: Optional[Dict[str, int]] = None,
    user_agent: str = "",
    fingerprint: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a fresh profile record (validated, not yet stored).

    ``fingerprint`` (Orbita W4, M3) is the profile's own fingerprint
    dict (the FINGERPRINT_FIELDS of humanexbot_v5.py). It is validated
    SHAPE-ONLY here — it must be a JSON object or None; per-field
    validation stays in ``normalize_profile_fingerprint`` at launch,
    which drops invalid fields with a log instead of refusing the
    profile. profile_manager.py cannot import that function (it lives
    in humanexbot_v5.py, which imports this module — circular), hence
    the split.
    """
    if not isinstance(name, str) or not name.strip():
        raise ProfileValidationError("profile name must be a non-empty string")
    if proxy is not None:
        _validate_proxy_entry(proxy)
    settings = {"engine": "Chromium", "platform": "desktop"}
    if browser_settings:
        if not isinstance(browser_settings, dict):
            raise ProfileValidationError("browser_settings must be an object")
        if browser_settings.get("engine") is not None:
            if browser_settings["engine"] not in _ENGINES:
                raise ProfileValidationError(
                    f"browser_settings.engine must be one of {_ENGINES}"
                )
            settings["engine"] = browser_settings["engine"]
        if browser_settings.get("platform") is not None:
            if browser_settings["platform"] not in _PLATFORMS:
                raise ProfileValidationError(
                    f"browser_settings.platform must be one of {_PLATFORMS}"
                )
            settings["platform"] = browser_settings["platform"]
    if not isinstance(locale, str) or not locale.strip():
        raise ProfileValidationError("locale must be a non-empty string")
    if not isinstance(timezone, str):
        raise ProfileValidationError("timezone must be a string")
    if timezone.strip() and any(ch.isspace() for ch in timezone.strip()):
        raise ProfileValidationError("timezone must not contain whitespace")
    if resolution is not None:
        if not isinstance(resolution, dict):
            raise ProfileValidationError("resolution must be an object")
        try:
            width = int(resolution.get("width", 0))
            height = int(resolution.get("height", 0))
        except (TypeError, ValueError):
            raise ProfileValidationError("resolution width/height must be integers") from None
        if width <= 0 or height <= 0:
            raise ProfileValidationError("resolution width/height must be positive")
        resolution = {"width": width, "height": height}
    if not isinstance(user_agent, str):
        raise ProfileValidationError("user_agent must be a string")
    if fingerprint is not None and not isinstance(fingerprint, dict):
        raise ProfileValidationError("fingerprint must be a JSON object")
    now = _utcnow_iso()
    return {
        "version": PROFILE_SCHEMA_VERSION,
        "id": profile_id or uuid.uuid4().hex,
        "name": name.strip(),
        "user_data_dir": str(user_data_dir) if user_data_dir is not None else "",
        "proxy": deepcopy(proxy) if proxy is not None else None,
        "browser_settings": settings,
        "locale": locale.strip(),
        "timezone": timezone.strip(),
        "resolution": deepcopy(resolution) if resolution is not None else None,
        "user_agent": user_agent.strip(),
        "fingerprint": deepcopy(fingerprint) if fingerprint is not None else None,
        "metadata": {"created": now, "updated": now, "last_used": None},
    }


def _validate_record(record: Any) -> Dict[str, Any]:
    """Validate a stored/imported record; returns a deep copy.

    Unknown top-level keys are preserved (forward compatibility), but
    every known field is validated and normalised. ``user_data_dir``
    is NOT trusted here — the store remaps it on import/create.
    """
    if not isinstance(record, dict):
        raise ProfileValidationError("profile record must be an object")
    name = record.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ProfileValidationError("profile record needs a non-empty 'name'")
    checked = new_profile_record(
        name,
        proxy=record.get("proxy"),
        browser_settings=record.get("browser_settings"),
        locale=record.get("locale", "en-US"),
        timezone=record.get("timezone", ""),
        resolution=record.get("resolution"),
        user_agent=record.get("user_agent", ""),
        fingerprint=record.get("fingerprint"),
    )
    # Keep the caller's id when present (store create/clone assign their
    # own); keep any unknown keys verbatim for forward compatibility.
    if isinstance(record.get("id"), str) and record["id"]:
        checked["id"] = record["id"]
    for key, value in record.items():
        if key not in checked:
            checked[key] = deepcopy(value)
    metadata = record.get("metadata")
    if isinstance(metadata, dict):
        merged = dict(checked["metadata"])
        for key in ("created", "updated", "last_used"):
            if metadata.get(key) is not None:
                merged[key] = metadata[key]
        checked["metadata"] = merged
    return checked


class ActiveProfileRegistry:
    """In-use lock: never let two processes share one active user-data dir.

    In-memory map ``profile_id -> {owner, pid, started_at}`` is the fast
    path (the app is single-instance); a ``.active.lock`` marker file in
    the profile dir is the cross-process backstop — a marker whose pid
    is dead is stale (crashed run) and is reclaimed instead of blocking
    the profile forever. ``acquire`` returns ``(True, "")`` or
    ``(False, reason)``; it never raises for a held lock.
    """

    def __init__(self, profiles_root: Optional[Path] = None):
        self._profiles_root = Path(profiles_root) if profiles_root is not None else profile_root()
        self._active: Dict[str, Dict[str, Any]] = {}

    @staticmethod
    def _pid_alive(pid: Any) -> bool:
        try:
            pid_num = int(pid)
        except (TypeError, ValueError):
            return False
        # Master-repair BUG-2: never probe liveness with signal 0 here.
        # On Windows CPython implements os.kill via OpenProcess +
        # TerminateProcess, so checking a live pid would TERMINATE that
        # process instead of reporting "in use" — the exact B1 bug
        # already fixed in app_runtime. Delegate to
        # app_runtime._process_is_running, which uses OpenProcess /
        # GetExitCodeProcess vs STILL_ACTIVE on Windows and keeps the
        # signal-0 probe only on POSIX (where it is correct). Semantics
        # preserved: dead pid -> False (stale marker reclaimable), live
        # pid -> True (reported in use), access-denied -> True (running).
        # _process_is_running also covers pid <= 0 (False) and our own
        # pid (True), so no special cases are needed here.
        return _process_is_running(pid_num)

    @staticmethod
    def _lock_path(user_data_dir: Optional[Path]) -> Optional[Path]:
        if user_data_dir is None:
            return None
        return Path(user_data_dir) / ACTIVE_LOCK_FILENAME

    def _read_lock_file(self, user_data_dir: Optional[Path]) -> Optional[Dict[str, Any]]:
        path = self._lock_path(user_data_dir)
        if path is None or not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def acquire(
        self, profile_id: str, user_data_dir: Optional[Path], owner: str = "browser"
    ) -> Tuple[bool, str]:
        """Mark a profile in use. (False, reason) when it already is."""
        held = self._active.get(profile_id)
        if held is not None:
            return False, (
                f"already in use by {held.get('owner', 'another session')} "
                f"(started {held.get('started_at', 'unknown')})"
            )
        marker = self._read_lock_file(user_data_dir)
        if marker is not None and self._pid_alive(marker.get("pid")):
            self._active[profile_id] = {
                "owner": str(marker.get("owner", "another process")),
                "pid": marker.get("pid"),
                "started_at": str(marker.get("started_at", "unknown")),
            }
            return False, (
                f"already in use by {marker.get('owner', 'another process')} "
                f"(pid {marker.get('pid')})"
            )
        # Stale or unreadable marker: reclaim it.
        entry = {
            "owner": owner,
            "pid": os.getpid(),
            "started_at": _utcnow_iso(),
        }
        self._active[profile_id] = entry
        path = self._lock_path(user_data_dir)
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = {"profile_id": profile_id, **entry}
                path.write_text(json.dumps(payload), encoding="utf-8")
            except OSError:
                # The in-memory lock still holds for this process; the
                # marker is best-effort (a read-only dir must not block
                # the launch — the dir itself is what matters).
                logging.warning("could not write profile lock file %s", path)
        return True, ""

    def release(self, profile_id: str, user_data_dir: Optional[Path] = None) -> None:
        """Release a profile's in-use lock. Never raises."""
        self._active.pop(profile_id, None)
        path = self._lock_path(user_data_dir)
        if path is None:
            return
        try:
            if path.exists():
                marker = self._read_lock_file(user_data_dir)
                # Only remove our own marker — never another holder's.
                if marker is None or marker.get("profile_id") in (None, profile_id):
                    path.unlink()
        except OSError as exc:
            # The marker stays: the next acquire sees our own (live) pid in
            # it and refuses the profile as "already in use" until the bot
            # restarts. Say so instead of hiding it.
            logging.warning(
                'could not remove profile lock file %s (%s) — the profile '
                'may report "already in use" until the bot restarts',
                path, type(exc).__name__,
            )

    def is_in_use(self, profile_id: str, user_data_dir: Optional[Path] = None) -> bool:
        """True when the profile is held in memory or by a live lock file."""
        if profile_id in self._active:
            return True
        marker = self._read_lock_file(user_data_dir)
        return marker is not None and self._pid_alive(marker.get("pid"))

    def active_profiles(self) -> Dict[str, Dict[str, Any]]:
        """Snapshot of the in-memory locks (profile_id -> lock entry)."""
        return deepcopy(self._active)


class ProfileStore:
    """JSON store for persistent profiles (``browser_profiles.json``).

    Lives next to ``bot_settings.json`` under app data. Loads lazily and
    re-reads from disk whenever the file's mtime changed, so a GUI store
    and a BrowserManager store in the same process never go stale on
    each other. A corrupt file is quarantined to
    ``browser_profiles.json.corrupt-<ts>`` and the store starts empty
    (never crash startup over a bad profile file). Saves are atomic
    (temp file + ``os.replace``).
    """

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        file_name: str = PROFILE_STORE_FILENAME,
    ):
        self._data_dir = Path(data_dir) if data_dir is not None else app_data_path()
        self._file = self._data_dir / file_name
        self._profiles_root = self._data_dir / "profiles"
        self._profiles: Dict[str, Dict[str, Any]] = {}
        self._file_mtime: Optional[float] = None
        self._load()

    # -- persistence ----------------------------------------------------
    def _load(self) -> None:
        try:
            raw = self._file.read_text(encoding="utf-8")
            data = json.loads(raw)
        except FileNotFoundError:
            self._profiles = {}
            self._file_mtime = None
            return
        except (OSError, ValueError) as exc:
            # Corrupt store: quarantine it, start empty, never crash.
            try:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                quarantine = self._file.with_name(f"{self._file.name}.corrupt-{stamp}")
                shutil.copyfile(self._file, quarantine)
                logging.warning(
                    "corrupt profile store %s (%s) — quarantined to %s, starting empty",
                    self._file, exc, quarantine,
                )
            except OSError:
                logging.warning(
                    "corrupt profile store %s (%s) — could not quarantine, starting empty",
                    self._file, exc,
                )
            self._profiles = {}
            self._file_mtime = None
            return
        profiles: Dict[str, Dict[str, Any]] = {}
        items = data.get("profiles") if isinstance(data, dict) else data
        if isinstance(items, list):
            for item in items:
                try:
                    record = _validate_record(item)
                except ProfileValidationError as exc:
                    logging.warning("skipping invalid stored profile: %s", exc)
                    continue
                # A stored record whose dir escaped the profiles root
                # (hand-edited file) is remapped, never trusted.
                record["user_data_dir"] = self._dir_for_record(record)
                profiles[record["id"]] = record
        self._profiles = profiles
        try:
            self._file_mtime = self._file.stat().st_mtime
        except OSError:
            self._file_mtime = None

    def reload(self) -> None:
        """Force a re-read from disk (GUI refresh path)."""
        self._file_mtime = None
        self._load()

    def _ensure_fresh(self) -> None:
        """Re-read when another store instance rewrote the file."""
        try:
            mtime = self._file.stat().st_mtime
        except OSError:
            return
        if self._file_mtime is None or mtime != self._file_mtime:
            self._load()

    def _save(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": PROFILE_SCHEMA_VERSION,
            "profiles": [self._profiles[key] for key in sorted(self._profiles)],
        }
        tmp = self._file.with_name(f"{self._file.name}.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self._file)
        try:
            self._file_mtime = self._file.stat().st_mtime
        except OSError:
            self._file_mtime = None

    def _dir_for_record(self, record: Dict[str, Any]) -> str:
        """Persistent user-data dir for a record (always under the root)."""
        stored = str(record.get("user_data_dir") or "")
        if stored:
            try:
                candidate = Path(stored)
                if not candidate.is_absolute():
                    candidate = self._profiles_root / candidate
                candidate.relative_to(self._profiles_root.resolve()
                                      if self._profiles_root.exists()
                                      else self._profiles_root)
                return str(candidate)
            except (ValueError, OSError):
                pass  # Escaped the root (or unresolvable) — remap below.
        return str(self._profiles_root / f"{_slug(record['name'])}-{record['id'][:8]}")

    def _unique_name(self, name: str, exclude_id: Optional[str] = None) -> str:
        """Name with ' (copy)' / ' (2)' suffix until it is unique."""
        self._ensure_fresh()
        taken = {
            rec["name"].lower()
            for pid, rec in self._profiles.items()
            if pid != exclude_id
        }
        candidate = name.strip()
        if candidate.lower() not in taken:
            return candidate
        base = candidate
        n = 2
        while f"{base} ({n})".lower() in taken:
            n += 1
        return f"{base} ({n})"

    # -- reads ----------------------------------------------------------
    def list_profiles(self) -> List[Dict[str, Any]]:
        """All profiles, deep-copied, sorted by name."""
        self._ensure_fresh()
        return deepcopy(
            [self._profiles[key] for key in sorted(
                self._profiles, key=lambda k: self._profiles[k]["name"].lower()
            )]
        )

    def get_profile(self, profile_id: str) -> Optional[Dict[str, Any]]:
        """One profile by id (deep copy), or None."""
        self._ensure_fresh()
        record = self._profiles.get(profile_id)
        return deepcopy(record) if record is not None else None

    def get_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        """One profile by case-insensitive name, or None."""
        self._ensure_fresh()
        wanted = (name or "").strip().lower()
        for record in self._profiles.values():
            if record["name"].lower() == wanted:
                return deepcopy(record)
        return None

    def search_profiles(self, query: str) -> List[Dict[str, Any]]:
        """Case-insensitive substring search over name/locale/timezone/UA/proxy."""
        self._ensure_fresh()
        needle = (query or "").strip().lower()
        if not needle:
            return self.list_profiles()
        hits = []
        for record in self.list_profiles():
            haystacks = [
                record.get("name", ""),
                record.get("locale", ""),
                record.get("timezone", ""),
                record.get("user_agent", ""),
                str((record.get("browser_settings") or {}).get("engine", "")),
                str((record.get("browser_settings") or {}).get("platform", "")),
            ]
            proxy = record.get("proxy") or {}
            if isinstance(proxy, dict) and proxy.get("server"):
                haystacks.append(_mask_proxy_server(str(proxy["server"])))
            if any(needle in str(item).lower() for item in haystacks):
                hits.append(record)
        return hits

    def filter_profiles(
        self,
        status: Optional[str] = None,
        has_proxy: Optional[bool] = None,
        registry: Optional[ActiveProfileRegistry] = None,
    ) -> List[Dict[str, Any]]:
        """Filter by run status ('idle'/'in_use') and/or proxy presence."""
        self._ensure_fresh()
        out = []
        for record in self.list_profiles():
            if has_proxy is not None and bool(record.get("proxy")) != has_proxy:
                continue
            if status in ("idle", "in_use"):
                in_use = False
                if registry is not None:
                    in_use = registry.is_in_use(
                        record["id"], Path(record["user_data_dir"])
                    )
                if (status == "in_use") != in_use:
                    continue
            out.append(record)
        return out

    def profile_status(
        self, profile_id: str, registry: Optional[ActiveProfileRegistry] = None
    ) -> Dict[str, Any]:
        """Status snapshot for one profile (list/status operations)."""
        self._ensure_fresh()
        record = self._profiles.get(profile_id)
        if record is None:
            raise ProfileNotFoundError(f"unknown profile id {profile_id!r}")
        user_data_dir = Path(record["user_data_dir"])
        return {
            "id": record["id"],
            "name": record["name"],
            "in_use": bool(
                registry.is_in_use(profile_id, user_data_dir)
                if registry is not None
                else False
            ),
            "last_used": (record.get("metadata") or {}).get("last_used"),
            "created": (record.get("metadata") or {}).get("created"),
            "updated": (record.get("metadata") or {}).get("updated"),
            "data_dir": str(user_data_dir),
            "data_dir_exists": user_data_dir.exists(),
            "proxy": (
                _mask_proxy_server(str((record.get("proxy") or {}).get("server", "")))
                if record.get("proxy")
                else None
            ),
        }

    def touch_last_used(self, profile_id: str) -> None:
        """Stamp metadata.last_used = now (best-effort, never raises)."""
        try:
            self._ensure_fresh()
            record = self._profiles.get(profile_id)
            if record is None:
                return
            record.setdefault("metadata", {})["last_used"] = _utcnow_iso()
            record["metadata"]["updated"] = _utcnow_iso()
            self._save()
        except Exception:
            # last_used is metadata only — a failed save surfaces on the next mutating save.
            pass

    # -- writes ---------------------------------------------------------
    def create_profile(
        self,
        name: str,
        proxy: Optional[Dict[str, Any]] = None,
        browser_settings: Optional[Dict[str, Any]] = None,
        locale: str = "en-US",
        timezone: str = "",
        resolution: Optional[Dict[str, int]] = None,
        user_agent: str = "",
        fingerprint: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create a profile (fresh empty persistent user-data dir)."""
        self._ensure_fresh()
        unique_name = self._unique_name(name)
        record = new_profile_record(
            unique_name,
            proxy=proxy,
            browser_settings=browser_settings,
            locale=locale,
            timezone=timezone,
            resolution=resolution,
            user_agent=user_agent,
            fingerprint=fingerprint,
        )
        record["user_data_dir"] = self._dir_for_record(record)
        Path(record["user_data_dir"]).mkdir(parents=True, exist_ok=True)
        self._profiles[record["id"]] = record
        self._save()
        return deepcopy(record)

    def update_profile(self, profile_id: str, **fields: Any) -> Dict[str, Any]:
        """Edit a profile. Editable: name/proxy/browser_settings/locale/
        timezone/resolution/user_agent/fingerprint. ``user_data_dir`` and
        ``id`` never change (a profile's dir is its stable identity)."""
        self._ensure_fresh()
        record = self._profiles.get(profile_id)
        if record is None:
            raise ProfileNotFoundError(f"unknown profile id {profile_id!r}")
        allowed = {
            "name", "proxy", "browser_settings", "locale",
            "timezone", "resolution", "user_agent", "fingerprint",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ProfileValidationError(
                f"cannot edit profile field(s): {sorted(unknown)}"
            )
        candidate = deepcopy(record)
        for key, value in fields.items():
            candidate[key] = deepcopy(value)
        if "name" in fields:
            candidate["name"] = self._unique_name(fields["name"], exclude_id=profile_id)
        checked = _validate_record(candidate)
        checked["user_data_dir"] = record["user_data_dir"]
        checked["id"] = record["id"]
        checked["metadata"] = dict(record.get("metadata") or {})
        checked["metadata"]["updated"] = _utcnow_iso()
        if checked["metadata"].get("created") is None:
            checked["metadata"]["created"] = _utcnow_iso()
        self._profiles[profile_id] = checked
        self._save()
        return deepcopy(checked)

    def delete_profile(
        self,
        profile_id: str,
        delete_data: bool = True,
        registry: Optional[ActiveProfileRegistry] = None,
    ) -> None:
        """Delete a profile. Refused while its browser runs. With
        ``delete_data`` the persistent user-data dir is removed too."""
        self._ensure_fresh()
        record = self._profiles.get(profile_id)
        if record is None:
            raise ProfileNotFoundError(f"unknown profile id {profile_id!r}")
        if registry is not None and registry.is_in_use(
            profile_id, Path(record["user_data_dir"])
        ):
            raise ProfileInUseError(
                f"profile '{record['name']}' is running — stop it before deleting"
            )
        del self._profiles[profile_id]
        self._save()
        if delete_data:
            shutil.rmtree(record["user_data_dir"], ignore_errors=True)

    def clone_profile(
        self, profile_id: str, new_name: Optional[str] = None
    ) -> Dict[str, Any]:
        """Clone a profile's SETTINGS into a new profile.

        The clone gets a fresh, empty user-data dir — browser data
        (cookies/session) is never copied: a Chromium profile dir
        copied while its cookies reference the original session is a
        corruption and identity-leak risk, and a clone is meant to be
        a fresh identity with the same settings.
        """
        self._ensure_fresh()
        record = self._profiles.get(profile_id)
        if record is None:
            raise ProfileNotFoundError(f"unknown profile id {profile_id!r}")
        name = self._unique_name(
            (new_name or f"{record['name']} (copy)").strip()
        )
        clone = new_profile_record(
            name,
            proxy=deepcopy(record.get("proxy")),
            browser_settings=deepcopy(record.get("browser_settings")),
            locale=record.get("locale", "en-US"),
            timezone=record.get("timezone", ""),
            resolution=deepcopy(record.get("resolution")),
            user_agent=record.get("user_agent", ""),
            fingerprint=deepcopy(record.get("fingerprint")),
        )
        clone["user_data_dir"] = self._dir_for_record(clone)
        Path(clone["user_data_dir"]).mkdir(parents=True, exist_ok=True)
        self._profiles[clone["id"]] = clone
        self._save()
        return deepcopy(clone)

    def reset_profile(
        self,
        profile_id: str,
        registry: Optional[ActiveProfileRegistry] = None,
    ) -> Dict[str, Any]:
        """Wipe a profile's browser data (fresh empty dir), keep settings.

        Refused while its browser runs — deleting a live Chromium
        profile dir from under it corrupts the session.
        """
        self._ensure_fresh()
        record = self._profiles.get(profile_id)
        if record is None:
            raise ProfileNotFoundError(f"unknown profile id {profile_id!r}")
        if registry is not None and registry.is_in_use(
            profile_id, Path(record["user_data_dir"])
        ):
            raise ProfileInUseError(
                f"profile '{record['name']}' is running — stop it before resetting"
            )
        user_data_dir = Path(record["user_data_dir"])
        shutil.rmtree(user_data_dir, ignore_errors=True)
        user_data_dir.mkdir(parents=True, exist_ok=True)
        record.setdefault("metadata", {})["updated"] = _utcnow_iso()
        self._save()
        return deepcopy(record)

    # -- import / export --------------------------------------------------
    def export_profile(self, profile_id: str) -> Dict[str, Any]:
        """Export one profile as a portable dict (for a .json file)."""
        self._ensure_fresh()
        record = self._profiles.get(profile_id)
        if record is None:
            raise ProfileNotFoundError(f"unknown profile id {profile_id!r}")
        return deepcopy(record)

    def export_to_file(self, profile_id: str, path: Path) -> Path:
        """Write one profile's export JSON to ``path``. Returns the path."""
        data = self.export_profile(profile_id)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return target

    def import_profile(self, data: Any) -> Dict[str, Any]:
        """Import one exported profile dict.

        The imported ``id`` and ``user_data_dir`` are discarded — the
        import gets a fresh id and a fresh empty dir under this
        install's profiles root. The name is uniquified on clash.
        """
        self._ensure_fresh()
        if not isinstance(data, dict):
            raise ProfileValidationError("imported profile must be a JSON object")
        checked = _validate_record(data)
        checked["name"] = self._unique_name(checked["name"])
        checked["id"] = uuid.uuid4().hex
        checked["user_data_dir"] = self._dir_for_record(checked)
        checked["metadata"] = {
            "created": _utcnow_iso(),
            "updated": _utcnow_iso(),
            "last_used": None,
        }
        Path(checked["user_data_dir"]).mkdir(parents=True, exist_ok=True)
        self._profiles[checked["id"]] = checked
        self._save()
        return deepcopy(checked)

    def import_from_file(self, path: Path) -> Dict[str, Any]:
        """Import one profile from an exported .json file."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ProfileValidationError(f"cannot read profile file: {exc}") from None
        return self.import_profile(data)
