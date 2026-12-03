"""Mocked functional tests for the Orbita W3 M1 assigned-proxy pre-flight fix.

W6 §3 M1: a profile's assigned proxy is NOT in the pool, so
_validate_proxies never probes it — a scheme-less assignment
(host:port, detected_scheme 'unknown') would reach Playwright
unresolved and fail at launch. _resolve_assigned_proxy_schemes runs
right after _validate_proxies() succeeds (both run paths) and
resolves every registered slot profile's scheme-less assignment with
the same _detect_proxy_scheme the pool uses, once per unique
endpoint.

Run with plain Python — no pytest, no Qt, no Playwright, no network:

    python3 tests/test_assigned_proxy_preflight.py

from the repository root. Exit 0 = all checks pass.

Method: the REAL AutomationWorker methods (_resolve_assigned_proxy_
schemes, _detect_proxy_scheme, _probe_proxy, _proxy_failure_reason)
and the REAL ProxyManager class are extracted from humanexbot_v5.py
with ``ast`` (parse-only — the app is never imported) and executed
in a namespace with faked dependencies (fake Playwright request
context, fake browser manager). Synthetic data only — TEST-NET
addresses (203.0.113.x) and fake credentials; no real proxies,
credentials, or browsers.

What is NOT tested here (needs the Windows GUI / live Playwright,
see RESULT.md): the two call sites in run_rpa_mode /
run_normal_mode (verified by code inspection — one await each,
immediately after _validate_proxies() succeeds), and the 300 s
detection timeout path (the cap is the same value as pre-flight's,
which is likewise untested for timeout).
"""

import asyncio
import ast
import copy
import ipaddress
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_SRC = (REPO_ROOT / "humanexbot_v5.py").read_text(encoding="utf-8")

FAILURES = []


def check(name, condition, detail=""):
    """Record one check; print PASS/FAIL immediately."""
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


def extract_class(source, class_name):
    """Return the source text of one top-level class definition."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"class {class_name} not found")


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


# --- Load the REAL ProxyManager (parse-only extraction) -------------------
_PM_NAMESPACE = {
    "threading": threading,
    "logging": logging,
    "ipaddress": ipaddress,
    "time": time,
    "unquote": unquote,
    "List": List,
    "Dict": Dict,
    "Any": Any,
    "Optional": Optional,
    "Tuple": Tuple,
}
exec(extract_class(MAIN_SRC, "ProxyManager"), _PM_NAMESPACE)  # noqa: S102 — test-only
ProxyManager = _PM_NAMESPACE["ProxyManager"]

# --- Load the REAL AutomationWorker probe/detection/M1 methods -----------
_WORKER_METHODS = extract_methods(
    MAIN_SRC, "AutomationWorker",
    ["_resolve_assigned_proxy_schemes", "_detect_proxy_scheme",
     "_probe_proxy", "_proxy_failure_reason"],
)
_WORKER_NS = {
    "asyncio": asyncio,
    "Dict": Dict,
    "List": List,
    "Optional": Optional,
    "Tuple": Tuple,
    "ProxyManager": ProxyManager,
}
for _name, _src in _WORKER_METHODS.items():
    exec(_src, _WORKER_NS)  # noqa: S102 — test-only, extracted real code


# --- Fakes -----------------------------------------------------------------
class FakeResponse:
    def __init__(self, status):
        self.status = status


class FakeRequestContext:
    """One Playwright API request context; answers only for schemes in the working set."""

    def __init__(self, working_schemes, probe_log):
        self._working = working_schemes
        self._log = probe_log
        self._proxy = {}

    async def get(self, url, timeout=None):
        scheme = (self._proxy.get("server", "") or "").split("://", 1)[0].lower()
        self._log.append(scheme)
        if scheme in self._working:
            return FakeResponse(200)
        raise Exception("net::ERR_CONNECTION_REFUSED")

    async def dispose(self):
        return None


class FakeRequest:
    def __init__(self, working_schemes, probe_log):
        self._working = working_schemes
        self._log = probe_log

    async def new_context(self, proxy=None):
        ctx = FakeRequestContext(self._working, self._log)
        ctx._proxy = dict(proxy or {})
        return ctx


class FakePlaywright:
    def __init__(self, working_schemes, probe_log):
        self.request = FakeRequest(working_schemes, probe_log)


class FakeBrowserManager:
    def __init__(self, working_schemes):
        self.proxy_manager = ProxyManager()
        self.proxy_manager.proxy_enabled = True
        self.probe_log = []
        self.playwright = FakePlaywright(working_schemes, self.probe_log)

    def _is_driver_dead_error(self, exc):
        return False

    async def restart_playwright(self):
        return True


class FakeWorker:
    _resolve_assigned_proxy_schemes = _WORKER_NS["_resolve_assigned_proxy_schemes"]
    _detect_proxy_scheme = _WORKER_NS["_detect_proxy_scheme"]
    _probe_proxy = _WORKER_NS["_probe_proxy"]
    # The extracted segment drops the @staticmethod decorator (its
    # lineno points at `def`, not the decorator), so re-apply it —
    # otherwise the call passes self and fails.
    _proxy_failure_reason = staticmethod(_WORKER_NS["_proxy_failure_reason"])
    _PROBE_TIMEOUT_ATTEMPTS = 3
    _PROBE_TIMEOUT_MS = 15000

    def __init__(self, working_schemes):
        self.browser_manager = FakeBrowserManager(working_schemes)
        self._slot_profiles = {}
        self._https_crash_endpoints = set()
        self.logs = []

    def emit_log(self, message, level="INFO"):
        self.logs.append((level, message))


# Synthetic proxies only (TEST-NET-3, RFC 5737 — never routable).
def scheme_less(server, username="sess-ONE", password="pw1"):
    return {"server": server, "username": username, "password": password,
            "detected_scheme": "unknown"}


# --- 1. No-op cases ---------------------------------------------------------
async def test_no_registrations():
    worker = FakeWorker({"http"})
    await worker._resolve_assigned_proxy_schemes()
    check("no registrations: no probes", worker.browser_manager.probe_log == [])
    check("no registrations: no logs", worker.logs == [])


async def test_proxies_disabled():
    worker = FakeWorker({"http"})
    worker.browser_manager.proxy_manager.proxy_enabled = False
    worker._slot_profiles[1] = {"name": "p1", "proxy": scheme_less("203.0.113.10:8080")}
    await worker._resolve_assigned_proxy_schemes()
    check("proxies off: no probes", worker.browser_manager.probe_log == [])
    check("proxies off: assignment untouched",
          worker._slot_profiles[1]["proxy"]["server"] == "203.0.113.10:8080")


async def test_no_assignment_skipped():
    worker = FakeWorker({"http"})
    worker._slot_profiles[1] = {"name": "p1", "proxy": None}
    worker._slot_profiles[2] = None
    worker._slot_profiles[3] = {"name": "p3"}
    await worker._resolve_assigned_proxy_schemes()
    check("no assignment: no probes", worker.browser_manager.probe_log == [])
    check("no assignment: no logs", worker.logs == [])


async def test_explicit_scheme_untouched():
    worker = FakeWorker({"http"})
    worker._slot_profiles[1] = {
        "name": "p1",
        "proxy": {"server": "http://203.0.113.10:8080", "username": "u", "password": "p"},
    }
    await worker._resolve_assigned_proxy_schemes()
    check("explicit scheme: no probes", worker.browser_manager.probe_log == [])
    check("explicit scheme: server unchanged",
          worker._slot_profiles[1]["proxy"]["server"] == "http://203.0.113.10:8080")


# --- 2. Successful detection -------------------------------------------------
async def test_scheme_less_http_detected():
    worker = FakeWorker({"http"})
    pm = worker.browser_manager.proxy_manager
    store_record = {"name": "p1", "proxy": scheme_less("203.0.113.10:8080")}
    registered = copy.deepcopy(store_record)
    worker._slot_profiles[1] = registered
    await worker._resolve_assigned_proxy_schemes()
    check("http detected: server rewritten",
          registered["proxy"]["server"] == "http://203.0.113.10:8080")
    check("http detected: detected_scheme dropped",
          "detected_scheme" not in registered["proxy"])
    check("http detected: store record untouched",
          store_record["proxy"]["server"] == "203.0.113.10:8080"
          and store_record["proxy"].get("detected_scheme") == "unknown")
    check("http detected: health Connected keyed post-detection",
          pm.get_proxy_health(registered["proxy"]).get("status") == "Connected")
    check("http detected: no orphan 'unknown' health record",
          pm.get_proxy_health(scheme_less("203.0.113.10:8080")).get("status") == "Unknown")
    fetched = pm.get_proxy_config(registered)
    check("http detected: slot can fetch the resolved proxy", fetched is not None)
    check("http detected: fetched proxy carries the scheme",
          fetched is not None
          and fetched.get("server") == "http://203.0.113.10:8080")
    check("http detected: fetch budget spent after one fetch (rotating, loop 1)",
          pm.get_proxy_config(registered) is None)


async def test_shared_endpoint_detected_once():
    worker = FakeWorker({"http"})
    worker._slot_profiles[1] = {
        "name": "p1",
        "proxy": scheme_less("203.0.113.10:8080", "sess-ONE", "pw1"),
    }
    worker._slot_profiles[2] = {
        "name": "p2",
        "proxy": scheme_less("203.0.113.10:8080", "sess-TWO", "pw2"),
    }
    await worker._resolve_assigned_proxy_schemes()
    check("shared endpoint: detected once",
          worker.browser_manager.probe_log == ["http"],
          str(worker.browser_manager.probe_log))
    check("shared endpoint: both rewritten",
          worker._slot_profiles[1]["proxy"]["server"] == "http://203.0.113.10:8080"
          and worker._slot_profiles[2]["proxy"]["server"] == "http://203.0.113.10:8080")
    check("shared endpoint: both keep their own credentials",
          worker._slot_profiles[1]["proxy"]["username"] == "sess-ONE"
          and worker._slot_profiles[2]["proxy"]["username"] == "sess-TWO")


async def test_socks5_detected():
    worker = FakeWorker({"socks5"})
    worker._slot_profiles[1] = {"name": "p1", "proxy": scheme_less("203.0.113.20:1080")}
    await worker._resolve_assigned_proxy_schemes()
    check("socks5 detected: server rewritten",
          worker._slot_profiles[1]["proxy"]["server"] == "socks5://203.0.113.20:1080")
    check("socks5 detected: tried http, https, then socks5 in order",
          worker.browser_manager.probe_log == ["http", "https", "socks5"],
          str(worker.browser_manager.probe_log))
    check("socks5 detected: health Connected",
          worker.browser_manager.proxy_manager.get_proxy_health(
              worker._slot_profiles[1]["proxy"]).get("status") == "Connected")


# --- 3. Failed detection ------------------------------------------------------
async def test_detection_failure_stops_slot():
    worker = FakeWorker(set())
    pm = worker.browser_manager.proxy_manager
    profile = {"name": "p1", "proxy": scheme_less("203.0.113.30:3128", "u", "p")}
    worker._slot_profiles[1] = profile
    await worker._resolve_assigned_proxy_schemes()
    check("failure: error recorded",
          pm.last_profile_proxy_error is not None
          and "could not detect proxy type" in pm.last_profile_proxy_error,
          str(pm.last_profile_proxy_error))
    check("failure: identity in failed set",
          pm.proxy_identity(profile["proxy"]) in pm._failed_profile_proxy_identities)
    check("failure: get_proxy_config returns None (slot stops)",
          pm.get_proxy_config(profile) is None)
    check("failure: ERROR logged naming the failure",
          any(lvl == "ERROR" and "could not detect proxy type" in m
              for lvl, m in worker.logs))
    check("failure: health recorded (not left Unknown)",
          pm.get_proxy_health(profile["proxy"]).get("status") == "Unreachable")
    check("failure: all four schemes probed on both targets",
          len(worker.browser_manager.probe_log) == 8,
          str(worker.browser_manager.probe_log))
    check("failure: assignment itself left unresolved (never guessed)",
          profile["proxy"]["server"] == "203.0.113.30:3128"
          and profile["proxy"].get("detected_scheme") == "unknown")


async def main():
    await test_no_registrations()
    await test_proxies_disabled()
    await test_no_assignment_skipped()
    await test_explicit_scheme_untouched()
    await test_scheme_less_http_detected()
    await test_shared_endpoint_detected_once()
    await test_socks5_detected()
    await test_detection_failure_stops_slot()
    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): {FAILURES}")
        sys.exit(1)
    print("All assigned-proxy pre-flight (M1) checks passed.")


if __name__ == "__main__":
    asyncio.run(main())
